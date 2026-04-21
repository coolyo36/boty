import discord
from discord import app_commands
from discord.ext import commands
import sqlite3
import datetime
import asyncio
import json
import os
import re
import threading
from dotenv import load_dotenv
from fastapi import FastAPI, Request, Form
from fastapi.responses import HTMLResponse, RedirectResponse, JSONResponse
import uvicorn

load_dotenv()

# 🔑 НАСТРОЙКИ (ЗАПОЛНИ ЭТИ ID!)
BOT_TOKEN = os.getenv("BOT_TOKEN")
OWNER_ID = int(os.getenv("OWNER_ID", "0"))
DASHBOARD_PASS = os.getenv("DASHBOARD_PASSWORD", "admin")
DASHBOARD_PORT = int(os.getenv("DASHBOARD_PORT", "8000"))
GUILD_ID_ENV = os.getenv("GUILD_ID")
GUILD_ID = int(GUILD_ID_ENV) if GUILD_ID_ENV else 0

# ВАЖНО: Вставь сюда реальные ID из своего Discord сервера
PLAYER_ROLE_ID = 1493335626903457797      # ID роли "Player"
LOG_CHANNEL_ID = 1493586162172825773      # ID канала для логов
VOICE_CATEGORY_ID = 1493335630535594115   # ID категории, где создаются временные каналы
VOICE_TRIGGER_CHANNEL_ID = 1493335630535594117 # ⚠️ ID КАНАЛА "СОЗДАТЬ ВОЙС" (Вставь свой!)
WELCOME_CHANNEL_ID = 1493335627930927139  # ⚠️ ВСТАВЬ СЮДА ID КАНАЛА, КУДА ПИСАТЬ О ВХОДЕ/ВЫХОДЕ

# ─────────── ️ БАЗА ДАННЫХ ───────────
class BotDB:
    def __init__(self):
        self.conn = sqlite3.connect("bot_data.db", check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self._init_tables()

    def _init_tables(self):
        c = self.conn.cursor()
        c.execute("""CREATE TABLE IF NOT EXISTS guilds (
            id INTEGER PRIMARY KEY, log_channel INTEGER, welcome_channel INTEGER,
            ticket_category INTEGER, staff_role INTEGER, auto_mod INTEGER DEFAULT 1
        )""")
        c.execute("""CREATE TABLE IF NOT EXISTS warnings (
            id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER, guild_id INTEGER,
            moderator TEXT, reason TEXT, timestamp TEXT
        )""")
        c.execute("""CREATE TABLE IF NOT EXISTS levels (
            user_id INTEGER, guild_id INTEGER, xp INTEGER DEFAULT 0, level INTEGER DEFAULT 1,
            PRIMARY KEY (user_id, guild_id)
        )""")
        c.execute("""CREATE TABLE IF NOT EXISTS custom_commands (
            id INTEGER PRIMARY KEY AUTOINCREMENT, guild_id INTEGER, name TEXT,
            response TEXT, type TEXT DEFAULT 'text', UNIQUE(guild_id, name)
        )""")
        c.execute("""CREATE TABLE IF NOT EXISTS ticket_transcripts (
            id TEXT PRIMARY KEY, guild_id INTEGER, creator TEXT, created_at TEXT, messages TEXT
        )""")
        self.conn.commit()

    def get_guild(self, guild_id: int):
        c = self.conn.execute("SELECT * FROM guilds WHERE id=?", (guild_id,))
        row = c.fetchone()
        if not row:
            self.conn.execute("INSERT INTO guilds (id) VALUES (?)", (guild_id,))
            self.conn.commit()
            return dict(self.conn.execute("SELECT * FROM guilds WHERE id=?", (guild_id,)).fetchone())
        return dict(row)

    def update_guild(self, guild_id: int, **kwargs):
        fields = ", ".join(f"{k}=?" for k in kwargs.keys())
        values = list(kwargs.values()) + [guild_id]
        self.conn.execute(f"UPDATE guilds SET {fields} WHERE id=?", values)
        self.conn.commit()

    def add_xp(self, user_id, guild_id, amount=10):
        c = self.conn.execute("SELECT xp, level FROM levels WHERE user_id=? AND guild_id=?", (user_id, guild_id))
        row = c.fetchone()
        xp, level = (0, 1) if not row else row
        xp += amount
        new_level = int((xp / 100) ** 0.5) + 1
        leveled = new_level > level
        self.conn.execute("REPLACE INTO levels VALUES (?,?,?,?)", (user_id, guild_id, xp, new_level))
        self.conn.commit()
        return leveled, new_level

    def get_leaderboard(self, guild_id: int, limit=10):
        c = self.conn.execute("SELECT user_id, xp, level FROM levels WHERE guild_id=? ORDER BY xp DESC LIMIT ?", (guild_id, limit))
        return [dict(r) for r in c.fetchall()]

    def add_custom_cmd(self, guild_id, name, response, cmd_type="text"):
        try:
            self.conn.execute("INSERT INTO custom_commands (guild_id, name, response, type) VALUES (?,?,?,?)",
                              (guild_id, name, response, cmd_type))
            self.conn.commit()
            return True
        except sqlite3.IntegrityError:
            return False

    def remove_custom_cmd(self, guild_id, name):
        self.conn.execute("DELETE FROM custom_commands WHERE guild_id=? AND name=?", (guild_id, name))
        self.conn.commit()
        return self.conn.total_changes > 0

    def get_custom_cmds(self, guild_id):
        c = self.conn.execute("SELECT name, response, type FROM custom_commands WHERE guild_id=?", (guild_id,))
        return [dict(r) for r in c.fetchall()]

    def save_transcript(self, ticket_id, guild_id, creator, messages):
        self.conn.execute("REPLACE INTO ticket_transcripts VALUES (?,?,?,?,?)",
                          (ticket_id, guild_id, creator, datetime.datetime.now(datetime.timezone.utc).isoformat(), json.dumps(messages)))
        self.conn.commit()

    def get_first_guild_id(self):
        c = self.conn.execute("SELECT id FROM guilds LIMIT 1")
        row = c.fetchone()
        return row['id'] if row else 0

db = BotDB()

# ───────────  ЛОГИРОВАНИЕ ───────────
async def send_log(interaction_or_guild, title: str, description: str, color: discord.Color = discord.Color.blue()):
    guild = interaction_or_guild.guild if hasattr(interaction_or_guild, 'guild') else interaction_or_guild
    channel = guild.get_channel(LOG_CHANNEL_ID)
    
    if channel:
        embed = discord.Embed(title=title, description=description, color=color, timestamp=datetime.datetime.now(datetime.timezone.utc))
        if hasattr(interaction_or_guild, 'user'):
            embed.set_footer(text=f"Инициатор: {interaction_or_guild.user.name}")
        try:
            await channel.send(embed=embed)
        except:
            pass

# ───────────  МОДАЛЬНЫЕ ОКНА И КНОПКИ ───────────

# --- ТИКЕТЫ ---
class TicketModal(discord.ui.Modal, title="Создание тикета"):
    user_name = discord.ui.TextInput(label="Ваше имя / Никнейм", placeholder="Иван Иванов", max_length=50)
    reason = discord.ui.TextInput(label="Причина обращения", style=discord.TextStyle.paragraph, placeholder="Опишите проблему...", max_length=500)

    async def on_submit(self, interaction: discord.Interaction):
        global ticket_counter
        ticket_counter += 1
        ticket_name = f"ticket-{ticket_counter}"
        
        # Можно указать категорию для тикетов, если есть
        category = None 
        
        overwrites = {
            interaction.guild.default_role: discord.PermissionOverwrite(view_channel=False),
            interaction.user: discord.PermissionOverwrite(view_channel=True, send_messages=True, read_message_history=True),
            interaction.guild.me: discord.PermissionOverwrite(view_channel=True, send_messages=True),
        }
        staff_role_id = 1491876474549043250 # Твой ID стаффа
        if staff_role_id:
            role = interaction.guild.get_role(staff_role_id)
            if role: overwrites[role] = discord.PermissionOverwrite(view_channel=True, send_messages=True, read_message_history=True)

        try:
            channel = await interaction.guild.create_text_channel(
                name=ticket_name,
                category=category,
                topic=f"Автор: {self.user_name} | Причина: {self.reason}",
                overwrites=overwrites,
                reason=f"Тикет создан: {self.user_name}"
            )
            
            embed = discord.Embed(title="📩 Тикет создан", color=discord.Color.blue())
            embed.add_field(name="👤 Имя заявителя", value=self.user_name, inline=True)
            embed.add_field(name="📝 Причина", value=self.reason, inline=False)
            embed.set_footer(text="Нажмите кнопку ниже для закрытия")
            
            view = TicketCloseView()
            await channel.send(content=f"👋 {interaction.user.mention}, добро пожаловать!", embed=embed, view=view)
            
            await send_log(interaction, "🎫 Тикет создан", f"Канал: {channel.mention}\nАвтор: {self.user_name}\nПричина: {self.reason}", discord.Color.green())
            await interaction.response.send_message(f"✅ Тикет создан: {channel.mention}", ephemeral=True)
        except discord.Forbidden:
            await interaction.response.send_message("❌ У бота нет прав создавать каналы.", ephemeral=True)

class TicketCloseView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="🔒 Закрыть тикет", style=discord.ButtonStyle.danger, custom_id="close_ticket_btn")
    async def close_ticket(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not interaction.channel.name.startswith("ticket-"):
            return await interaction.response.send_message("❌ Это не тикет.", ephemeral=True)
        
        msgs = []
        async for msg in interaction.channel.history(limit=500, oldest_first=True):
            if not msg.author.bot:
                msgs.append(f"[{msg.created_at.strftime('%H:%M')}] {msg.author.name}: {msg.content}")
        
        db.save_transcript(interaction.channel.name, interaction.guild.id, interaction.channel.topic or "Unknown", msgs)
        await interaction.response.send_message("🔒 Тикет закрывается... Транскрипт сохранен.")
        await send_log(interaction, "🔒 Тикет закрыт", f"Канал: {interaction.channel.mention}\nЗакрыл: {interaction.user.mention}", discord.Color.red())
        await asyncio.sleep(3)
        await interaction.channel.delete()

class TicketSetupView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="📩 Создать тикет", style=discord.ButtonStyle.primary, custom_id="create_ticket_btn")
    async def create_ticket(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_modal(TicketModal())

# --- МУТ ---
class MuteModal(discord.ui.Modal, title="Выдача мута (Таймаут)"):
    minutes = discord.ui.TextInput(label="Длительность (минуты)", placeholder="60", default="60")
    reason = discord.ui.TextInput(label="Причина мута", style=discord.TextStyle.paragraph, placeholder="Нарушение правил...", max_length=200)

    async def on_submit(self, interaction: discord.Interaction):
        try:
            mins = int(self.minutes.value)
            if mins <= 0 or mins > 40320:
                return await interaction.response.send_message("❌ Время должно быть от 1 до 40320 минут.", ephemeral=True)
            
            until = datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(minutes=mins)
            await self.member.timeout(until, reason=self.reason.value)
            
            embed = discord.Embed(title="🔇 Мут выдан", description=f"**{self.member.mention}** замучен.\n⏱ Длительность: `{mins}` мин.\n📝 Причина: `{self.reason.value}`", color=discord.Color.orange())
            embed.set_footer(text=f"Модератор: {interaction.user.name}")
            await interaction.response.send_message(embed=embed)
            await send_log(interaction, "🔇 Мут выдан", f"Пользователь: {self.member.mention}\nДлительность: {mins} мин\nПричина: {self.reason.value}", discord.Color.orange())

        except ValueError:
            await interaction.response.send_message("❌ Введите число минут корректно.", ephemeral=True)
        except discord.Forbidden:
            await interaction.response.send_message("❌ У бота нет прав выдавать таймаут.", ephemeral=True)

# --- УПРАВЛЕНИЕ ГОЛОСОВЫМ КАНАЛОМ ---
class VoiceControlView(discord.ui.View):
    def __init__(self, owner_id: int):
        super().__init__(timeout=None)
        self.owner_id = owner_id

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id == self.owner_id or interaction.user.guild_permissions.administrator:
            return True
        await interaction.response.send_message("❌ Только владелец этого канала может использовать эти кнопки.", ephemeral=True)
        return False

    @discord.ui.button(label="👥 Лимит: 0", style=discord.ButtonStyle.secondary, custom_id="vc_limit")
    async def set_limit(self, interaction: discord.Interaction, button: discord.ui.Button):
        modal = LimitModal()
        await interaction.response.send_modal(modal)

    @discord.ui.button(label="🔒 Приватный", style=discord.ButtonStyle.secondary, custom_id="vc_private")
    async def set_private(self, interaction: discord.Interaction, button: discord.ui.Button):
        channel = interaction.channel
        current_overwrites = channel.overwrites_for(interaction.guild.default_role)
        
        if current_overwrites.connect is False:
            await channel.set_permissions(interaction.guild.default_role, connect=True)
            button.label = "🔒 Приватный"
            button.style = discord.ButtonStyle.secondary
            await send_log(interaction, "🔓 Канал открыт", f"{interaction.user.mention} сделал канал {channel.mention} публичным.", discord.Color.green())
        else:
            await channel.set_permissions(interaction.guild.default_role, connect=False)
            button.label = "🔓 Публичный"
            button.style = discord.ButtonStyle.success
            await send_log(interaction, "🔒 Канал закрыт", f"{interaction.user.mention} сделал канал {channel.mention} приватным.", discord.Color.red())
        
        await interaction.response.edit_message(view=self)

    @discord.ui.button(label="✏️ Название", style=discord.ButtonStyle.secondary, custom_id="vc_name")
    async def set_name(self, interaction: discord.Interaction, button: discord.ui.Button):
        modal = NameModal()
        await interaction.response.send_modal(modal)

class LimitModal(discord.ui.Modal, title="Изменение лимита участников"):
    limit_input = discord.ui.TextInput(label="Лимит (0 - безлимит)", placeholder="5", max_length=2)

    async def on_submit(self, interaction: discord.Interaction):
        try:
            limit = int(self.limit_input.value)
            if limit < 0 or limit > 99:
                return await interaction.response.send_message("❌ Лимит должен быть от 0 до 99.", ephemeral=True)
            await interaction.channel.edit(user_limit=limit)
            await interaction.response.send_message(f"✅ Лимит установлен на {limit}.", ephemeral=True)
            await send_log(interaction, "👥 Лимит изменен", f"В канале {interaction.channel.mention} установлен лимит: {limit}.", discord.Color.blue())
        except ValueError:
            await interaction.response.send_message("❌ Введите число.", ephemeral=True)

class NameModal(discord.ui.Modal, title="Изменение названия канала"):
    name_input = discord.ui.TextInput(label="Новое название", placeholder="Мой крутой войс", max_length=50)

    async def on_submit(self, interaction: discord.Interaction):
        old_name = interaction.channel.name
        await interaction.channel.edit(name=self.name_input.value)
        await interaction.response.send_message(f"✅ Название изменено на: {self.name_input.value}.", ephemeral=True)
        await send_log(interaction, "✏️ Название изменено", f"Канал переименован: `{old_name}` -> `{self.name_input.value}`.", discord.Color.blue())


# ─────────── 🌐 ВЕБ-ДАШБОРД ───────────
app = FastAPI()

HTML_DASHBOARD = """<!DOCTYPE html><html lang="ru"><head><meta charset="UTF-8">
<title>🤖 Bot Dashboard</title>
<style>body{font-family:system-ui;background:#0f0f13;color:#eee;padding:20px;}
.card{background:#1e1e24;padding:20px;margin:10px 0;border-radius:8px;box-shadow:0 4px 6px rgba(0,0,0,0.3);}
h1,h2,h3{margin-top:0;color:#fff;}
pre{background:#111;padding:10px;border-radius:4px;overflow-x:auto;color:#a6accd;font-size:12px;}
table{width:100%;border-collapse:collapse;margin-top:10px;}th,td{padding:10px;border-bottom:1px solid #333;text-align:left;}
th{color:#8b8b93;}
.btn-logout{position:absolute;top:20px;right:20px;color:#ff4d4d;cursor:pointer;text-decoration:none;font-weight:bold;}
</style></head><body>
<a href="/logout" class="btn-logout">🚪 Выйти</a>
<h1>🤖 Панель управления</h1>
<div class="card"><span id="status">Загрузка...</span></div>
<div id="content"></div>
<script>
async function load(){
    const r = await fetch('/api/data');
    if(r.ok){
        const d = await r.json();
        document.getElementById('status').innerHTML = `✅ Подключено. Сервер ID: <b>${d.settings.id}</b>`;
        let html = `<div class='card'><h3>⚙️ Настройки сервера</h3><pre>${JSON.stringify(d.settings, null, 2)}</pre></div>`;
        html += `<div class='card'><h3>🎯 Кастомные команды</h3>`;
        if(d.commands.length === 0) html += `<p>Нет созданных команд</p>`;
        else {
            html += `<table><tr><th>Команда</th><th>Ответ</th><th>Тип</th></tr>`;
            d.commands.forEach(c => html += `<tr><td>/${c.name}</td><td>${c.response.substring(0, 50)}${c.response.length>50?'...':''}</td><td>${c.type}</td></tr>`);
            html += `</table>`;
        }
        html += `</div>`;
        document.getElementById('content').innerHTML = html;
    } else { window.location.href='/'; }
}
load();
</script></body></html>"""

HTML_LOGIN = """<!DOCTYPE html><html><head><title>Login</title><style>
body{font-family:system-ui;background:#0f0f13;color:#fff;display:flex;justify-content:center;align-items:center;height:100vh;margin:0}
form{background:#1e1e24;padding:30px;border-radius:12px;text-align:center;box-shadow:0 4px 12px rgba(0,0,0,0.5)}
input,button{padding:12px;margin:5px;border-radius:8px;border:none;width:80%}
input{background:#2d2d35;color:#fff}button{background:#5865F2;color:#fff;cursor:pointer;font-weight:bold}</style></head>
<body><form action="/login" method="post"><h2>🔐 Вход в панель</h2><input type="password" name="password" placeholder="Пароль из .env" required><br><button>Войти</button></form></body></html>"""

@app.get("/", response_class=HTMLResponse)
async def root(request: Request):
    if request.cookies.get("dash_session") == "active": return HTML_DASHBOARD
    return HTML_LOGIN

@app.post("/login", response_class=HTMLResponse)
async def login(password: str = Form(...)):
    if password != DASHBOARD_PASS: return HTML_LOGIN
    resp = RedirectResponse(url="/", status_code=303)
    resp.set_cookie("dash_session", "active", max_age=3600, httponly=True)
    return resp

@app.get("/logout")
async def logout():
    resp = RedirectResponse(url="/", status_code=303)
    resp.delete_cookie("dash_session")
    return resp

@app.get("/api/data", response_class=JSONResponse)
async def api_data(request: Request):
    if request.cookies.get("dash_session") != "active": return JSONResponse({"error": "Auth"}, status_code=401)
    current_gid = GUILD_ID if GUILD_ID != 0 else db.get_first_guild_id()
    if current_gid == 0:
        return JSONResponse({"settings": {"id": 0, "note": "No guilds found"}, "commands": []})
    g = db.get_guild(current_gid)
    return JSONResponse({"settings": g, "commands": db.get_custom_cmds(g['id'])})

def run_dashboard():
    uvicorn.run(app, host="127.0.0.1", port=DASHBOARD_PORT, log_level="error")

# ───────────  ДИСКОРД БОТ ───────────
intents = discord.Intents.default()
intents.message_content = True
intents.members = True
intents.voice_states = True 

bot = commands.Bot(command_prefix="!", intents=intents)
ticket_counter = 0 

# 🛡️ МОДЕРАЦИЯ
@bot.tree.command(name="ban", description="Забанить пользователя")
@app_commands.checks.has_permissions(ban_members=True)
async def ban(interaction: discord.Interaction, member: discord.Member, reason: str = "Не указана", delete_days: int = 0):
    await member.ban(reason=reason, delete_message_days=delete_days)
    embed = discord.Embed(title="🔨 Бан", description=f"{member.mention} забанен.\nПричина: `{reason}`", color=discord.Color.red())
    embed.set_footer(text=f"Модератор: {interaction.user.name}")
    await interaction.response.send_message(embed=embed)
    await send_log(interaction, "🔨 Бан", f"Пользователь: {member.mention}\nПричина: {reason}\nУдалено сообщений за: {delete_days} дн.", discord.Color.red())

@bot.tree.command(name="mute", description="Выдать мут через форму")
@app_commands.checks.has_permissions(moderate_members=True)
async def mute(interaction: discord.Interaction, member: discord.Member):
    modal = MuteModal()
    modal.member = member
    await interaction.response.send_modal(modal)

@bot.tree.command(name="warn", description="Выдать предупреждение")
@app_commands.checks.has_permissions(moderate_members=True)
async def warn(interaction: discord.Interaction, member: discord.Member, reason: str):
    db.conn.execute("INSERT INTO warnings (user_id, guild_id, moderator, reason, timestamp) VALUES (?,?,?,?,?)",
                    (member.id, interaction.guild.id, interaction.user.name, reason, datetime.datetime.now(datetime.timezone.utc).isoformat()))
    db.conn.commit()
    warns = len(db.conn.execute("SELECT id FROM warnings WHERE user_id=? AND guild_id=?", (member.id, interaction.guild.id)).fetchall())
    embed = discord.Embed(title="⚠️ Предупреждение", description=f"{member.mention} получил варн #{warns}\nПричина: `{reason}`", color=discord.Color.yellow())
    await interaction.response.send_message(embed=embed)
    await send_log(interaction, "⚠️ Варн", f"Пользователь: {member.mention}\nВарн #: {warns}\nПричина: {reason}", discord.Color.yellow())

# 📊 УРОВНИ
@bot.tree.command(name="leaderboard", description="Топ 10 игроков")
async def leaderboard(interaction: discord.Interaction):
    top = db.get_leaderboard(interaction.guild.id)
    if not top: return await interaction.response.send_message("📭 Нет данных.", ephemeral=True)
    embed = discord.Embed(title="🏆 Лидерборд сервера", color=discord.Color.gold())
    for i, row in enumerate(top, 1):
        user = interaction.guild.get_member(row["user_id"]) or f"ID: {row['user_id']}"
        embed.add_field(name=f"🥇 {i}. {getattr(user, 'name', user)}", value=f"Ур. {row['level']} | {row['xp']} XP", inline=False)
    await interaction.response.send_message(embed=embed)

@bot.tree.command(name="rank", description="Ваш уровень")
async def rank(interaction: discord.Interaction, member: discord.Member = None):
    member = member or interaction.user
    _, lvl = db.add_xp(member.id, interaction.guild.id, 0)
    xp_req = (lvl - 1) ** 2 * 100
    xp = db.conn.execute("SELECT xp FROM levels WHERE user_id=? AND guild_id=?", (member.id, interaction.guild.id)).fetchone()["xp"]
    embed = discord.Embed(title=f"📊 Ранг {member.name}", color=discord.Color.blue())
    embed.add_field(name="Уровень", value=str(lvl))
    embed.add_field(name="XP", value=f"{xp}/{xp_req}")
    embed.set_thumbnail(url=member.display_avatar.url)
    await interaction.response.send_message(embed=embed)

# 🎯 КАСТОМНЫЕ КОМАНДЫ
@bot.tree.command(name="custom_add", description="Создать команду")
@app_commands.checks.has_permissions(manage_messages=True)
async def custom_add(interaction: discord.Interaction, name: str, response: str):
    if not db.add_custom_cmd(interaction.guild.id, name, response):
        return await interaction.response.send_message("❌ Уже существует.", ephemeral=True)
    await interaction.response.send_message(f"✅ Команда `/{name}` создана.", ephemeral=True)

@bot.tree.command(name="custom", description="Выполнить команду")
async def custom_exec(interaction: discord.Interaction, name: str):
    c = db.conn.execute("SELECT response FROM custom_commands WHERE guild_id=? AND name=?", (interaction.guild.id, name))
    row = c.fetchone()
    if not row: return await interaction.response.send_message("❌ Не найдена.", ephemeral=True)
    await interaction.response.send_message(row["response"])

# ⚙️ НАСТРОЙКИ
@bot.tree.command(name="ticket_setup", description="Панель тикетов")
@app_commands.checks.has_permissions(manage_channels=True)
async def ticket_setup(interaction: discord.Interaction):
    await interaction.response.send_message("🎫 **Поддержка**\nНажми кнопку, чтобы заполнить форму.", view=TicketSetupView(), ephemeral=False)

# ───────────  СОБЫТИЯ СЕРВЕРА ───────────

@bot.event
async def on_member_join(member: discord.Member):
    role = member.guild.get_role(PLAYER_ROLE_ID)
    if role:
        try:
            await member.add_roles(role, reason="Авто-выдача при входе")
        except:
            pass 
    
    g = db.get_guild(member.guild.id)
    ch = member.guild.get_channel(g["welcome_channel"])
    if ch: 
        await ch.send(f"👋 {member.mention}, добро пожаловать! Тебе выдана роль {role.mention if role else 'участника'}.")
    
    await send_log(member.guild, "🚪 Вход участника", f"{member.mention} присоединился к серверу.", discord.Color.green())

@bot.event
async def on_member_remove(member: discord.Member):
    await send_log(member.guild, "🚪 Выход участника", f"{member.mention} покинул сервер.", discord.Color.red())

# ───────────  СОБЫТИЯ ВХОДА И ВЫХОДА (В ЧАТ) ───────────

@bot.event
async def on_member_join(member: discord.Member):
    # 1. Выдача роли Player
    role = member.guild.get_role(PLAYER_ROLE_ID)
    if role:
        try:
            await member.add_roles(role, reason="Авто-выдача при входе")
        except:
            pass 
    
    # 2. Отправка сообщения в общий чат (вместо логов)
    channel = member.guild.get_channel(WELCOME_CHANNEL_ID)
    
    if channel:
        embed = discord.Embed(
            title="🎉 Новый участник!",
            description=f"{member.mention} присоединился к нам!\nНе забудь прочитать правила.",
            color=discord.Color.green()
        )
        embed.set_thumbnail(url=member.display_avatar.url)
        embed.set_footer(text=f"ID: {member.id}")
        
        await channel.send(embed=embed)
    else:
        print(f"⚠️ Канал приветствий #{WELCOME_CHANNEL_ID} не найден!")

@bot.event
async def on_member_remove(member: discord.Member):
    # Отправка сообщения о выходе в тот же канал
    channel = member.guild.get_channel(WELCOME_CHANNEL_ID)
    
    if channel:
        embed = discord.Embed(
            title="👋 Участник покинул сервер",
            description=f"{member.name} (`{member.id}`) ушел от нас 😢",
            color=discord.Color.red()
        )
        # Если аватарка осталась в кэше, показываем её, иначе серую
        if member.display_avatar:
            embed.set_thumbnail(url=member.display_avatar.url)
            
        await channel.send(embed=embed)

# ─────────── 🔊 СИСТЕМА ГОЛОСОВЫХ КАНАЛОВ (ПО ID) ───────────

@bot.event
@bot.event
async def on_voice_state_update(member, before, after):
    # --- ЧАСТЬ 1: СОЗДАНИЕ ЛИЧНОГО КАНАЛА ---
    if after.channel and after.channel.id == VOICE_TRIGGER_CHANNEL_ID:
        category = member.guild.get_channel(VOICE_CATEGORY_ID)
        
        # Если категория не найдена или неверна, пробуем взять категорию триггер-канала как запасной вариант
        if not category or category.type != discord.ChannelType.category:
            category = after.channel.category
            
        try:
            new_channel = await member.guild.create_voice_channel(
                name=f"🔊 {member.name}",
                category=category, # Создаем строго в указанной категории
                user_limit=0
            )
            await member.move_to(new_channel)
            
            embed = discord.Embed(title="🎛 Управление каналом", description="Используйте кнопки ниже.", color=discord.Color.blue())
            view = VoiceControlView(owner_id=member.id)
            await new_channel.send(embed=embed, view=view)
            
            await send_log(member.guild, "🔊 Войс создан", f"{member.mention} создал {new_channel.mention}", discord.Color.blue())
        except Exception as e:
            print(f"Ошибка создания войса: {e}")

    # --- ЧАСТЬ 2: УДАЛЕНИЕ ПУСТЫХ КАНАЛОВ ---
    if before.channel:
        # Проверяем:
        # 1. Канал пуст
        # 2. Канал находится в категории VOICE_CATEGORY_ID (это главный критерий!)
        # 3. Это НЕ сам канал-триггер (дополнительная защита)
        
        is_empty = len(before.channel.members) == 0
        is_in_temp_category = before.channel.category and before.channel.category.id == VOICE_CATEGORY_ID
        is_not_trigger = before.channel.id != VOICE_TRIGGER_CHANNEL_ID
        
        if is_empty and is_in_temp_category and is_not_trigger:
            try:
                await before.channel.delete()
                await send_log(member.guild, "🔊 Войс удален", f"Пустой канал `{before.channel.name}` удален.", discord.Color.dark_gray())
            except discord.NotFound:
                pass
            except Exception as e:
                print(f"Ошибка удаления: {e}")

# ─────────── 📝 ЧАТ И УРОВНИ (БЕЗ ЛОГОВ) ───────────
@bot.event
async def on_message(message: discord.Message):
    if message.author.bot or not message.guild: return
    
    g = db.get_guild(message.guild.id)
    if g["auto_mod"]:
        if re.search(r"(?:https?://|discord\.gg/)", message.content) and not message.author.guild_permissions.manage_channels:
            await message.delete()
            return
            
    leveled, new_lvl = db.add_xp(message.author.id, message.guild.id)
    if leveled:
        await message.channel.send(f"🎉 {message.author.mention} достиг уровня {new_lvl}!", delete_after=10)

@bot.tree.error
async def on_app_command_error(interaction: discord.Interaction, error: app_commands.AppCommandError):
    if isinstance(error, app_commands.CheckFailure):
        await interaction.response.send_message("❌ Нет прав.", ephemeral=True)
    else:
        print(f"❌ Ошибка: {error}")

@bot.event
async def on_ready():
    await bot.tree.sync()
    print(f"✅ {bot.user.name} онлайн!")
    bot.add_view(TicketSetupView())
    bot.add_view(TicketCloseView())
    threading.Thread(target=run_dashboard, daemon=True).start()
    print(f"🌐 Дашборд: http://127.0.0.1:{DASHBOARD_PORT}")

bot.run(BOT_TOKEN)