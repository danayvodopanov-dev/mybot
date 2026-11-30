"""
SPLIX RUSSIA | Менеджер-бот
- /start: меню, заявка на Медию (фото + описание с пунктами 1-8)
- /fab: фабрика (только в чатах, разрешённых админом)
- /inv: инвентарь
- /admins: админ-панель (статистика, рассылка, обязательная подписка, админы)
- Заявки на Медию приходят всем админам с кнопками «Принять» / «Отклонить»
- Админ: /enable, /disable (в группе), /chats, /givekeys
- В группе (только админы): /givekey (id/@юз) [кол-во], /givekeyall [кол-во]
- Заявка на вывод ВС из инвентаря: кнопка в /inv → ник, сервер, сумма → админам в лс бота
  (админ нажимает «Одобрить», а «Выдано» — когда реально выдал)

ADMIN_IDS — главные админы: только они добавляют и убирают других админов.
Для обязательной подписки бот должен быть администратором канала.

Токен и ID главного админа уже вписаны ниже (можно переопределить через
переменные BOT_TOKEN / ADMIN_IDS). Необязательно: APPLICATIONS_CHAT_ID — доп. чат для копий заявок.
Запуск: python bot.py
"""
import asyncio
import html
import logging
import math
import os
import random
import re
import sqlite3
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from aiogram import BaseMiddleware, Bot, Dispatcher, F, Router
from aiogram.dispatcher.event.bases import SkipHandler
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError, TelegramRetryAfter
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import (
    CallbackQuery, ChatMemberUpdated, InlineKeyboardButton, InlineKeyboardMarkup, Message,
)
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode

TOKEN = os.environ.get("BOT_TOKEN") or "9220834065:AAEfAxX-H9ByX2fmmmb9gWsMXd5J2Khxras"
ADMIN_IDS = {int(x) for x in (os.environ.get("ADMIN_IDS") or "8018644395").split(",") if x.strip()}
APPLICATIONS_CHAT_ID = int(os.environ.get("-1005967968523") or 0)
TZ = ZoneInfo("Europe/Moscow")
CHANNEL_URL = "https://t.me/crmpgold"
REQUIRED_CHANNEL = "@crmpgold"  # обязательная подписка по умолчанию

# ---------------- Настройки игры ----------------
BASE_INCOME = 0.10          # ВС/час на 1 уровне
LEVEL_INCOME = 0.05         # прибавка за уровень
DAY_BONUS = 0.005           # за каждый день в беседе
UPGRADE_COST = 2
MAX_LEVEL = 10
MAX_REBIRTHS = 5
REBIRTH_BONUS = 0.25
MIN_COLLECT = 50
MIN_WITHDRAW = 1            # минимум ВС в заявке на вывод
BOOST_COST = 3
BOOST_SECONDS = 3600
LOTTERY_BASE = 0.05         # %
LOTTERY_PER_DAY = 0.01      # %
TITLES = [  # (название, множитель, цена в ключах)
    ("Новичок", 1.0, 0),
    ("Ремесленник", 1.2, 4),
    ("Мастер", 1.4, 7),
    ("Директор", 1.6, 11),
    ("Магнат", 2.0, 15),
]
PRIZES = ["bc30", "bc50", "bc100", "iv", "level"]

# ---------------- База данных ----------------
db = sqlite3.connect("bot.db", check_same_thread=False)
db.row_factory = sqlite3.Row
db.executescript("""
CREATE TABLE IF NOT EXISTS chats (chat_id INTEGER PRIMARY KEY);
CREATE TABLE IF NOT EXISTS factory (
    user_id INTEGER PRIMARY KEY,
    level INTEGER NOT NULL DEFAULT 1,
    title INTEGER NOT NULL DEFAULT 0,
    stored REAL NOT NULL DEFAULT 0,
    keys INTEGER NOT NULL DEFAULT 0,
    last_ts REAL NOT NULL,
    joined TEXT NOT NULL,
    boost_until REAL NOT NULL DEFAULT 0,
    rebirths INTEGER NOT NULL DEFAULT 0,
    inv_bc REAL NOT NULL DEFAULT 0,
    inv_iv INTEGER NOT NULL DEFAULT 0,
    last_chat INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS users (
    user_id INTEGER PRIMARY KEY,
    username TEXT,
    full_name TEXT,
    joined TEXT NOT NULL,
    last_seen TEXT NOT NULL,
    blocked INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY);
CREATE TABLE IF NOT EXISTS admins (user_id INTEGER PRIMARY KEY);
CREATE TABLE IF NOT EXISTS channels (
    chat_id INTEGER PRIMARY KEY,
    title TEXT NOT NULL,
    url TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS applications (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    username TEXT,
    full_name TEXT NOT NULL,
    text TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    created TEXT NOT NULL,
    decided_by TEXT,
    decided_at TEXT
);
CREATE TABLE IF NOT EXISTS app_messages (
    app_id INTEGER NOT NULL,
    chat_id INTEGER NOT NULL,
    message_id INTEGER NOT NULL,
    is_caption INTEGER NOT NULL,
    PRIMARY KEY (chat_id, message_id)
);
""")


db.executescript("""
CREATE TABLE IF NOT EXISTS withdrawals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    username TEXT,
    full_name TEXT NOT NULL,
    nick TEXT NOT NULL,
    server TEXT NOT NULL,
    amount REAL NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    created TEXT NOT NULL,
    decided_by TEXT,
    decided_at TEXT
);
CREATE TABLE IF NOT EXISTS wd_messages (
    wd_id INTEGER NOT NULL,
    chat_id INTEGER NOT NULL,
    message_id INTEGER NOT NULL,
    PRIMARY KEY (chat_id, message_id)
);
""")


# ---------------- Админы и пользователи ----------------
def is_owner(user_id: int) -> bool:
    return user_id in ADMIN_IDS


def is_admin(user_id: int) -> bool:
    return is_owner(user_id) or db.execute(
        "SELECT 1 FROM admins WHERE user_id=?", (user_id,)).fetchone() is not None


def all_admins() -> list[int]:
    extra = {r["user_id"] for r in db.execute("SELECT user_id FROM admins")}
    return sorted(ADMIN_IDS | extra)


def remember_user(user) -> None:
    """Запоминает тех, кто писал боту в личку (для статистики и рассылки)."""
    now = datetime.now(TZ).isoformat(timespec="seconds")
    db.execute(
        "INSERT INTO users (user_id, username, full_name, joined, last_seen) VALUES (?,?,?,?,?) "
        "ON CONFLICT(user_id) DO UPDATE SET username=excluded.username, "
        "full_name=excluded.full_name, last_seen=excluded.last_seen, blocked=0",
        (user.id, user.username, user.full_name, now, now),
    )
    db.commit()


def user_label(user_id: int) -> str:
    r = db.execute("SELECT username, full_name FROM users WHERE user_id=?", (user_id,)).fetchone()
    if r is None:
        return f"<code>{user_id}</code>"
    name = html.escape(r["full_name"] or "Без имени")
    if r["username"]:
        name += f" (@{r['username']})"
    return f"{name} — <code>{user_id}</code>"


def now_ts() -> float:
    return datetime.now(TZ).timestamp()


def chat_allowed(chat_id: int) -> bool:
    return db.execute("SELECT 1 FROM chats WHERE chat_id=?", (chat_id,)).fetchone() is not None


def get_factory(user_id: int, chat_id: int = 0) -> dict:
    row = db.execute("SELECT * FROM factory WHERE user_id=?", (user_id,)).fetchone()
    if row is None:
        db.execute(
            "INSERT INTO factory (user_id, last_ts, joined, last_chat) VALUES (?,?,?,?)",
            (user_id, now_ts(), datetime.now(TZ).date().isoformat(), chat_id),
        )
        db.commit()
        row = db.execute("SELECT * FROM factory WHERE user_id=?", (user_id,)).fetchone()
    f = dict(row)
    accrue(f)
    if chat_id and f["last_chat"] != chat_id:
        f["last_chat"] = chat_id
    save(f)
    return f


def save(f: dict) -> None:
    cols = [c for c in f if c != "user_id"]
    db.execute(
        f"UPDATE factory SET {', '.join(c + '=?' for c in cols)} WHERE user_id=?",
        [f[c] for c in cols] + [f["user_id"]],
    )
    db.commit()


def days_in_chat(f: dict) -> int:
    joined = datetime.fromisoformat(f["joined"]).date()
    return max(0, (datetime.now(TZ).date() - joined).days)


def base_rate(f: dict) -> float:
    return BASE_INCOME + LEVEL_INCOME * (f["level"] - 1)


def total_mult(f: dict) -> float:
    return TITLES[f["title"]][1] * (1 + REBIRTH_BONUS * f["rebirths"])


def rate(f: dict) -> float:
    return (base_rate(f) + DAY_BONUS * days_in_chat(f)) * total_mult(f)


def accrue(f: dict) -> None:
    """Начисляет доход с последнего обновления (с учётом буста x2)."""
    now = now_ts()
    dt = max(0.0, now - f["last_ts"])
    boosted = max(0.0, min(now, f["boost_until"]) - f["last_ts"])
    f["stored"] += rate(f) * (dt + boosted) / 3600
    f["last_ts"] = now


def lottery_chance(f: dict) -> float:
    return LOTTERY_BASE + LOTTERY_PER_DAY * days_in_chat(f)


# ---------------- Тексты и клавиатуры ----------------
def kb(rows):
    return InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text=t, callback_data=d) for t, d in row] for row in rows]
    )


def main_text(f: dict) -> str:
    d = days_in_chat(f)
    tname, tmult, _ = TITLES[f["title"]]
    mult = total_mult(f)
    text = (
        f"🖥 <b>Моя фабрика (Уровень {f['level']})</b>\n"
        f"⭐ <b>Титул:</b> {tname} (x{mult:.1f})\n\n"
        f"🏅 <b>Накоплено: {f['stored']:.4f} ВС</b>\n"
        f"⚙️ <b>Ключей: {f['keys']}</b>\n\n"
        f"💰 <b>Доход: {rate(f):.2f} ВС/час</b>\n"
        f"├ Базовый: {base_rate(f):.2f}\n"
        f"└ За дни: {DAY_BONUS * d:.2f} (+{DAY_BONUS} ВС/день)\n"
    )
    if f["rebirths"]:
        text += f"🔁 Возрождений: {f['rebirths']}/{MAX_REBIRTHS}\n"
    left = f["boost_until"] - now_ts()
    if left > 0:
        text += f"🔥 Буст x2 активен ещё {int(left // 60)} мин.\n"
    text += "\n"
    if f["level"] < MAX_LEVEL:
        text += f"ℹ️ Улучшение стоит {UPGRADE_COST} ключа (+{LEVEL_INCOME} ВС/час)\n"
    elif f["rebirths"] < MAX_REBIRTHS:
        text += "ℹ️ Доступно возрождение (+25% к доходу)\n"
    text += f"🎁 Лотерея: {lottery_chance(f):.2f}% каждый день в 00:00 (дней: {d})"
    return text


def main_kb(uid: int):
    f = db.execute("SELECT level, rebirths FROM factory WHERE user_id=?", (uid,)).fetchone()
    upgrade = ("📈 Улучшить", f"fab:upgrade:{uid}")
    if f and f["level"] >= MAX_LEVEL and f["rebirths"] < MAX_REBIRTHS:
        upgrade = ("🔁 Возрождение", f"fab:rebirth:{uid}")
    return kb([
        [("📤 Собрать ВС", f"fab:collect:{uid}"), upgrade],
        [("⭐ Титул", f"fab:title:{uid}"), ("🚀 Буст x2", f"fab:boost:{uid}")],
        [("ℹ️ F.A.Q", f"fab:faq:{uid}")],
    ])


def titles_text(f: dict) -> str:
    lines = ["⭐ <b>Система титулов фабрики</b>\n", "Титулы умножают ваш <b>общий доход</b> (база + бонусы):\n"]
    for i, (name, mult, cost) in enumerate(TITLES):
        icon = "✅" if i <= f["title"] else "⭐"
        keys_word = "ключей" if cost in (0, 7, 11, 15) else "ключа"
        lines.append(f'{icon} "{name}": x{mult} (Цена: {cost} {keys_word})')
    return "\n".join(lines)


BOOST_TEXT = (
    "🚀 <b>Буст x2 для Фабрики</b>\n\n"
    "ℹ️ <b>Что дает буст:</b>\n"
    "Удваивает весь ваш доход (база + бонусы) на 1 час.\n"
    "Эффект суммируется по времени при повторной активации.\n\n"
    f"💎 <b>Цена: {BOOST_COST} ключа</b>"
)

FAQ_TEXT = (
    "ℹ️ <b>F.A.Q по Фабрике</b>\n\n"
    "🏅 <b>Доход (ВС/час):</b>\n"
    "• Базовая ставка растет с уровнем фабрики\n"
    "• Бонус за дни: +0.005 за каждый день в беседе\n"
    "• Титулы: Умножают весь доход (до x3.0)\n"
    "• Буст: Удвоение дохода (x2) на 1 час\n\n"
    "✈️ <b>Улучшение:</b>\n"
    "• Уровень: 2 ключа (улучшает базу)\n"
    "• Титул: Покупается за ключи в меню\n"
    "• Возрождение: Доступно на 10 уровне. Сбрасывает уровень, но дает +25% к общему доходу (макс. 5)\n\n"
    "🎁 <b>Лотерея:</b>\n"
    "• <b>Шанс:</b> Базовый шанс 0.05%, за каждый день в беседе увеличивается на 0.01%\n"
    "• <b>Призы:</b> 30 ВС, 50 ВС, 100 ВС, 5.000.000 ИВ, +1 уровень фабрики"
)

START_TEXT = (
    "🎮 <b>SPLIX RUSSIA</b> — официальный бот проекта, через который можно подать заявление "
    "на сотрудничество и связаться с администрацией по любым вопросам\n\n"
    "↗️ <b>Полезные ссылки:</b>\n"
    "• Сайт: скоро появится\n"
    "• Форум: скоро появится\n"
    "• Канал: t.me/crmpgold\n\n"
    "Выберите действие из меню ниже:"
)

FORM_TEXT = (
    "🎬 <b>Форма заявки на MEDIA</b>\n\n"
    "Заполните форму одним сообщением (обязательно прикрепите скриншот статистики к сообщению с заявкой):\n\n"
    "1. Где вы будете снимать (TikTok/YouTube Shorts/Стримы/Другое):\n"
    "2. Ваш игровой никнейм (если есть):\n"
    "3. Ссылка на ваш профиль, где вы будете снимать видео:\n"
    "4. Сколько у вас в среднем просмотров:\n"
    "5. На какое сотрудничество рассчитываете (реальная/игровая зп):\n"
    "6. Скриншот статистики (за неделю):\n"
    "7. На каком сервере играете:\n"
    "8. Как с вами связаться (TG ЮЗ):\n\n"
    "⚠️ <b>ВНИМАНИЕ:</b> Скриншот статистики должен быть прикреплен как фото, "
    "а текст заявки (пункты 1-8) должен быть написан в описании к этой фотографии!"
)

BAD_FORMAT_TEXT = (
    "❌ Заявка оформлена неверно. Отправьте <b>одним сообщением</b>: скриншот статистики как фото, "
    "а в описании к нему — текст заявки с пунктами 1-8."
)

SENT_TEXT = (
    "Ваше заявление на Медию Партнёрство с SPLIX RUSSIA успешно отправлено. "
    "В течение 48 часов мы ответим на вашу заявку с вердиктом."
)

APPROVE_TEXT = (
    "✅ <b>Ваша заявка на Медию одобрена!</b>\n\n"
    "Администрация SPLIX RUSSIA свяжется с вами."
)

REJECT_TEXT = (
    "❌ <b>Ваша заявка на Медию отклонена.</b>\n\n"
    "📌 У вас недостаточно просмотров (минимум 1000). Ваше заявление скорее всего было отклонено "
    "по следующим причинам:\n\n"
    "1. На канале нет 3 видео про наш проект\n"
    "2. На канале нет стабильных 1000+ просмотров (чтоб большинство видео набрали 1000 просмотров)\n"
    "3. На канале нет 70+ подписчиков (возможны исключения)\n"
    "4. Формат роликов должен быть про SAMP/CRMP сферу\n\n"
    "Пожалуйста, заполните форму заново одним сообщением, учитывая все требования."
)

router = Router()


class Media(StatesGroup):
    waiting = State()


class Admin(StatesGroup):
    broadcast = State()
    broadcast_confirm = State()
    add_channel = State()
    add_admin = State()


class Withdraw(StatesGroup):
    nick = State()
    server = State()
    amount = State()


# ---------------- Обязательная подписка ----------------
async def missing_channels(bot: Bot, user_id: int) -> list:
    missing = []
    for ch in db.execute("SELECT * FROM channels").fetchall():
        try:
            m = await bot.get_chat_member(ch["chat_id"], user_id)
        except Exception:
            # бота убрали из канала и т.п. — не блокируем из-за этого всех пользователей
            logging.exception("subscription check failed for %s", ch["chat_id"])
            continue
        if m.status in ("left", "kicked") or (m.status == "restricted" and not m.is_member):
            missing.append(ch)
    return missing


def sub_kb(channels: list, uid: int) -> InlineKeyboardMarkup:
    rows = [[InlineKeyboardButton(text=f"📣 {c['title']}", url=c["url"])] for c in channels]
    rows.append([InlineKeyboardButton(text="✅ Я подписался", callback_data=f"sub:check:{uid}")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


SUB_TEXT = "🔒 <b>Чтобы пользоваться ботом, подпишитесь на каналы ниже</b>, затем нажмите «Я подписался»."


class AccessMiddleware(BaseMiddleware):
    """Запоминает пользователей и проверяет обязательную подписку."""

    async def __call__(self, handler, event, data):
        user = event.from_user
        if user is None or user.is_bot:
            return await handler(event, data)

        if isinstance(event, CallbackQuery):
            chat = event.message.chat if event.message else None
            payload = event.data or ""
            if payload.startswith("sub:"):
                gated = False
            else:
                gated = payload.startswith(("fab:", "media:")) or bool(chat and chat.type == "private")
        else:
            chat = event.chat
            if chat.type == "private":
                gated = True
            else:  # в группах проверяем только команды бота, обычные сообщения не трогаем
                gated = bool(re.match(r"/(fab|inv)(@\w+)?(\s|$)", event.text or "")) and chat_allowed(chat.id)

        if chat and chat.type == "private":
            remember_user(user)

        if gated and not is_admin(user.id):
            missing = await missing_channels(data["bot"], user.id)
            if missing:
                if isinstance(event, CallbackQuery):
                    await event.answer("Сначала подпишитесь на обязательные каналы.", show_alert=True)
                    if chat and chat.type == "private":
                        await event.message.answer(SUB_TEXT, reply_markup=sub_kb(missing, user.id))
                else:
                    await event.answer(SUB_TEXT, reply_markup=sub_kb(missing, user.id))
                return None
        return await handler(event, data)


@router.callback_query(F.data.startswith("sub:check:"))
async def sub_check(call: CallbackQuery, bot: Bot):
    if call.from_user.id != int(call.data.split(":")[2]):
        await call.answer("Эта кнопка не для вас.", show_alert=True)
        return
    if await missing_channels(bot, call.from_user.id):
        await call.answer("Вы подписаны ещё не на все каналы.", show_alert=True)
        return
    await call.answer("Спасибо! Доступ открыт.")
    if call.message.chat.type == "private":
        await call.message.edit_text(START_TEXT, reply_markup=start_kb(), disable_web_page_preview=True)
    else:
        await call.message.edit_text("✅ Подписка подтверждена. Отправьте команду ещё раз.")


def start_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🎬 Подать на Медию", callback_data="media:start")],
        [InlineKeyboardButton(text="📣 Канал проекта", url=CHANNEL_URL)],
    ])


# ---------------- /start и заявка на Медию ----------------
@router.message(CommandStart(deep_link=True), F.chat.type == "private")
async def start_deeplink(message: Message, command: CommandObject, state: FSMContext):
    if command.args != "withdraw":
        raise SkipHandler  # обычный /start с другой ссылкой
    await withdraw_begin(message, state)


@router.message(CommandStart(), F.chat.type == "private")
async def cmd_start(message: Message, state: FSMContext):
    await state.clear()
    await message.answer(START_TEXT, reply_markup=start_kb(), disable_web_page_preview=True)


# ---------------- Админ-панель /admins ----------------
PANEL_TEXT = "🛠 <b>Админ-панель SPLIX RUSSIA</b>\n\nВыберите раздел:"


def panel_kb() -> InlineKeyboardMarkup:
    return kb([
        [("📊 Статистика бота", "adm:stats")],
        [("📨 Рассылка", "adm:broadcast")],
        [("📣 Обязательная подписка", "adm:channels")],
        [("👮 Админы бота", "adm:admins")],
        [("✖️ Закрыть", "adm:close")],
    ])


def back_kb() -> InlineKeyboardMarkup:
    return kb([[("↩️ Назад", "adm:main")]])


def cancel_kb() -> InlineKeyboardMarkup:
    return kb([[("✖️ Отмена", "adm:main")]])


def stats_text() -> str:
    def one(sql, *args):
        return db.execute(sql, args).fetchone()[0]

    today = datetime.now(TZ).date()
    week = (today - timedelta(days=6)).isoformat()
    apps = "SELECT COUNT(*) FROM applications WHERE status=?"
    return (
        "📊 <b>Статистика бота</b>\n\n"
        "👥 <b>Пользователи (личка)</b>\n"
        f"├ Всего: {one('SELECT COUNT(*) FROM users')}\n"
        f"├ Новых сегодня: {one('SELECT COUNT(*) FROM users WHERE joined>=?', today.isoformat())}\n"
        f"├ Новых за 7 дней: {one('SELECT COUNT(*) FROM users WHERE joined>=?', week)}\n"
        f"├ Активных сегодня: {one('SELECT COUNT(*) FROM users WHERE last_seen>=?', today.isoformat())}\n"
        f"└ Заблокировали бота (по рассылкам): {one('SELECT COUNT(*) FROM users WHERE blocked=1')}\n\n"
        "🎬 <b>Заявки на MEDIA</b>\n"
        f"├ Всего: {one('SELECT COUNT(*) FROM applications')}\n"
        f"├ ⏳ Ожидают: {one(apps, 'pending')}\n"
        f"├ ✅ Принято: {one(apps, 'ok')}\n"
        f"└ ❌ Отклонено: {one(apps, 'no')}\n\n"
        "🏭 <b>Фабрика</b>\n"
        f"├ Игроков: {one('SELECT COUNT(*) FROM factory')}\n"
        f"└ Подключённых чатов: {one('SELECT COUNT(*) FROM chats')}\n\n"
        f"👮 Админов: {len(all_admins())}\n"
        f"📣 Обязательных каналов: {one('SELECT COUNT(*) FROM channels')}"
    )


def channels_view():
    rows = db.execute("SELECT * FROM channels").fetchall()
    text = "📣 <b>Обязательная подписка</b>\n\n"
    if rows:
        text += "\n".join(f'• <a href="{html.escape(r["url"])}">{html.escape(r["title"])}</a>' for r in rows)
        text += "\n\nНажмите на канал ниже, чтобы убрать его."
    else:
        text += "Каналов пока нет."
    buttons = [[(f"🗑 {r['title']}", f"adm:delch:{r['chat_id']}")] for r in rows]
    buttons.append([("➕ Добавить канал", "adm:addch")])
    buttons.append([("↩️ Назад", "adm:main")])
    return text, kb(buttons)


def admins_view(viewer: int):
    text = "👮 <b>Админы бота</b>\n\n"
    buttons = []
    for uid in all_admins():
        role = "👑 главный" if is_owner(uid) else "👮 админ"
        text += f"• {role}: {user_label(uid)}\n"
        if is_owner(viewer) and not is_owner(uid):
            buttons.append([(f"🗑 Убрать {uid}", f"adm:deladm:{uid}")])
    if is_owner(viewer):
        buttons.append([("➕ Добавить админа", "adm:addadm")])
    else:
        text += "\n<i>Добавлять и убирать админов могут только главные админы.</i>"
    buttons.append([("↩️ Назад", "adm:main")])
    return text, kb(buttons)


@router.message(Command("admins"), F.chat.type == "private")
async def cmd_admins(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    await state.clear()
    await message.answer(PANEL_TEXT, reply_markup=panel_kb())


@router.callback_query(F.data.startswith("adm:"))
async def admin_callbacks(call: CallbackQuery, state: FSMContext, bot: Bot):
    uid = call.from_user.id
    if not is_admin(uid) or call.message.chat.type != "private":
        await call.answer("Только для администрации.", show_alert=True)
        return
    parts = call.data.split(":")
    action = parts[1]

    async def show(text, markup):
        try:
            await call.message.edit_text(text, reply_markup=markup, disable_web_page_preview=True)
        except TelegramBadRequest:
            pass  # сообщение не изменилось

    if action in ("addadm", "deladm") and not is_owner(uid):
        await call.answer("Это могут делать только главные админы.", show_alert=True)
        return

    if action == "bcsend":
        data = await state.get_data()
        if await state.get_state() != Admin.broadcast_confirm.state or "bc_msg" not in data:
            await call.answer("Эта рассылка уже отправлена или отменена.", show_alert=True)
            return
        await state.clear()
        await call.answer("Рассылка запущена")
        await show("📨 Рассылка идёт… Отчёт придёт, когда она закончится.", None)
        task = asyncio.create_task(run_broadcast(bot, uid, data["bc_chat"], data["bc_msg"]))
        background_tasks.add(task)
        task.add_done_callback(background_tasks.discard)
        return

    await state.clear()

    if action == "main":
        await show(PANEL_TEXT, panel_kb())
    elif action == "close":
        await call.message.delete()
    elif action == "stats":
        await show(stats_text(), kb([[("🔄 Обновить", "adm:stats")], [("↩️ Назад", "adm:main")]]))
    elif action == "broadcast":
        await state.set_state(Admin.broadcast)
        await show(
            "📨 <b>Рассылка</b>\n\nОтправьте одно сообщение: текст, фото, видео или файл (с подписью). "
            "Перед отправкой я попрошу подтверждение.",
            cancel_kb(),
        )
    elif action == "channels":
        await show(*channels_view())
    elif action == "addch":
        await state.set_state(Admin.add_channel)
        await show(
            "➕ <b>Добавление канала</b>\n\n"
            "1. Сделайте бота администратором канала.\n"
            "2. Пришлите сюда <code>@username</code> канала, его ID (<code>-100…</code>) "
            "или перешлите любой пост из него.",
            cancel_kb(),
        )
    elif action == "delch":
        db.execute("DELETE FROM channels WHERE chat_id=?", (int(parts[2]),))
        db.commit()
        await show(*channels_view())
    elif action == "admins":
        await show(*admins_view(uid))
    elif action == "addadm":
        await state.set_state(Admin.add_admin)
        await show(
            "➕ <b>Новый админ</b>\n\nПришлите его числовой ID, <code>@username</code> "
            "(если он уже писал боту) или перешлите его сообщение.",
            cancel_kb(),
        )
    elif action == "deladm":
        db.execute("DELETE FROM admins WHERE user_id=?", (int(parts[2]),))
        db.commit()
        await show(*admins_view(uid))
    await call.answer()


def is_command(message: Message) -> bool:
    return bool(message.text and message.text.startswith("/"))


@router.message(Admin.broadcast, F.chat.type == "private")
async def broadcast_preview(message: Message, state: FSMContext):
    if is_command(message):
        raise SkipHandler
    if not is_admin(message.from_user.id):
        await state.clear()
        return
    if message.media_group_id:
        await message.answer("Альбомы не поддерживаются. Отправьте одно фото или видео.", reply_markup=cancel_kb())
        return
    await state.update_data(bc_chat=message.chat.id, bc_msg=message.message_id)
    await state.set_state(Admin.broadcast_confirm)
    count = db.execute("SELECT COUNT(*) FROM users WHERE blocked=0").fetchone()[0]
    await message.reply(
        f"Отправить это сообщение? Получателей: <b>{count}</b>\n"
        "<i>Не удаляйте его, пока идёт рассылка.</i>",
        reply_markup=kb([[("✅ Отправить", "adm:bcsend"), ("✖️ Отмена", "adm:main")]]),
    )


background_tasks: set = set()


async def run_broadcast(bot: Bot, admin_id: int, from_chat: int, message_id: int) -> None:
    ids = [r["user_id"] for r in db.execute("SELECT user_id FROM users WHERE blocked=0")]
    sent = blocked = failed = 0
    for user_id in ids:
        for _ in range(3):
            try:
                await bot.copy_message(user_id, from_chat, message_id)
                sent += 1
                break
            except TelegramRetryAfter as e:
                await asyncio.sleep(e.retry_after + 1)
            except TelegramForbiddenError:
                db.execute("UPDATE users SET blocked=1 WHERE user_id=?", (user_id,))
                db.commit()
                blocked += 1
                break
            except Exception:
                logging.exception("broadcast to %s failed", user_id)
                failed += 1
                break
        else:
            failed += 1
        await asyncio.sleep(0.05)  # не упираемся в лимиты Telegram
    await bot.send_message(
        admin_id,
        f"📨 <b>Рассылка завершена</b>\n\n✅ Доставлено: {sent}\n"
        f"🚫 Заблокировали бота: {blocked}\n⚠️ Ошибки: {failed}",
        reply_markup=back_kb(),
    )


@router.message(Admin.add_channel, F.chat.type == "private")
async def add_channel(message: Message, state: FSMContext, bot: Bot):
    if is_command(message):
        raise SkipHandler
    if not is_admin(message.from_user.id):
        await state.clear()
        return
    origin_chat = getattr(message.forward_origin, "chat", None)
    raw = (message.text or "").strip()
    link = re.fullmatch(r"(?:https?://)?t\.me/([A-Za-z]\w{3,})/?", raw)
    if origin_chat:
        target = origin_chat.id
    elif link:
        target = "@" + link.group(1)
    elif re.fullmatch(r"@[A-Za-z]\w{3,}", raw):
        target = raw
    elif re.fullmatch(r"-100\d+", raw):
        target = int(raw)
    else:
        await message.answer("Пришлите @username, ID (-100…) или перешлите пост из канала.", reply_markup=cancel_kb())
        return
    try:
        chat = await bot.get_chat(target)
        me = await bot.get_chat_member(chat.id, bot.id)
        if chat.type not in ("channel", "supergroup") or me.status != "administrator":
            raise ValueError("bot is not admin")
        if chat.username:
            url = f"https://t.me/{chat.username}"
        else:  # приватный канал: нужна пригласительная ссылка
            url = (await bot.create_chat_invite_link(chat.id)).invite_link
    except Exception:
        logging.exception("add channel failed")
        await message.answer(
            "❌ Не получилось добавить. Проверьте, что это канал, а бот в нём администратор "
            "(для приватного канала нужно право приглашать пользователей). Пришлите канал ещё раз.",
            reply_markup=cancel_kb(),
        )
        return
    db.execute(
        "INSERT OR REPLACE INTO channels (chat_id, title, url) VALUES (?,?,?)",
        (chat.id, chat.title or str(chat.id), url),
    )
    db.commit()
    await state.clear()
    text, markup = channels_view()
    await message.answer("✅ Канал добавлен.\n\n" + text, reply_markup=markup, disable_web_page_preview=True)


@router.message(Admin.add_admin, F.chat.type == "private")
async def add_admin(message: Message, state: FSMContext, bot: Bot):
    if is_command(message):
        raise SkipHandler
    if not is_owner(message.from_user.id):
        await state.clear()
        return
    sender = getattr(message.forward_origin, "sender_user", None)
    raw = (message.text or "").strip()
    new_id = None
    if message.forward_origin:  # из пересланного берём только автора, не текст
        if sender and not sender.is_bot:
            new_id = sender.id
    elif re.fullmatch(r"\d{4,15}", raw):
        new_id = int(raw)
    elif raw.startswith("@"):
        row = db.execute(
            "SELECT user_id FROM users WHERE lower(username)=?", (raw[1:].lower(),)).fetchone()
        new_id = row["user_id"] if row else None
    if new_id is None:
        await message.answer(
            "❌ Не удалось определить пользователя (возможно, он скрыл профиль при пересылке "
            "или не писал боту). Пришлите его числовой ID.",
            reply_markup=cancel_kb(),
        )
        return
    await state.clear()
    if is_admin(new_id):
        await message.answer("Этот пользователь уже админ.", reply_markup=back_kb())
        return
    db.execute("INSERT INTO admins (user_id) VALUES (?)", (new_id,))
    db.commit()
    note = ""
    try:
        await bot.send_message(new_id, "👮 Вас назначили админом бота SPLIX RUSSIA. Панель: /admins")
    except Exception:
        note = "\n⚠️ Пусть он нажмёт /start в боте, иначе заявки и уведомления до него не дойдут."
    text, markup = admins_view(message.from_user.id)
    await message.answer(f"✅ Админ добавлен.{note}\n\n{text}", reply_markup=markup)


# ---------------- Заявка на Медию ----------------
FIELDS = [  # (начало вопроса из формы, заголовок в карточке)
    ("где вы будете", "🎥 Платформа"),
    ("ваш игровой", "🎮 Игровой ник"),
    ("ссылка на", "🔗 Профиль"),
    ("сколько у вас", "👁 Средние просмотры"),
    ("на какое", "💰 Сотрудничество"),
    ("скриншот", "📊 Статистика за неделю"),
    ("на каком", "🌐 Сервер"),
    ("как с вами", "✈️ Связь (TG)"),
]
POINT_RE = re.compile(r"^[ \t]*([1-8])[\.\)](?!\d)", flags=re.M)
STATUS_LINES = {"pending": "⏳ <b>Ожидает решения</b>", "ok": "✅ <b>ПРИНЯТА</b>", "no": "❌ <b>ОТКЛОНЕНА</b>"}


def parse_form(text: str) -> dict:
    """Возвращает {номер пункта: ответ}, убирая скопированный текст вопроса."""
    marks = list(POINT_RE.finditer(text))
    answers = {}
    for i, m in enumerate(marks):
        end = marks[i + 1].start() if i + 1 < len(marks) else len(text)
        num = int(m.group(1))
        value = text[m.end():end].strip()
        if value.lower().startswith(FIELDS[num - 1][0]) and ":" in value:
            value = value.split(":", 1)[1].strip()
        answers[num] = value
    return answers


def clip(value: str, limit: int) -> str:
    return value if len(value) <= limit else value[: limit - 1] + "…"


def app_card(app) -> str:
    card = build_card(app, 4096)
    # лимит сообщения Telegram — 4096: сокращаем ответы, только если иначе не влезет
    return card if visible_len(card) <= 3900 else build_card(app, 380)


def build_card(app, limit: int) -> str:
    answers = parse_form(app["text"])
    username = f"@{app['username']}" if app["username"] else "нет"
    created = datetime.fromisoformat(app["created"]).strftime("%d.%m.%Y %H:%M")
    lines = [
        f"🎬 <b>ЗАЯВКА НА MEDIA №{app['id']}</b>",
        "━━━━━━━━━━━━━━",
        f'👤 <a href="tg://user?id={app["user_id"]}">{html.escape(clip(app["full_name"], 64))}</a>',
        f"🔹 Юзернейм: {username}",
        f"🆔 <code>{app['user_id']}</code>",
        f"🕒 {created} МСК",
        "━━━━━━━━━━━━━━",
    ]
    for num, (_, label) in enumerate(FIELDS, 1):
        value = answers.get(num) or ("см. фото" if num == 6 else "—")
        lines.append(f"<b>{label}:</b> {html.escape(clip(value, limit))}")
    lines.append("━━━━━━━━━━━━━━")
    status = STATUS_LINES[app["status"]]
    if app["decided_by"]:
        decided = datetime.fromisoformat(app["decided_at"]).strftime("%d.%m %H:%M")
        status += f"\n👮 {html.escape(clip(app['decided_by'], 64))}, {decided}"
    lines.append(status)
    return "\n".join(lines)


def visible_len(markup_text: str) -> int:
    """Длина так, как её считает Telegram: без тегов, в UTF-16."""
    plain = html.unescape(re.sub(r"<[^>]+>", "", markup_text))
    return len(plain.encode("utf-16-le")) // 2


def decision_kb(app_id: int) -> InlineKeyboardMarkup:
    return kb([[("✅ Принять", f"app:ok:{app_id}"), ("❌ Отклонить", f"app:no:{app_id}")]])


async def deliver_application(bot: Bot, app, photo_id: str) -> int:
    """Отправляет карточку всем админам. Возвращает, скольким чатам доставлено."""
    card = app_card(app)
    # запас под строку о решении, которая добавится позже (лимит подписи — 1024)
    as_caption = visible_len(card) <= 900
    targets = all_admins()
    if APPLICATIONS_CHAT_ID and APPLICATIONS_CHAT_ID not in targets:
        targets.append(APPLICATIONS_CHAT_ID)
    delivered = 0
    for chat_id in targets:
        try:
            if as_caption:
                sent = await bot.send_photo(chat_id, photo_id, caption=card, reply_markup=decision_kb(app["id"]))
            else:  # длинная заявка: фото отдельно, карточка сообщением под ним
                photo = await bot.send_photo(chat_id, photo_id, caption=f"📊 Статистика к заявке №{app['id']}")
                sent = await bot.send_message(
                    chat_id, card, reply_markup=decision_kb(app["id"]),
                    reply_to_message_id=photo.message_id, disable_web_page_preview=True,
                )
        except Exception:
            logging.exception("application %s: cannot send to %s", app["id"], chat_id)
            continue
        db.execute(
            "INSERT INTO app_messages (app_id, chat_id, message_id, is_caption) VALUES (?,?,?,?)",
            (app["id"], chat_id, sent.message_id, int(as_caption)),
        )
        db.commit()
        delivered += 1
    return delivered


def get_application(app_id: int):
    return db.execute("SELECT * FROM applications WHERE id=?", (app_id,)).fetchone()


@router.callback_query(F.data == "media:start")
async def media_start(call: CallbackQuery, state: FSMContext):
    await state.set_state(Media.waiting)
    await call.message.answer(FORM_TEXT)
    await call.answer()


@router.message(Media.waiting, F.chat.type == "private", F.photo)
async def media_submit(message: Message, state: FSMContext, bot: Bot):
    caption = message.caption or ""
    if len(set(POINT_RE.findall(caption))) < 8:
        await message.answer(BAD_FORMAT_TEXT)
        return
    u = message.from_user
    if db.execute("SELECT 1 FROM applications WHERE user_id=? AND status='pending'", (u.id,)).fetchone():
        await state.clear()
        await message.answer("⏳ Ваша прошлая заявка ещё на рассмотрении. Дождитесь ответа.")
        return
    # состояние сбрасываем до отправки, чтобы не принять дубль
    await state.clear()
    cur = db.execute(
        "INSERT INTO applications (user_id, username, full_name, text, created) VALUES (?,?,?,?,?)",
        (u.id, u.username, u.full_name, caption, datetime.now(TZ).isoformat(timespec="seconds")),
    )
    db.commit()
    app = get_application(cur.lastrowid)
    if not await deliver_application(bot, app, message.photo[-1].file_id):
        db.execute("DELETE FROM applications WHERE id=?", (app["id"],))
        db.commit()
        await state.set_state(Media.waiting)
        await message.answer("⚠️ Не удалось передать заявку администрации. Попробуйте отправить её позже.")
        return
    await message.answer(SENT_TEXT)


@router.message(Media.waiting, F.chat.type == "private")
async def media_bad(message: Message):
    if is_command(message):
        raise SkipHandler
    await message.answer(BAD_FORMAT_TEXT)


@router.callback_query(F.data.startswith("app:"))
async def app_decision(call: CallbackQuery, bot: Bot):
    if not is_admin(call.from_user.id):
        await call.answer("Только для администрации.", show_alert=True)
        return
    _, action, raw_id = call.data.split(":")
    if action not in ("ok", "no"):
        await call.answer()
        return
    app_id = int(raw_id)
    # обновляется только ожидающая заявка: два админа не смогут решить её дважды
    cur = db.execute(
        "UPDATE applications SET status=?, decided_by=?, decided_at=? WHERE id=? AND status='pending'",
        (action, call.from_user.full_name, datetime.now(TZ).isoformat(timespec="seconds"), app_id),
    )
    db.commit()
    app = get_application(app_id)
    if app is None:
        await call.answer("Заявка не найдена.", show_alert=True)
        return
    first = cur.rowcount == 1
    if first:
        try:
            await bot.send_message(app["user_id"], APPROVE_TEXT if action == "ok" else REJECT_TEXT)
            result, alert = "Готово, пользователь уведомлён", False
        except Exception:
            logging.exception("application %s: cannot notify user", app_id)
            result, alert = "Решение сохранено, но написать пользователю не удалось.", True
        await call.answer(result, show_alert=alert)
    else:
        verdict = "принята" if app["status"] == "ok" else "отклонена"
        await call.answer(f"Заявка уже {verdict}: {app['decided_by']}", show_alert=True)

    # обновляем карточку у всех админов и убираем кнопки
    card = app_card(app)
    for m in db.execute("SELECT * FROM app_messages WHERE app_id=?", (app_id,)).fetchall():
        try:
            if m["is_caption"]:
                await bot.edit_message_caption(
                    chat_id=m["chat_id"], message_id=m["message_id"], caption=card, reply_markup=None)
            else:
                await bot.edit_message_text(
                    card, chat_id=m["chat_id"], message_id=m["message_id"],
                    reply_markup=None, disable_web_page_preview=True)
        except Exception:
            logging.warning("application %s: cannot update card in %s", app_id, m["chat_id"])


# ---------------- Админ-команды ----------------
@router.message(Command("enable"), F.chat.type.in_({"group", "supergroup"}))
async def cmd_enable(message: Message):
    if not is_admin(message.from_user.id):
        return
    db.execute("INSERT OR IGNORE INTO chats (chat_id) VALUES (?)", (message.chat.id,))
    db.commit()
    await message.reply("✅ Фабрика включена в этом чате. Команды: /fab, /inv")


@router.message(Command("disable"), F.chat.type.in_({"group", "supergroup"}))
async def cmd_disable(message: Message):
    if not is_admin(message.from_user.id):
        return
    db.execute("DELETE FROM chats WHERE chat_id=?", (message.chat.id,))
    db.commit()
    await message.reply("🚫 Фабрика выключена в этом чате.")


@router.message(Command("chats"), F.chat.type == "private")
async def cmd_chats(message: Message, bot: Bot):
    if not is_admin(message.from_user.id):
        return
    rows = db.execute("SELECT chat_id FROM chats").fetchall()
    if not rows:
        await message.answer("Ни одна группа не подключена. Добавьте бота в группу и отправьте там /enable")
        return
    lines = []
    for r in rows:
        try:
            chat = await bot.get_chat(r["chat_id"])
            lines.append(f"• {html.escape(chat.title or str(r['chat_id']))} (<code>{r['chat_id']}</code>)")
        except Exception:
            lines.append(f"• <code>{r['chat_id']}</code>")
    await message.answer("Фабрика работает в чатах:\n" + "\n".join(lines))


@router.message(Command("givekeys"))
async def cmd_givekeys(message: Message, bot: Bot):
    """/givekeys 5 (ответом на сообщение) или /givekeys <user_id> 5"""
    if not is_admin(message.from_user.id):
        return
    args = (message.text or "").split()[1:]
    try:
        if message.reply_to_message:
            uid, n = message.reply_to_message.from_user.id, int(args[0])
        else:
            uid, n = int(args[0]), int(args[1])
    except (IndexError, ValueError):
        await message.reply("Использование: /givekeys 5 (ответом на сообщение) или /givekeys user_id 5")
        return
    f = get_factory(uid)
    f["keys"] = max(0, f["keys"] + n)
    save(f)
    await message.reply(f"🔑 Теперь у пользователя {uid} ключей: {f['keys']}")


# ---------------- Выдача ключей в группе (только админы) ----------------
GROUP_CHAT = F.chat.type.in_({"group", "supergroup"})
NUM_RE = re.compile(r"[0-9]{1,6}")


def find_user_id(raw: str):
    raw = raw.strip()
    if re.fullmatch(r"[0-9]{4,15}", raw):
        return int(raw)
    row = db.execute(
        "SELECT user_id FROM users WHERE lower(username)=?", (raw.lstrip("@").lower(),)).fetchone()
    return row["user_id"] if row else None


@router.message(Command("givekeyall"), GROUP_CHAT)
async def cmd_givekeyall(message: Message, command: CommandObject):
    if not message.from_user or not is_admin(message.from_user.id):
        return
    arg = (command.args or "").strip()
    if not NUM_RE.fullmatch(arg) or int(arg) <= 0:
        await message.reply("Использование: /givekeyall [кол-во]")
        return
    n = int(arg)
    # игроки появляются в таблице фабрики, даже если ещё не открывали /fab
    db.execute(
        "INSERT OR IGNORE INTO factory (user_id, last_ts, joined) SELECT user_id, ?, ? FROM users",
        (now_ts(), datetime.now(TZ).date().isoformat()),
    )
    cur = db.execute("UPDATE factory SET keys = keys + ?", (n,))
    db.commit()
    await message.reply(f"🔑 Выдано по <b>{n}</b> ключ(ей) всем игрокам: <b>{cur.rowcount}</b> чел.")


@router.message(Command("givekey"), GROUP_CHAT)
async def cmd_givekey(message: Message, command: CommandObject, bot: Bot):
    if not message.from_user or not is_admin(message.from_user.id):
        return
    usage = (
        "Использование:\n/givekey (id или @юзернейм) [кол-во]\n"
        "или ответом на сообщение: /givekey [кол-во]"
    )
    args = (command.args or "").split()
    replied = message.reply_to_message
    if len(args) == 1 and replied and replied.from_user and not replied.from_user.is_bot:
        uid, count = replied.from_user.id, args[0]
    elif len(args) == 2:
        uid, count = find_user_id(args[0]), args[1]
        if uid is None:
            await message.reply(
                "❌ Пользователь не найден. Он должен хотя бы раз написать боту в личку. "
                "Либо укажите числовой ID, либо ответьте командой на его сообщение."
            )
            return
    else:
        await message.reply(usage)
        return
    if not NUM_RE.fullmatch(count) or int(count) <= 0:
        await message.reply(usage)
        return
    n = int(count)
    f = get_factory(uid)
    f["keys"] += n
    save(f)
    await message.reply(f"🔑 Выдано <b>{n}</b> ключ(ей): {user_label(uid)}\nТеперь у него: <b>{f['keys']}</b>")
    try:
        await bot.send_message(uid, f"🔑 Вам выдали ключей: <b>{n}</b>. Всего: <b>{f['keys']}</b>")
    except Exception:
        pass  # человек не запускал бота в личке


# ---------------- Заявка на вывод ВС ----------------
WD_STATUS = {
    "pending": "⏳ <b>Ожидает решения</b>",
    "approved": "✅ <b>ОДОБРЕНА</b> — ждёт выдачи",
    "given": "🎁 <b>ВЫДАНО</b>",
    "rejected": "❌ <b>ОТКЛОНЕНА</b> (ВС вернулись игроку)",
}


def fmt_bc(x: float) -> str:
    return f"{x:.2f}".rstrip("0").rstrip(".")


def get_withdrawal(wd_id: int):
    return db.execute("SELECT * FROM withdrawals WHERE id=?", (wd_id,)).fetchone()


def wd_cancel_kb() -> InlineKeyboardMarkup:
    return kb([[("✖️ Отмена", "wd:cancel")]])


def wd_card(w) -> str:
    username = f"@{w['username']}" if w["username"] else "нет"
    created = datetime.fromisoformat(w["created"]).strftime("%d.%m.%Y %H:%M")
    lines = [
        f"💸 <b>ЗАЯВКА НА ВЫВОД №{w['id']}</b>",
        "━━━━━━━━━━━━━━",
        f'👤 <a href="tg://user?id={w["user_id"]}">{html.escape(clip(w["full_name"], 64))}</a>',
        f"🔹 Юзернейм: {username}",
        f"🆔 <code>{w['user_id']}</code>",
        f"🕒 {created} МСК",
        "━━━━━━━━━━━━━━",
        f"🎮 <b>Ник в игре:</b> {html.escape(w['nick'])}",
        f"🌐 <b>Сервер:</b> {html.escape(w['server'])}",
        f"💰 <b>Сумма:</b> {fmt_bc(w['amount'])} ВС",
        "━━━━━━━━━━━━━━",
        WD_STATUS[w["status"]],
    ]
    if w["decided_by"]:
        decided = datetime.fromisoformat(w["decided_at"]).strftime("%d.%m %H:%M")
        lines.append(f"👮 {html.escape(clip(w['decided_by'], 64))}, {decided}")
    return "\n".join(lines)


def wd_kb(w):
    if w["status"] == "pending":
        return kb([[("✅ Одобрить", f"wd:ok:{w['id']}"), ("❌ Отклонить", f"wd:no:{w['id']}")]])
    if w["status"] == "approved":
        return kb([[("🎁 Выдано", f"wd:give:{w['id']}")],
                   [("❌ Отклонить и вернуть ВС", f"wd:no:{w['id']}")]])
    return None


async def withdraw_begin(message: Message, state: FSMContext):
    f = get_factory(message.from_user.id)
    await state.clear()
    if f["inv_bc"] < MIN_WITHDRAW:
        await message.answer(
            f"❌ В инвентаре недостаточно ВС для заявки (сейчас: {fmt_bc(f['inv_bc'])} ВС, "
            f"минимум: {MIN_WITHDRAW}).\nНакопить ВС можно на фабрике: /fab"
        )
        return
    await state.set_state(Withdraw.nick)
    await message.answer("💸 <b>Заявка на выдачу ВС</b>\n\nВаш Nickname в игре:", reply_markup=wd_cancel_kb())


@router.callback_query(F.data == "wd:cancel")
async def wd_cancel(call: CallbackQuery, state: FSMContext):
    await state.clear()
    try:
        await call.message.edit_text("✖️ Заявка отменена.")
    except Exception:
        pass
    await call.answer()


@router.message(Withdraw.nick, F.chat.type == "private")
async def wd_nick(message: Message, state: FSMContext):
    if is_command(message):
        raise SkipHandler
    text = (message.text or "").strip()
    if not text or len(text) > 32:
        await message.answer("❌ Напишите ник текстом (до 32 символов).", reply_markup=wd_cancel_kb())
        return
    await state.update_data(nick=text)
    await state.set_state(Withdraw.server)
    await message.answer("Ваш сервер:", reply_markup=wd_cancel_kb())


@router.message(Withdraw.server, F.chat.type == "private")
async def wd_server(message: Message, state: FSMContext):
    if is_command(message):
        raise SkipHandler
    text = (message.text or "").strip()
    if not text or len(text) > 64:
        await message.answer("❌ Напишите сервер текстом (до 64 символов).", reply_markup=wd_cancel_kb())
        return
    await state.update_data(server=text)
    await state.set_state(Withdraw.amount)
    f = get_factory(message.from_user.id)
    avail = math.floor(f["inv_bc"] * 100) / 100
    await message.answer(
        f"Сколько ВС из инвентаря хотите вывести?\n💼 Доступно: <b>{fmt_bc(avail)} ВС</b>",
        reply_markup=wd_cancel_kb(),
    )


@router.message(Withdraw.amount, F.chat.type == "private")
async def wd_amount(message: Message, state: FSMContext, bot: Bot):
    if is_command(message):
        raise SkipHandler
    raw = (message.text or "").strip().replace(",", ".")
    if not re.fullmatch(r"[0-9]{1,9}(\.[0-9]{1,2})?", raw):
        await message.answer("❌ Введите число, например: 50 или 12.5", reply_markup=wd_cancel_kb())
        return
    amount = round(float(raw), 2)
    u = message.from_user
    f = get_factory(u.id)
    avail = math.floor(f["inv_bc"] * 100) / 100
    if amount < MIN_WITHDRAW or amount > avail + 1e-9:
        await message.answer(
            f"❌ Сумма должна быть от {MIN_WITHDRAW} до {fmt_bc(avail)} ВС (доступно в инвентаре).",
            reply_markup=wd_cancel_kb(),
        )
        return
    data = await state.get_data()
    await state.clear()
    if "nick" not in data or "server" not in data:
        await message.answer("⚠️ Что-то пошло не так. Нажмите кнопку в /inv и начните заново.")
        return
    # резервируем ВС сразу, чтобы нельзя было подать две заявки на одни и те же монеты
    f["inv_bc"] = max(0.0, f["inv_bc"] - amount)
    save(f)
    cur = db.execute(
        "INSERT INTO withdrawals (user_id, username, full_name, nick, server, amount, created) "
        "VALUES (?,?,?,?,?,?,?)",
        (u.id, u.username, u.full_name, data["nick"], data["server"], amount,
         datetime.now(TZ).isoformat(timespec="seconds")),
    )
    db.commit()
    w = get_withdrawal(cur.lastrowid)
    if not await deliver_withdrawal(bot, w):
        f = get_factory(u.id)
        f["inv_bc"] += amount
        save(f)
        db.execute("DELETE FROM withdrawals WHERE id=?", (w["id"],))
        db.commit()
        await message.answer("⚠️ Не удалось передать заявку администрации. ВС остались в инвентаре, попробуйте позже.")
        return
    await message.answer(
        f"✅ <b>Заявка №{w['id']} отправлена администрации.</b>\n\n"
        f"💰 {fmt_bc(amount)} ВС зарезервированы под заявку. Ответ придёт сюда."
    )


async def deliver_withdrawal(bot: Bot, w) -> int:
    targets = all_admins()
    if APPLICATIONS_CHAT_ID and APPLICATIONS_CHAT_ID not in targets:
        targets.append(APPLICATIONS_CHAT_ID)
    card, markup = wd_card(w), wd_kb(w)
    delivered = 0
    for chat_id in targets:
        try:
            sent = await bot.send_message(chat_id, card, reply_markup=markup)
        except Exception:
            logging.exception("withdrawal %s: cannot send to %s", w["id"], chat_id)
            continue
        db.execute(
            "INSERT INTO wd_messages (wd_id, chat_id, message_id) VALUES (?,?,?)",
            (w["id"], chat_id, sent.message_id),
        )
        db.commit()
        delivered += 1
    return delivered


@router.callback_query(F.data.regexp(r"^wd:(ok|give|no):\d+$"))
async def wd_decision(call: CallbackQuery, bot: Bot):
    if not is_admin(call.from_user.id):
        await call.answer("Только для администрации.", show_alert=True)
        return
    _, action, raw_id = call.data.split(":")
    wd_id = int(raw_id)
    now = datetime.now(TZ).isoformat(timespec="seconds")
    by = call.from_user.full_name
    if action == "ok":
        cur = db.execute(
            "UPDATE withdrawals SET status='approved', decided_by=?, decided_at=? "
            "WHERE id=? AND status='pending'", (by, now, wd_id))
    elif action == "give":
        cur = db.execute(
            "UPDATE withdrawals SET status='given', decided_by=?, decided_at=? "
            "WHERE id=? AND status='approved'", (by, now, wd_id))
    else:
        cur = db.execute(
            "UPDATE withdrawals SET status='rejected', decided_by=?, decided_at=? "
            "WHERE id=? AND status IN ('pending','approved')", (by, now, wd_id))
    db.commit()
    w = get_withdrawal(wd_id)
    if w is None:
        await call.answer("Заявка не найдена.", show_alert=True)
        return

    if cur.rowcount != 1:
        await call.answer("Статус заявки уже изменён. Обновляю карточку.", show_alert=True)
    else:
        amount = fmt_bc(w["amount"])
        if action == "ok":
            text = (f"✅ <b>Заявка №{wd_id} одобрена.</b>\n\nСумма: {amount} ВС. "
                    "Администрация выдаст её, как только сможет, — придёт уведомление.")
        elif action == "give":
            text = (f"🎁 <b>Заявка №{wd_id} выполнена.</b>\n\nВам выдано: {amount} ВС\n"
                    f"Ник: {html.escape(w['nick'])}, сервер: {html.escape(w['server'])}")
        else:
            f = get_factory(w["user_id"])
            f["inv_bc"] += w["amount"]
            save(f)
            text = f"❌ <b>Заявка №{wd_id} отклонена.</b>\n\n{amount} ВС вернулись в ваш инвентарь (/inv)."
        try:
            await bot.send_message(w["user_id"], text)
            await call.answer("Готово, игрок уведомлён")
        except Exception:
            logging.exception("withdrawal %s: cannot notify user", wd_id)
            await call.answer("Решение сохранено, но написать игроку не удалось.", show_alert=True)

    card, markup = wd_card(w), wd_kb(w)
    for m in db.execute("SELECT * FROM wd_messages WHERE wd_id=?", (wd_id,)).fetchall():
        try:
            await bot.edit_message_text(card, chat_id=m["chat_id"], message_id=m["message_id"], reply_markup=markup)
        except Exception:
            logging.warning("withdrawal %s: cannot update card in %s", wd_id, m["chat_id"])


# ---------------- /fab и /inv ----------------
def fab_available(message: Message) -> bool:
    if message.chat.type == "private":
        return is_admin(message.from_user.id)  # админ может тестировать в личке
    return chat_allowed(message.chat.id)


@router.message(Command("fab"))
async def cmd_fab(message: Message):
    if not fab_available(message):
        return
    f = get_factory(message.from_user.id, message.chat.id)
    await message.answer(main_text(f), reply_markup=main_kb(f["user_id"]))


@router.message(Command("inv"))
async def cmd_inv(message: Message, bot: Bot):
    if not fab_available(message):
        return
    f = get_factory(message.from_user.id, message.chat.id)
    items = []
    if f["inv_bc"] > 0:
        items.append(f"• Блэк койны: {f['inv_bc']:.2f} ВС")
    if f["inv_iv"] > 0:
        items.append(f"• ИВ: {f['inv_iv']:,}".replace(",", "."))
    body = "\n".join(items) if items else "ℹ️ <i>Пока пусто</i>"
    markup = None
    if f["inv_bc"] >= MIN_WITHDRAW:
        me = await bot.me()
        markup = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(
            text="📤 Заявка на вывод ВС", url=f"https://t.me/{me.username}?start=withdraw")]])
    await message.answer(f"📁 <b>Ваш инвентарь:</b>\n\n{body}", reply_markup=markup)


# ---------------- Кнопки фабрики ----------------
@router.callback_query(F.data.startswith("fab:"))
async def fab_callbacks(call: CallbackQuery):
    _, action, owner = call.data.split(":")[:3]
    uid = int(owner)
    if call.from_user.id != uid:
        await call.answer("Это не ваша фабрика. Откройте свою: /fab", show_alert=True)
        return
    if call.message.chat.type != "private" and not chat_allowed(call.message.chat.id):
        await call.answer()
        return
    f = get_factory(uid, call.message.chat.id)

    async def show(text, markup):
        try:
            await call.message.edit_text(text, reply_markup=markup)
        except Exception:
            pass  # сообщение не изменилось

    if action == "main":
        await show(main_text(f), main_kb(uid))
        await call.answer()

    elif action == "collect":
        if f["stored"] < MIN_COLLECT:
            await call.answer(f"Минимальный сбор — {MIN_COLLECT} ВС (у вас {f['stored']:.2f} ВС)", show_alert=True)
            return
        got = f["stored"]
        f["inv_bc"] += got
        f["stored"] = 0
        save(f)
        await show(main_text(f), main_kb(uid))
        await call.answer(f"Собрано {got:.2f} ВС. Они в инвентаре (/inv)", show_alert=True)

    elif action == "upgrade":
        if f["level"] >= MAX_LEVEL:
            await call.answer("Максимальный уровень. Доступно возрождение.", show_alert=True)
            return
        if f["keys"] < UPGRADE_COST:
            await call.answer(f"Недостаточно ключей. Нужно {UPGRADE_COST}, у вас {f['keys']}.", show_alert=True)
            return
        f["keys"] -= UPGRADE_COST
        f["level"] += 1
        save(f)
        await show(main_text(f), main_kb(uid))
        await call.answer(f"Фабрика улучшена до {f['level']} уровня!")

    elif action == "rebirth":
        if f["level"] < MAX_LEVEL or f["rebirths"] >= MAX_REBIRTHS:
            await call.answer("Возрождение недоступно.", show_alert=True)
            return
        f["level"] = 1
        f["rebirths"] += 1
        save(f)
        await show(main_text(f), main_kb(uid))
        await call.answer("Возрождение! +25% к общему доходу.", show_alert=True)

    elif action == "title":
        nxt = f["title"] + 1
        rows = []
        if nxt < len(TITLES):
            rows.append([(f'⭐ Купить "{TITLES[nxt][0]}"', f"fab:buytitle:{uid}")])
        rows.append([("↩️ Назад", f"fab:main:{uid}")])
        await show(titles_text(f), kb(rows))
        await call.answer()

    elif action == "buytitle":
        nxt = f["title"] + 1
        if nxt >= len(TITLES):
            await call.answer("У вас максимальный титул.", show_alert=True)
            return
        cost = TITLES[nxt][2]
        if f["keys"] < cost:
            await call.answer(f"Недостаточно ключей. Нужно {cost}, у вас {f['keys']}.", show_alert=True)
            return
        f["keys"] -= cost
        f["title"] = nxt
        save(f)
        rows = []
        if nxt + 1 < len(TITLES):
            rows.append([(f'⭐ Купить "{TITLES[nxt + 1][0]}"', f"fab:buytitle:{uid}")])
        rows.append([("↩️ Назад", f"fab:main:{uid}")])
        await show(titles_text(f), kb(rows))
        await call.answer(f'Титул "{TITLES[nxt][0]}" куплен!', show_alert=True)

    elif action == "boost":
        await show(BOOST_TEXT, kb([[("🚀 Активировать x2", f"fab:boostbuy:{uid}")], [("↩️ Назад", f"fab:main:{uid}")]]))
        await call.answer()

    elif action == "boostbuy":
        if f["keys"] < BOOST_COST:
            await call.answer(f"Недостаточно ключей. Нужно {BOOST_COST} ключа для буста.", show_alert=True)
            return
        f["keys"] -= BOOST_COST
        f["boost_until"] = max(now_ts(), f["boost_until"]) + BOOST_SECONDS
        save(f)
        left = int((f["boost_until"] - now_ts()) // 60)
        await call.answer(f"Буст x2 активирован! Осталось {left} мин.", show_alert=True)

    elif action == "faq":
        await show(FAQ_TEXT, kb([[("↩️ Назад", f"fab:main:{uid}")]]))
        await call.answer()


# ---------------- Ежедневная лотерея (00:00 МСК) ----------------
async def run_lottery(bot: Bot):
    rows = db.execute("SELECT user_id, last_chat FROM factory").fetchall()
    for r in rows:
        f = get_factory(r["user_id"])
        if random.random() * 100 >= lottery_chance(f):
            continue
        prize = random.choice(PRIZES)
        if prize.startswith("bc"):
            amount = int(prize[2:])
            f["inv_bc"] += amount
            text = f"{amount} ВС (в инвентаре)"
        elif prize == "iv":
            f["inv_iv"] += 5_000_000
            text = "5.000.000 ИВ (в инвентаре)"
        else:
            f["level"] = min(MAX_LEVEL, f["level"] + 1)
            text = "+1 уровень фабрики"
        save(f)
        if f["last_chat"]:
            try:
                await bot.send_message(
                    f["last_chat"],
                    f'🎁 <a href="tg://user?id={f["user_id"]}">Игрок</a> выиграл в лотерею фабрики: <b>{text}</b>!',
                )
            except Exception:
                logging.exception("lottery notify failed")


async def lottery_loop(bot: Bot):
    while True:
        now = datetime.now(TZ)
        nxt = (now + timedelta(days=1)).replace(hour=0, minute=0, second=5, microsecond=0)
        await asyncio.sleep((nxt - now).total_seconds())
        try:
            await run_lottery(bot)
        except Exception:
            logging.exception("lottery failed")


# ---------------- Запуск ----------------
async def add_default_channel(bot: Bot) -> None:
    """Один раз добавляет REQUIRED_CHANNEL в обязательную подписку.
    Если потом убрать канал через /admins, он не вернётся."""
    if db.execute("SELECT 1 FROM settings WHERE key='default_channel'").fetchone():
        return
    try:
        chat = await bot.get_chat(REQUIRED_CHANNEL)
    except Exception:
        logging.exception("cannot add %s, will retry on next start", REQUIRED_CHANNEL)
        return
    db.execute(
        "INSERT OR REPLACE INTO channels (chat_id, title, url) VALUES (?,?,?)",
        (chat.id, chat.title or REQUIRED_CHANNEL, CHANNEL_URL),
    )
    db.execute("INSERT INTO settings (key) VALUES ('default_channel')")
    db.commit()
    try:
        is_bot_admin = (await bot.get_chat_member(chat.id, bot.id)).status == "administrator"
    except Exception:
        is_bot_admin = False
    if not is_bot_admin:
        logging.warning("Сделайте бота администратором %s, иначе подписка не проверяется", REQUIRED_CHANNEL)


async def main():
    logging.basicConfig(level=logging.INFO)
    bot = Bot(TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    dp = Dispatcher(storage=MemoryStorage())
    dp.message.outer_middleware(AccessMiddleware())
    dp.callback_query.outer_middleware(AccessMiddleware())
    dp.include_router(router)
    await add_default_channel(bot)
    asyncio.create_task(lottery_loop(bot))
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
