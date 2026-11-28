import asyncio
import logging
import os
import random
import re
import sys
import time

import aiosqlite
from aiohttp import web

from aiogram import Bot, Dispatcher, F
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.filters import (
    BaseFilter, Command, CommandStart, StateFilter,
)
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    CallbackQuery, ErrorEvent, InlineKeyboardButton,
    InlineKeyboardMarkup, Message,
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    handlers=[logging.StreamHandler(sys.stdout)],
    force=True,
)
logger = logging.getLogger("swat_bot")

# ===== ТОКЕН (замени после перевыпуска у @BotFather!) =====
BOT_TOKEN = "9192580396:AAE12hDlXcUTxxv0mveiy7kJ5Hp4MT8mbhA"

ADMIN_IDS = {43741365}

os.makedirs("data", exist_ok=True)
DB_PATH = os.environ.get("DB_PATH", "data/swat.db")

COOLDOWN = 5 * 60
DAILY_COOLDOWN = 24 * 3600
WEB_PORT = int(os.environ.get("PORT", 8080))

TRIGGER_WORDS = {"сват", "swat"}

bot = Bot(token=BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
dp = Dispatcher()


class AdminStates(StatesGroup):
    promo_code = State()
    promo_value = State()
    promo_limits = State()
    give_swat_target = State()
    give_swat_amount = State()
    give_item_target = State()
    preview_target = State()


class UserStates(StatesGroup):
    waiting_promo = State()


class IsAdmin(BaseFilter):
    async def __call__(self, event) -> bool:
        return bool(event.from_user and event.from_user.id in ADMIN_IDS)


@dp.error()
async def on_error(event: ErrorEvent):
    logger.exception(
        "Ошибка в update %s: %s",
        event.update.update_id if event.update else "?",
        event.exception,
        exc_info=event.exception,
    )


SHOP_ITEMS = {
    "boost_2x": {
        "name": "🚀 Множитель x2",
        "desc": "Удваивает награду за /claim на 30 минут",
        "price": 500, "duration": 1800, "effect": "multiplier", "value": 2,
    },
    "boost_3x": {
        "name": "🔥 Множитель x3",
        "desc": "Утраивает награду за /claim на 15 минут",
        "price": 1200, "duration": 900, "effect": "multiplier", "value": 3,
    },
    "cd_halve": {
        "name": "⏱ Ускоритель кулдауна",
        "desc": "Кулдаун /claim = 2.5 мин на 1 час",
        "price": 800, "duration": 3600, "effect": "cooldown", "value": COOLDOWN // 2,
    },
    "exp_boost": {
        "name": "⭐ EXP x2",
        "desc": "Удваивает получаемый EXP на 1 час",
        "price": 600, "duration": 3600, "effect": "exp_multiplier", "value": 2,
    },
}


def has_trigger(text: str) -> bool:
    if not text:
        return False
    return any(w in TRIGGER_WORDS for w in re.findall(r"\w+", text.lower()))


def is_group(msg_or_event) -> bool:
    chat = getattr(msg_or_event, "chat", None)
    if chat is None and hasattr(msg_or_event, "message") and msg_or_event.message:
        chat = msg_or_event.message.chat
    return bool(chat and chat.type in ("group", "supergroup"))


def extract_target_user(message: Message):
    if message.reply_to_message and message.reply_to_message.from_user:
        return message.reply_to_message.from_user.id
    try:
        return int((message.text or "").strip())
    except (ValueError, TypeError):
        return None


async def init_db():
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("""
            CREATE TABLE IF NOT EXISTS users (
                user_id      INTEGER PRIMARY KEY,
                username     TEXT,
                balance      INTEGER DEFAULT 0,
                level        INTEGER DEFAULT 1,
                exp          INTEGER DEFAULT 0,
                total_earned INTEGER DEFAULT 0,
                last_claim   INTEGER DEFAULT 0,
                last_daily   INTEGER DEFAULT 0,
                daily_streak INTEGER DEFAULT 0
            )
        """)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS boosts (
                user_id  INTEGER,
                effect   TEXT,
                value    INTEGER,
                expires  INTEGER,
                PRIMARY KEY (user_id, effect)
            )
        """)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS promocodes (
                code       TEXT PRIMARY KEY,
                kind       TEXT NOT NULL,
                value      TEXT NOT NULL,
                max_uses   INTEGER DEFAULT 0,
                uses       INTEGER DEFAULT 0,
                expires    INTEGER DEFAULT 0,
                created_by INTEGER,
                created_at INTEGER
            )
        """)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS promo_uses (
                code    TEXT,
                user_id INTEGER,
                used_at INTEGER,
                PRIMARY KEY (code, user_id)
            )
        """)
        await db.commit()


async def get_user(user_id, username=""):
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute("SELECT * FROM users WHERE user_id=?", (user_id,)) as cur:
            row = await cur.fetchone()
        if row is None:
            await db.execute(
                "INSERT INTO users (user_id, username) VALUES (?, ?)",
                (user_id, username or ""),
            )
            await db.commit()
            async with db.execute("SELECT * FROM users WHERE user_id=?", (user_id,)) as cur:
                row = await cur.fetchone()
        elif username and row[1] != username:
            await db.execute("UPDATE users SET username=? WHERE user_id=?", (username, user_id))
            await db.commit()
    return row


async def get_active_boost(user_id: int, effect: str):
    now = int(time.time())
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute(
            "SELECT value, expires FROM boosts WHERE user_id=? AND effect=?",
            (user_id, effect),
        ) as cur:
            row = await cur.fetchone()
    return row[0] if row and row[1] > now else 1


async def set_boost(user_id: int, effect: str, value: int, duration: int):
    now = int(time.time())
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute(
            "SELECT expires FROM boosts WHERE user_id=? AND effect=?",
            (user_id, effect),
        ) as cur:
            row = await cur.fetchone()
        base = max(now, row[0]) if row else now
        await db.execute("""
            INSERT INTO boosts (user_id, effect, value, expires)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(user_id, effect)
            DO UPDATE SET value=excluded.value, expires=excluded.expires
        """, (user_id, effect, value, base + duration))
        await db.commit()


def exp_needed(level: int) -> int:
    return 100 + (level - 1) * 50


def reward_range(level: int):
    return 1 + (level - 1) * 10, 1000 + (level - 1) * 100


async def add_exp_and_levelup(user_id: int, exp_gain: int):
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute("SELECT level, exp FROM users WHERE user_id=?", (user_id,)) as cur:
            level, exp = await cur.fetchone()
        exp += exp_gain
        leveled_up = False
        while exp >= exp_needed(level):
            exp -= exp_needed(level)
            level += 1
            leveled_up = True
        await db.execute("UPDATE users SET level=?, exp=? WHERE user_id=?", (level, exp, user_id))
        await db.commit()
    return level, leveled_up


def main_menu(user_id: int = None):
    rows = [
        [InlineKeyboardButton(text="🎁 Получить SWAT", callback_data="claim")],
        [InlineKeyboardButton(text="🎁 Ежедневный бонус", callback_data="daily")],
        [
            InlineKeyboardButton(text="🎟 Промокод", callback_data="promo"),
            InlineKeyboardButton(text="🛒 Магазин", callback_data="shop"),
        ],
        [
            InlineKeyboardButton(text="👤 Профиль", callback_data="profile"),
            InlineKeyboardButton(text="🏆 Топ-10", callback_data="top"),
        ],
    ]
    if user_id is not None and user_id in ADMIN_IDS:
        rows.append([InlineKeyboardButton(text="⚙️ Админ-панель", callback_data="admin")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def admin_menu():
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🎟 Создать промокод", callback_data="admin:create_promo")],
        [InlineKeyboardButton(text="📋 Список промокодов", callback_data="admin:list_promos")],
        [InlineKeyboardButton(text="💰 Выдать SWAT", callback_data="admin:give_swat")],
        [InlineKeyboardButton(text="🎁 Выдать буст", callback_data="admin:give_item")],
        [InlineKeyboardButton(text="👤 Превью профиля", callback_data="admin:preview")],
        [InlineKeyboardButton(text="📊 Статистика", callback_data="admin:stats")],
        [InlineKeyboardButton(text="⬅️ Назад", callback_data="back")],
    ])


def shop_menu():
    buttons = [
        [InlineKeyboardButton(
            text=f"{it['name']} — {it['price']} SWAT",
            callback_data=f"buy:{k}",
        )]
        for k, it in SHOP_ITEMS.items()
    ]
    buttons.append([InlineKeyboardButton(text="⬅️ Назад", callback_data="back")])
    return InlineKeyboardMarkup(inline_keyboard=buttons)


def cancel_kb():
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="❌ Отмена", callback_data="admin:cancel")],
    ])


def shop_text() -> str:
    text = "🛒 <b>Магазин SWAT</b>\n\n"
    for it in SHOP_ITEMS.values():
        text += f"{it['name']}\n{it['desc']}\n💰 Цена: <b>{it['price']}</b>\n\n"
    return text + "Выбери товар для покупки:"


@dp.message(CommandStart())
async def cmd_start(message: Message):
    logger.info("/start от %s (@%s) в %s",
                message.from_user.id, message.from_user.username, message.chat.type)
    await get_user(message.from_user.id, message.from_user.username or "")

    if message.chat.type == "private":
        await message.answer(
            "👋 Добро пожаловать в <b>SWAT Farm</b>!\n\n"
            "💰 Фарми SWAT каждые 5 минут.\n"
            "📈 Прокачивайся — награда растёт.\n"
            "🎁 Не забывай про ежедневный бонус!\n"
            "🎟 Активируй промокоды для бонусов!\n\n"
            "💡 <b>В любом чате напиши «сват»</b> — получишь награду!\n\n"
            "Команды:\n"
            "/claim · /daily · /shop · /profile · /top · /promo КОД",
            reply_markup=main_menu(message.from_user.id),
        )
    else:
        await message.answer(
            f"👋 Привет, <b>{message.from_user.first_name}</b>!\n\n"
            f"🎁 Напиши слово <b>сват</b> (или <b>swat</b>) — получишь SWAT.\n"
            f"⏱ Кулдаун: 5 минут.\n\n"
            f"Команды: /claim, /daily, /shop, /profile, /top, /promo КОД",
            reply_to_message_id=message.message_id,
        )


@dp.message(Command("help"))
async def cmd_help(message: Message):
    await message.answer(
        "📖 <b>Как играть</b>\n\n"
        "🎁 Напиши слово <b>сват</b> или <b>swat</b> — получишь награду.\n\n"
        "<b>Команды:</b>\n"
        "/claim — забрать SWAT\n"
        "/daily — ежедневный бонус\n"
        "/shop — магазин\n"
        "/profile — профиль\n"
        "/top — топ игроков\n"
        "/promo КОД — активировать промокод\n\n"
        "⏱ Кулдаун: 5 минут",
        reply_to_message_id=message.message_id if is_group(message) else None,
    )


@dp.message(Command("cancel"))
async def cmd_cancel(message: Message, state: FSMContext):
    await state.clear()
    await message.answer("❌ Отменено.", reply_markup=main_menu(message.from_user.id))


@dp.message(StateFilter(None), F.text.func(has_trigger))
async def on_trigger_word(message: Message):
    if message.from_user is None or message.from_user.is_bot:
        return
    if message.text.startswith("/"):
        return
    logger.info("Триггер 'сват' от %s в %s", message.from_user.id, message.chat.type)
    await _do_claim(message, silent_on_cooldown=is_group(message))


async def _build_profile_text(user_id: int, username: str) -> str:
    row = await get_user(user_id, username)
    _, _, balance, level, exp, total, _, _, streak = row
    need = exp_needed(level)
    min_r, max_r = reward_range(level)
    mult = await get_active_boost(user_id, "multiplier")
    exp_mult = await get_active_boost(user_id, "exp_multiplier")
    cd = await get_active_boost(user_id, "cooldown")

    return (
        f"👤 <b>Профиль</b>\n\n"
        f"🆔 ID: <code>{user_id}</code>\n"
        f"🏆 Уровень: <b>{level}</b> ({exp}/{need} EXP)\n"
        f"💰 Баланс: <b>{balance} SWAT</b>\n"
        f"📊 Всего заработано: <b>{total} SWAT</b>\n"
        f"🔥 Стрик: <b>{streak}</b> дней\n"
        f"🎁 Базовая награда: <b>{min_r}–{max_r}</b>\n\n"
        f"<b>Активные бусты:</b>\n"
        f"🚀 Множитель: x{mult}\n"
        f"⭐ EXP-множитель: x{exp_mult}\n"
        f"⏱ Кулдаун: {cd} сек"
    )


async def _show_profile(event):
    user_id = event.from_user.id
    text = await _build_profile_text(user_id, event.from_user.username or "")
    if isinstance(event, CallbackQuery):
        await event.message.edit_text(text, reply_markup=main_menu(user_id))
        await event.answer()
    else:
        await event.answer(text, reply_markup=main_menu(user_id) if event.chat.type == "private" else None)


@dp.message(Command("profile"))
async def cmd_profile_msg(message: Message):
    await _show_profile(message)


@dp.callback_query(F.data == "profile")
async def cmd_profile_cb(call: CallbackQuery):
    await _show_profile(call)


async def _do_claim(event, silent_on_cooldown: bool = False):
    user_id = event.from_user.id
    is_cb = isinstance(event, CallbackQuery)
    row = await get_user(user_id, event.from_user.username or "")
    _, _, balance, level, exp, total, last_claim, _, _ = row
    cd = await get_active_boost(user_id, "cooldown")
    cooldown = COOLDOWN if cd == 1 else cd
    now = int(time.time())
    elapsed = now - last_claim

    if elapsed < cooldown:
        if silent_on_cooldown:
            return
        left = cooldown - elapsed
        m, s = divmod(left, 60)
        msg = f"⏳ Рано! Через <b>{m}м {s}с</b>."
        if is_cb:
            await event.answer(msg, show_alert=True)
        else:
            await event.answer(msg)
        return

    min_r, max_r = reward_range(level)
    reward = random.randint(min_r, max_r) * await get_active_boost(user_id, "multiplier")
    exp_gain = (random.randint(5, 20) + level * 2) * await get_active_boost(user_id, "exp_multiplier")

    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "UPDATE users SET balance=balance+?, total_earned=total_earned+?, last_claim=? WHERE user_id=?",
            (reward, reward, now, user_id),
        )
        await db.commit()

    new_level, leveled_up = await add_exp_and_levelup(user_id, exp_gain)

    if is_cb:
        text = (
            f"🎁 Ты получил <b>{reward} SWAT</b>!\n"
            f"⭐ +{exp_gain} EXP\n"
            f"🏆 Уровень: <b>{new_level}</b>"
        )
        if leveled_up:
            text += f"\n\n🎉 <b>Новый уровень {new_level}!</b>"
        await event.message.edit_text(text, reply_markup=main_menu(user_id))
        await event.answer()
        return

    if event.chat.type == "private":
        text = (
            f"🎁 Ты получил <b>{reward} SWAT</b>!\n"
            f"⭐ +{exp_gain} EXP\n"
            f"🏆 Уровень: <b>{new_level}</b>"
        )
        if leveled_up:
            text += f"\n\n🎉 <b>Новый уровень {new_level}!</b> Награда увеличена!"
        await event.answer(text, reply_markup=main_menu(user_id))
    else:
        name = event.from_user.first_name or "Игрок"
        text = f"🎁 <b>{name}</b> получил <b>{reward} SWAT</b>!\n⭐ +{exp_gain} EXP"
        if leveled_up:
            text += f"\n🎉 Уровень <b>{new_level}</b>!"
        await event.answer(text, reply_to_message_id=event.message_id, disable_notification=True)


@dp.message(Command("claim"))
async def cmd_claim_msg(message: Message):
    await _do_claim(message)


@dp.callback_query(F.data == "claim")
async def cmd_claim_cb(call: CallbackQuery):
    await _do_claim(call)


async def _do_daily(event):
    user_id = event.from_user.id
    is_cb = isinstance(event, CallbackQuery)
    row = await get_user(user_id, event.from_user.username or "")
    _, _, balance, level, exp, total, _, last_daily, streak = row
    now = int(time.time())
    elapsed = now - last_daily

    if elapsed < DAILY_COOLDOWN:
        left = DAILY_COOLDOWN - elapsed
        h, m = left // 3600, (left % 3600) // 60
        msg = f"⏳ Ежедневный бонус через <b>{h}ч {m}м</b>."
        if is_cb:
            await event.answer(msg, show_alert=True)
        else:
            await event.answer(msg)
        return

    if elapsed > 48 * 3600:
        streak = 0
    streak += 1
    reward = 500 + min(streak - 1, 4) * 200 + level * 50

    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "UPDATE users SET balance=balance+?, total_earned=total_earned+?, "
            "last_daily=?, daily_streak=? WHERE user_id=?",
            (reward, reward, now, streak, user_id),
        )
        await db.commit()

    text = (
        f"🎁 <b>Ежедневный бонус!</b>\n\n"
        f"💰 +<b>{reward} SWAT</b>\n"
        f"🔥 Стрик: <b>{streak}</b>\n"
        f"📅 Следующий через 24 часа."
    )
    if streak == 5:
        text += "\n\n🏆 <b>Максимальный стрик!</b>"
    elif streak < 5:
        text += "\n💡 Завтра получишь +200 SWAT к бонусу."

    if is_cb:
        await event.message.edit_text(text, reply_markup=main_menu(user_id))
        await event.answer()
    else:
        await event.answer(
            text,
            reply_markup=main_menu(user_id) if event.chat.type == "private" else None,
            reply_to_message_id=event.message_id if is_group(event) else None,
        )


@dp.message(Command("daily"))
async def cmd_daily_msg(message: Message):
    await _do_daily(message)


@dp.callback_query(F.data == "daily")
async def cmd_daily_cb(call: CallbackQuery):
    await _do_daily(call)


async def _show_shop(event):
    if isinstance(event, CallbackQuery):
        await event.message.edit_text(shop_text(), reply_markup=shop_menu())
        await event.answer()
    else:
        await event.answer(shop_text(), reply_markup=shop_menu())


@dp.message(Command("shop"))
async def cmd_shop_msg(message: Message):
    await _show_shop(message)


@dp.callback_query(F.data == "shop")
async def cmd_shop_cb(call: CallbackQuery):
    await _show_shop(call)


@dp.callback_query(F.data.startswith("buy:"))
async def cb_buy(call: CallbackQuery):
    user_id = call.from_user.id
    key = call.data.split(":", 1)[1]
    item = SHOP_ITEMS.get(key)
    if not item:
        await call.answer("Товар не найден.", show_alert=True)
        return

    row = await get_user(user_id, call.from_user.username or "")
    balance = row[2]
    if balance < item["price"]:
        await call.answer(
            f"❌ Недостаточно SWAT!\nНужно: {item['price']}, у тебя: {balance}",
            show_alert=True,
        )
        return

    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "UPDATE users SET balance=balance-? WHERE user_id=?",
            (item["price"], user_id),
        )
        await db.commit()

    await set_boost(user_id, item["effect"], item["value"], item["duration"])
    await call.answer(f"✅ Куплено: {item['name']}\n{item['desc']}", show_alert=True)
    await call.message.edit_text(shop_text(), reply_markup=shop_menu())


async def _show_top(event):
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute(
            "SELECT username, balance, level, total_earned FROM users ORDER BY balance DESC LIMIT 10"
        ) as cur:
            rows = await cur.fetchall()

    if not rows:
        text = "🏆 <b>Топ-10</b>\n\nПока нет игроков."
    else:
        medals = ["🥇", "🥈", "🥉"] + ["▫️"] * 7
        text = "🏆 <b>Топ-10 игроков</b>\n\n"
        for i, (uname, bal, lvl, total) in enumerate(rows):
            name = f"@{uname}" if uname else "игрок"
            text += f"{medals[i]} {name} — <b>{bal}</b> SWAT · ур. {lvl}\n"

    uid = event.from_user.id
    if isinstance(event, CallbackQuery):
        await event.message.edit_text(text, reply_markup=main_menu(uid))
        await event.answer()
    else:
        await event.answer(
            text,
            reply_markup=main_menu(uid) if event.chat.type == "private" else None,
            reply_to_message_id=event.message_id if is_group(event) else None,
        )


@dp.message(Command("top"))
async def cmd_top(message: Message):
    await _show_top(message)


@dp.callback_query(F.data == "top")
async def cb_top(call: CallbackQuery):
    await _show_top(call)


@dp.callback_query(F.data == "back")
async def cb_back(call: CallbackQuery):
    await call.message.edit_text(
        "🏠 Главное меню",
        reply_markup=main_menu(call.from_user.id),
    )
    await call.answer()


async def _redeem_promo(message: Message, code: str):
    user_id = message.from_user.id
    code = (code or "").strip().upper()
    if not code:
        await message.answer("❌ Пустой код.")
        return

    await get_user(user_id, message.from_user.username or "")
    now = int(time.time())

    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute(
            "SELECT kind, value, max_uses, uses, expires FROM promocodes WHERE code=?",
            (code,),
        ) as cur:
            promo = await cur.fetchone()

        if not promo:
            await message.answer("❌ Промокод не найден.")
            return

        kind, value, max_uses, uses, expires = promo

        if expires and expires < now:
            await message.answer("❌ Промокод истёк.")
            return
        if max_uses and uses >= max_uses:
            await message.answer("❌ Лимит использований исчерпан.")
            return

        async with db.execute(
            "SELECT 1 FROM promo_uses WHERE code=? AND user_id=?", (code, user_id)
        ) as cur:
            if await cur.fetchone():
                await message.answer("❌ Ты уже использовал этот промокод.")
                return

        if kind == "swat":
            amount = int(value)
            await db.execute(
                "UPDATE users SET balance=balance+?, total_earned=total_earned+? WHERE user_id=?",
                (amount, amount, user_id),
            )

        await db.execute(
            "INSERT INTO promo_uses (code, user_id, used_at) VALUES (?, ?, ?)",
            (code, user_id, now),
        )
        await db.execute("UPDATE promocodes SET uses = uses + 1 WHERE code=?", (code,))
        await db.commit()

    if kind == "exp":
        amount = int(value)
        new_level, lvup = await add_exp_and_levelup(user_id, amount)
        reward_text = f"⭐ +<b>{amount} EXP</b>"
        if lvup:
            reward_text += f"\n🎉 Новый уровень: <b>{new_level}</b>"
    elif kind == "boost":
        item = SHOP_ITEMS.get(value)
        if item:
            await set_boost(user_id, item["effect"], item["value"], item["duration"])
            reward_text = f"🎁 {item['name']}\n<i>{item['desc']}</i>"
        else:
            reward_text = f"🎁 {value}"
    else:
        reward_text = f"💰 +<b>{value} SWAT</b>"

    await message.answer(
        f"✅ <b>Промокод активирован!</b>\n\n{reward_text}",
        reply_to_message_id=message.message_id if is_group(message) else None,
    )


@dp.message(Command("promo"))
async def cmd_promo(message: Message):
    args = (message.text or "").split(maxsplit=1)
    if len(args) < 2:
        await message.answer("Использование: <code>/promo КОД</code>")
        return
    await _redeem_promo(message, args[1])


@dp.callback_query(F.data == "promo")
async def cb_promo(call: CallbackQuery, state: FSMContext):
    if is_group(call.message):
        await call.answer("Используй /promo КОД прямо в чате", show_alert=True)
        return
    await state.set_state(UserStates.waiting_promo)
    await call.message.edit_text(
        "🎟 <b>Активация промокода</b>\n\n"
        "Отправь код сообщением.\n\n"
        "<i>Отмена: /cancel</i>",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="❌ Отмена", callback_data="back")],
        ]),
    )
    await call.answer()


@dp.message(UserStates.waiting_promo)
async def promo_entered(message: Message, state: FSMContext):
    await state.clear()
    await _redeem_promo(message, message.text or "")


@dp.message(Command("admin"), IsAdmin())
async def cmd_admin(message: Message):
    if message.chat.type != "private":
        return
    await message.answer("⚙️ <b>Админ-панель</b>\n\nВыбери действие:", reply_markup=admin_menu())


@dp.callback_query(F.data == "admin", IsAdmin())
async def cb_admin(call: CallbackQuery, state: FSMContext):
    await state.clear()
    await call.message.edit_text("⚙️ <b>Админ-панель</b>\n\nВыбери действие:", reply_markup=admin_menu())
    await call.answer()


@dp.callback_query(F.data == "admin:cancel", IsAdmin())
async def cb_admin_cancel(call: CallbackQuery, state: FSMContext):
    await state.clear()
    await call.message.edit_text("⚙️ <b>Админ-панель</b>", reply_markup=admin_menu())
    await call.answer()


@dp.callback_query(F.data == "admin:create_promo", IsAdmin())
async def cb_create_promo(call: CallbackQuery, state: FSMContext):
    await state.set_state(AdminStates.promo_code)
    await call.message.edit_text(
        "🎟 <b>Создание промокода</b>\n\n"
        "Шаг 1/3. Отправь код (латиница/цифры, до 32 символов):",
        reply_markup=cancel_kb(),
    )
    await call.answer()


@dp.message(AdminStates.promo_code, IsAdmin())
async def promo_code_input(message: Message, state: FSMContext):
    code = (message.text or "").strip().upper()
    if not re.fullmatch(r"[A-Z0-9_]{2,32}", code):
        await message.answer("❌ Код: только A-Z, 0-9 и _, длина 2–32.")
        return
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute("SELECT 1 FROM promocodes WHERE code=?", (code,)) as cur:
            if await cur.fetchone():
                await message.answer("❌ Такой код уже существует. Отправь другой.")
                return
    await state.update_data(code=code)
    await message.answer(
        f"Код: <code>{code}</code>\n\n"
        f"Шаг 2/3. Выбери <b>тип награды</b>:",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [
                InlineKeyboardButton(text="💰 SWAT", callback_data="pkind:swat"),
                InlineKeyboardButton(text="⭐ EXP", callback_data="pkind:exp"),
            ],
            [InlineKeyboardButton(text="🎁 Буст", callback_data="pkind:boost")],
            [InlineKeyboardButton(text="❌ Отмена", callback_data="admin:cancel")],
        ]),
    )


@dp.callback_query(F.data.startswith("pkind:"), IsAdmin())
async def promo_kind_select(call: CallbackQuery, state: FSMContext):
    kind = call.data.split(":", 1)[1]
    await state.update_data(kind=kind)
    if kind == "boost":
        buttons = [
            [InlineKeyboardButton(text=it["name"], callback_data=f"pboost:{k}")]
            for k, it in SHOP_ITEMS.items()
        ]
        buttons.append([InlineKeyboardButton(text="❌ Отмена", callback_data="admin:cancel")])
        await call.message.edit_text(
            "Шаг 2/3. Выбери буст:",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons),
        )
    else:
        await state.set_state(AdminStates.promo_value)
        label = "SWAT" if kind == "swat" else "EXP"
        await call.message.edit_text(
            f"Шаг 2/3. Введи количество <b>{label}</b> (положительное число):",
            reply_markup=cancel_kb(),
        )
    await call.answer()


@dp.callback_query(F.data.startswith("pboost:"), IsAdmin())
async def promo_boost_select(call: CallbackQuery, state: FSMContext):
    key = call.data.split(":", 1)[1]
    if key not in SHOP_ITEMS:
        await call.answer("Неизвестный буст", show_alert=True)
        return
    await state.update_data(value=key)
    await state.set_state(AdminStates.promo_limits)
    await call.message.edit_text(
        "Шаг 3/3. Отправь лимиты в формате:\n"
        "<code>МАКС_ИСПОЛЬЗОВАНИЙ ЧАСОВ_ДО_ИСТЕЧЕНИЯ</code>\n\n"
        "Примеры:\n"
        "• <code>10 24</code> — 10 активаций, живёт 24 часа\n"
        "• <code>0 0</code> — без лимита и без срока\n"
        "• <code>100 0</code> — 100 активаций, бессрочно",
        reply_markup=cancel_kb(),
    )
    await call.answer()


@dp.message(AdminStates.promo_value, IsAdmin())
async def promo_value_input(message: Message, state: FSMContext):
    try:
        val = int((message.text or "").strip())
        if val <= 0:
            raise ValueError
    except ValueError:
        await message.answer("❌ Введи целое положительное число.")
        return
    await state.update_data(value=str(val))
    await state.set_state(AdminStates.promo_limits)
    await message.answer(
        "Шаг 3/3. Отправь лимиты:\n"
        "<code>МАКС_ИСПОЛЬЗОВАНИЙ ЧАСОВ_ДО_ИСТЕЧЕНИЯ</code>\n\n"
        "Например: <code>10 24</code> или <code>0 0</code>",
        reply_markup=cancel_kb(),
    )


@dp.message(AdminStates.promo_limits, IsAdmin())
async def promo_limits_input(message: Message, state: FSMContext):
    parts = (message.text or "").strip().split()
    if len(parts) != 2:
        await message.answer("❌ Нужно два числа через пробел.")
        return
    try:
        max_uses, hours = int(parts[0]), int(parts[1])
        if max_uses < 0 or hours < 0:
            raise ValueError
    except ValueError:
        await message.answer("❌ Оба числа ≥ 0.")
        return

    data = await state.get_data()
    code = data["code"]
    kind = data["kind"]
    value = data["value"]
    now = int(time.time())
    expires = now + hours * 3600 if hours > 0 else 0

    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "INSERT INTO promocodes (code, kind, value, max_uses, uses, expires, created_by, created_at) "
            "VALUES (?, ?, ?, ?, 0, ?, ?, ?)",
            (code, kind, value, max_uses, expires, message.from_user.id, now),
        )
        await db.commit()

    if kind == "boost":
        reward_desc = f"🎁 {SHOP_ITEMS[value]['name']}"
    elif kind == "swat":
        reward_desc = f"💰 {value} SWAT"
    else:
        reward_desc = f"⭐ {value} EXP"

    await state.clear()
    await message.answer(
        f"✅ <b>Промокод создан!</b>\n\n"
        f"Код: <code>{code}</code>\n"
        f"Награда: {reward_desc}\n"
        f"Лимит: {max_uses or '∞'} активаций\n"
        f"Срок: {'через ' + str(hours) + 'ч' if hours else 'бессрочно'}",
        reply_markup=admin_menu(),
    )


@dp.callback_query(F.data == "admin:list_promos", IsAdmin())
async def cb_list_promos(call: CallbackQuery):
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute(
            "SELECT code, kind, value, max_uses, uses, expires FROM promocodes ORDER BY created_at DESC LIMIT 25"
        ) as cur:
            rows = await cur.fetchall()

    if not rows:
        text = "📋 <b>Промокоды</b>\n\nПока нет созданных промокодов."
    else:
        text = "📋 <b>Промокоды</b> (последние 25)\n\n"
        now = int(time.time())
        for code, kind, value, max_uses, uses, expires in rows:
            if kind == "boost":
                label = SHOP_ITEMS.get(value, {}).get("name", value)
            elif kind == "swat":
                label = f"{value} SWAT"
            else:
                label = f"{value} EXP"
            status = ""
            if expires and expires < now:
                status = " ❌"
            elif max_uses and uses >= max_uses:
                status = " 🔒"
            text += f"<code>{code}</code> — {label} ({uses}/{max_uses or '∞'}){status}\n"
        text += "\nУдалить: <code>/delpromo КОД</code>"

    await call.message.edit_text(text, reply_markup=admin_menu())
    await call.answer()


@dp.message(Command("delpromo"), IsAdmin())
async def cmd_delpromo(message: Message):
    args = (message.text or "").split(maxsplit=1)
    if len(args) < 2:
        await message.answer("Использование: <code>/delpromo КОД</code>")
        return
    code = args[1].strip().upper()
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("DELETE FROM promocodes WHERE code=?", (code,))
        await db.execute("DELETE FROM promo_uses WHERE code=?", (code,))
        await db.commit()
    await message.answer(f"✅ Промокод <code>{code}</code> удалён.", reply_markup=admin_menu())


@dp.callback_query(F.data == "admin:give_swat", IsAdmin())
async def cb_give_swat(call: CallbackQuery, state: FSMContext):
    await state.set_state(AdminStates.give_swat_target)
    await call.message.edit_text(
        "💰 <b>Выдача SWAT</b>\n\n"
        "Отправь <b>ID пользователя</b> или <b>реплай</b> на его сообщение:",
        reply_markup=cancel_kb(),
    )
    await call.answer()


@dp.message(AdminStates.give_swat_target, IsAdmin())
async def give_swat_target(message: Message, state: FSMContext):
    target = extract_target_user(message)
    if not target:
        await message.answer("❌ Не удалось определить ID. Отправь число.")
        return
    await state.update_data(target=target)
    await state.set_state(AdminStates.give_swat_amount)
    await message.answer(
        f"Пользователь: <code>{target}</code>\n\nСколько SWAT выдать?",
        reply_markup=cancel_kb(),
    )


@dp.message(AdminStates.give_swat_amount, IsAdmin())
async def give_swat_amount(message: Message, state: FSMContext):
    try:
        amount = int((message.text or "").strip())
        if amount <= 0:
            raise ValueError
    except ValueError:
        await message.answer("❌ Введи целое положительное число.")
        return
    data = await state.get_data()
    target = data["target"]
    await get_user(target, "")
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "UPDATE users SET balance=balance+?, total_earned=total_earned+? WHERE user_id=?",
            (amount, amount, target),
        )
        await db.commit()
    await state.clear()
    await message.answer(
        f"✅ Выдано <b>{amount} SWAT</b> пользователю <code>{target}</code>",
        reply_markup=admin_menu(),
    )


@dp.callback_query(F.data == "admin:give_item", IsAdmin())
async def cb_give_item(call: CallbackQuery, state: FSMContext):
    await state.set_state(AdminStates.give_item_target)
    await call.message.edit_text(
        "🎁 <b>Выдача буста</b>\n\n"
        "Отправь <b>ID пользователя</b> или <b>реплай</b>:",
        reply_markup=cancel_kb(),
    )
    await call.answer()


@dp.message(AdminStates.give_item_target, IsAdmin())
async def give_item_target(message: Message, state: FSMContext):
    target = extract_target_user(message)
    if not target:
        await message.answer("❌ Не удалось определить ID.")
        return
    await state.update_data(target=target)
    buttons = [
        [InlineKeyboardButton(
            text=f"{it['name']} — {it['desc']}",
            callback_data=f"admin:give:{k}",
        )]
        for k, it in SHOP_ITEMS.items()
    ]
    buttons.append([InlineKeyboardButton(text="❌ Отмена", callback_data="admin:cancel")])
    await message.answer(
        f"Пользователь: <code>{target}</code>\n\nВыбери буст:",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons),
    )


@dp.callback_query(F.data.startswith("admin:give:"), IsAdmin())
async def admin_give_item(call: CallbackQuery, state: FSMContext):
    key = call.data.split(":", 2)[2]
    data = await state.get_data()
    target = data.get("target")
    if not target:
        await call.answer("Ошибка: цель не указана", show_alert=True)
        return
    item = SHOP_ITEMS.get(key)
    if not item:
        await call.answer("Буст не найден", show_alert=True)
        return
    await get_user(target, "")
    await set_boost(target, item["effect"], item["value"], item["duration"])
    await state.clear()
    await call.message.edit_text(
        f"✅ Пользователю <code>{target}</code> выдан {item['name']}",
        reply_markup=admin_menu(),
    )
    await call.answer("Выдано")


@dp.callback_query(F.data == "admin:preview", IsAdmin())
async def cb_preview(call: CallbackQuery, state: FSMContext):
    await state.set_state(AdminStates.preview_target)
    await call.message.edit_text(
        "👤 <b>Превью профиля</b>\n\n"
        "Отправь <b>ID</b> или <b>реплай</b>:",
        reply_markup=cancel_kb(),
    )
    await call.answer()


@dp.message(AdminStates.preview_target, IsAdmin())
async def preview_target(message: Message, state: FSMContext):
    target = extract_target_user(message)
    if not target:
        await message.answer("❌ Не удалось определить ID.")
        return
    await state.clear()
    text = await _build_profile_text(target, "")
    text = "🔍 <b>Админ-превью</b>\n\n" + text
    await message.answer(text, reply_markup=admin_menu())


@dp.callback_query(F.data == "admin:stats", IsAdmin())
async def cb_stats(call: CallbackQuery):
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute("SELECT COUNT(*), COALESCE(SUM(balance),0), COALESCE(SUM(total_earned),0) FROM users") as cur:
            total_users, total_balance, total_earned = await cur.fetchone()
        async with db.execute("SELECT COUNT(*) FROM promocodes") as cur:
            total_codes = (await cur.fetchone())[0]
        async with db.execute("SELECT COUNT(*) FROM promo_uses") as cur:
            total_uses = (await cur.fetchone())[0]
        now = int(time.time())
        async with db.execute(
            "SELECT COUNT(*) FROM promocodes WHERE (expires=0 OR expires>?) AND (max_uses=0 OR uses<max_uses)",
            (now,),
        ) as cur:
            active_codes = (await cur.fetchone())[0]

    await call.message.edit_text(
        f"📊 <b>Статистика</b>\n\n"
        f"👥 Пользователей: <b>{total_users}</b>\n"
        f"💰 SWAT в обороте: <b>{total_balance}</b>\n"
        f"📈 Всего заработано: <b>{total_earned}</b>\n\n"
        f"🎟 Промокодов создано: <b>{total_codes}</b>\n"
        f"✅ Активных: <b>{active_codes}</b>\n"
        f"🎯 Всего активаций: <b>{total_uses}</b>",
        reply_markup=admin_menu(),
    )
    await call.answer()


async def start_health_server():
    async def health(_request):
        return web.json_response({"status": "ok", "time": int(time.time())})

    app = web.Application()
    app.router.add_get("/", health)
    app.router.add_get("/health", health)

    runner = web.AppRunner(app)
    await runner.setup()
    try:
        site = web.TCPSite(runner, "0.0.0.0", WEB_PORT)
        await site.start()
        logger.info("🌐 Health-сервер: http://127.0.0.1:%s/health", WEB_PORT)
        return runner
    except OSError as e:
        logger.warning("⚠️ Health-сервер не запустился на :%s (%s)", WEB_PORT, e)
        await runner.cleanup()
        return None


@dp.startup()
async def on_startup():
    logger.info("✅ Dispatcher готов, админы: %s", ADMIN_IDS or "нет")


@dp.shutdown()
async def on_shutdown():
    logger.info("🛑 Dispatcher останавливается")


async def main():
    logger.info("Запуск бота (aiogram %s)...", __import__("aiogram").__version__)
    if not ADMIN_IDS:
        logger.warning("⚠️ ADMIN_IDS пуст — админ-панель недоступна!")

    try:
        me = await bot.get_me()
        logger.info("✅ Telegram OK: @%s (id=%s)", me.username, me.id)
    except Exception as e:
        logger.error("❌ Не удалось авторизоваться: %s", e)
        raise

    await init_db()
    logger.info("✅ БД готова: %s", DB_PATH)

    try:
        await bot.delete_webhook(drop_pending_updates=True)
        logger.info("✅ Webhook удалён")
    except Exception as e:
        logger.warning("⚠️ delete_webhook: %s", e)

    runner = await start_health_server()

    logger.info("🚀 Начинаю polling...")
    try:
        await dp.start_polling(bot, allowed_updates=dp.resolve_used_update_types())
    finally:
        logger.info("🛑 Останавливаюсь...")
        if runner is not None:
            await runner.cleanup()
        await bot.session.close()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except (KeyboardInterrupt, SystemExit):
        logger.info("Бот остановлен по сигналу.")
    except Exception:
        logger.exception("💥 Критическая ошибка при запуске")
