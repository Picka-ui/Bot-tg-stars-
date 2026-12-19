"""Kot Free Stars: бот заданий со звёздами (MGram + DarkBoost)."""
import asyncio, contextlib, csv, hashlib, hmac, io, json, logging, os, random, re, sqlite3, string, time
from urllib.parse import quote

from aiohttp import ClientSession, ClientTimeout, web
from aiogram import BaseMiddleware, Bot, Dispatcher, F
from aiogram.exceptions import (TelegramAPIError, TelegramBadRequest, TelegramForbiddenError,
                                TelegramRetryAfter)
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.types import (BufferedInputFile, CallbackQuery, ChatMemberUpdated, InlineKeyboardButton as Btn,
                           InlineKeyboardMarkup as Kb, KeyboardButton, LabeledPrice, Message,
                           PreCheckoutQuery, ReplyKeyboardMarkup)

# ======================= НАСТРОЙКИ =======================
TOKEN = os.environ["BOT_TOKEN"]
ADMINS = [int(x) for x in os.environ["ADMIN_ID"].replace(" ", "").split(",") if x]
ADMIN = ADMINS[0]
MG_KEY = os.getenv("MGRAM_API_KEY")            # основной сервис заданий
MG_SECRET = os.getenv("MGRAM_WEBHOOK_SECRET")  # секрет webhook MGram (или команда /mgram_webhook)
DB_KEY = os.getenv("DARKBOOST_KEY")            # дополнительный сервис
DB_SECRET = os.getenv("DARKBOOST_SECRET")      # секрет webhook DarkBoost (из @boosts_app)
PUBLIC_URL = os.getenv("PUBLIC_URL", "").rstrip("/")
PORT = int(os.getenv("PORT", "8080"))
CHANNEL = os.getenv("REQUIRED_CHANNEL", "")    # например @KotFreeStars (бот должен быть админом канала)
CHANNEL_URL = os.getenv("CHANNEL_URL") or (f"https://t.me/{CHANNEL.lstrip('@')}" if CHANNEL.startswith("@") else "")
SUPPORT = os.getenv("SUPPORT_USERNAME", "Zabivaka68")
BOT_USERNAME = os.getenv("BOT_USERNAME", "KotFreeStarsBot")
WITHDRAW_HOURS = 24                                              # подарок отправляется вручную, срок для текстов
HOLD_DAYS = 0                                                   # удержания нет: звёзды сразу на баланс
PAYOUT_CHANNEL = os.getenv("PAYOUT_CHANNEL", "")                # канал выплат, например @KotPayouts (бот админ канала)
PAYOUT_URL = os.getenv("PAYOUT_URL") or (f"https://t.me/{PAYOUT_CHANNEL.lstrip('@')}" if PAYOUT_CHANNEL.startswith("@") else "")

# Все суммы в сотых долях звезды: 28 = 0.28 ⭐. Значения ниже можно менять прямо в боте: /xpanel
STAR = 100
REWARD = 30                  # за задание (0.3 ⭐)
PENALTY = 20                 # штраф сверху при отписке (вместе с наградой)
ONBOARD = 3                  # стартовые задания без награды
REF_PCT = 5                  # % от заработка друга
REF_BONUS = 6 * STAR         # бонус за друга
REF_NEED = 10                # заданий друга для бонуса
BONUS_NEED = 13              # заданий для Дара кошки
BONUS_STARS = 50             # размер Дара кошки (0.5 ⭐)
BONUS_WINDOW = 12 * 3600     # сколько можно забрать
BONUS_COOLDOWN = 24 * 3600   # откат бонуса
WD_TASKS = 3                 # для вывода: заданий за неделю
NFT_MIN = 600 * STAR         # с какого баланса доступен вывод NFT
NFT_TIME = "от 12 до 72 часов"
MONITOR_H = 72               # сколько часов следим за отпиской после задания
AD_RUB = 0.6                 # твой доход за одно задание, ₽ (для расчёта прибыли)
STAR_RUB = 1.4               # во сколько ₽ тебе обходится 1 звезда
CHURN = 30                   # % людей, которые отписываются (для расчёта прибыли)
WEEK_PRIZES = [500, 300, 200, 100, 100]   # призы недели за друзей, места 1-5
PREMIUM = {3: 1000, 6: 1500, 12: 2500}   # Telegram Premium: месяцев -> цена в звёздах (задано Telegram)
HOLD = HOLD_DAYS * 86400
HOLD_TXT = f"через {HOLD_DAYS} дн." if HOLD_DAYS else "сразу"
GUIDE_VER = 3

HEAD = "🐱 Kot Free Stars"
LINE = "━━━━━━━━━━━━━━"

# ======================= БАЗА =======================
db = sqlite3.connect(os.path.join(os.getenv("DATA_DIR", "."), "bot.db"), isolation_level=None, check_same_thread=False)
db.row_factory = sqlite3.Row
db.execute("PRAGMA journal_mode=WAL")
db.execute("PRAGMA synchronous=NORMAL")
db.executescript("""
CREATE TABLE IF NOT EXISTS users(id INTEGER PRIMARY KEY, balance INTEGER DEFAULT 0, ref INTEGER, done INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS tasks(id INTEGER PRIMARY KEY, chat TEXT, url TEXT, slots INTEGER, active INTEGER DEFAULT 1);
CREATE TABLE IF NOT EXISTS cl(user_id INTEGER, tkey TEXT, status TEXT, due INTEGER DEFAULT 0,
  onboarding INTEGER DEFAULT 0, created INTEGER DEFAULT 0, PRIMARY KEY(user_id, tkey));
CREATE TABLE IF NOT EXISTS withdrawals(id INTEGER PRIMARY KEY, user_id INTEGER, gift_id TEXT, stars INTEGER, status TEXT, created INTEGER);
CREATE TABLE IF NOT EXISTS captcha(user_id INTEGER PRIMARY KEY, answer TEXT, wrong INTEGER DEFAULT 0, until INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS links(session_id INTEGER PRIMARY KEY, user_id INTEGER, link TEXT);
CREATE TABLE IF NOT EXISTS screens(user_id INTEGER PRIMARY KEY, msg_id INTEGER);
CREATE TABLE IF NOT EXISTS ledger(id INTEGER PRIMARY KEY, user_id INTEGER, delta INTEGER, reason TEXT, ts INTEGER, bal INTEGER);
CREATE TABLE IF NOT EXISTS meta(k TEXT PRIMARY KEY, v TEXT);
CREATE TABLE IF NOT EXISTS reviews(id INTEGER PRIMARY KEY, user_id INTEGER, rating INTEGER, text TEXT DEFAULT '', status TEXT, created INTEGER, moderated INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS nft(id INTEGER PRIMARY KEY, user_id INTEGER, link TEXT, status TEXT, price INTEGER DEFAULT 0, created INTEGER, updated INTEGER);
""")
USER_COLS = [
    ("verified", "INTEGER DEFAULT 0"), ("guide_ver", "INTEGER DEFAULT 0"), ("name", "TEXT DEFAULT ''"),
    ("username", "TEXT DEFAULT ''"), ("code", "TEXT"), ("created", "INTEGER DEFAULT 0"),
    ("onboard_total", f"INTEGER DEFAULT {ONBOARD}"), ("onboard_done", "INTEGER DEFAULT 0"),
    ("onboard_to", "INTEGER DEFAULT 0"), ("ref_custom", "INTEGER DEFAULT 0"), ("ref_bonus_amt", f"INTEGER DEFAULT {REF_BONUS}"),
    ("ref_need", f"INTEGER DEFAULT {REF_NEED}"), ("ref_bonus_paid", "INTEGER DEFAULT 0"),
    ("ref_earned", "INTEGER DEFAULT 0"), ("is_partner", "INTEGER DEFAULT 0"), ("p_bonus", "INTEGER DEFAULT 0"),
    ("p_onboard", "INTEGER DEFAULT 0"), ("p_to", "TEXT DEFAULT 'partner'"), ("bonus_count", "INTEGER DEFAULT 0"),
    ("bonus_ready", "INTEGER DEFAULT 0"), ("bonus_next", "INTEGER DEFAULT 0"), ("bonus_burned", "INTEGER DEFAULT 0"),
    ("blocked", "INTEGER DEFAULT 0"), ("ref_valid_ts", "INTEGER DEFAULT 0"),
]
have = {r["name"] for r in db.execute("PRAGMA table_info(users)")}
for name, ddl in USER_COLS:
    if name not in have:
        db.execute(f"ALTER TABLE users ADD COLUMN {name} {ddl}")
if "due" not in {r["name"] for r in db.execute("PRAGMA table_info(withdrawals)")}:
    db.execute("ALTER TABLE withdrawals ADD COLUMN due INTEGER DEFAULT 0")
if "via" not in {r["name"] for r in db.execute("PRAGMA table_info(withdrawals)")}:
    db.execute("ALTER TABLE withdrawals ADD COLUMN via TEXT DEFAULT ''")
if "last_check" not in {r["name"] for r in db.execute("PRAGMA table_info(cl)")}:
    db.execute("ALTER TABLE cl ADD COLUMN last_check INTEGER DEFAULT 0")
db.executescript("""
CREATE INDEX IF NOT EXISTS i_cl_status ON cl(status, due);
CREATE INDEX IF NOT EXISTS i_cl_created ON cl(created, last_check);
CREATE INDEX IF NOT EXISTS i_cl_tkey ON cl(tkey, status);
CREATE INDEX IF NOT EXISTS i_users_ref ON users(ref);
CREATE INDEX IF NOT EXISTS i_users_code ON users(code);
CREATE INDEX IF NOT EXISTS i_users_created ON users(created);
CREATE INDEX IF NOT EXISTS i_users_validts ON users(ref_valid_ts);
CREATE INDEX IF NOT EXISTS i_ledger_user ON ledger(user_id, id);
CREATE INDEX IF NOT EXISTS i_wd_status ON withdrawals(status, due);
CREATE INDEX IF NOT EXISTS i_nft_status ON nft(status);
CREATE INDEX IF NOT EXISTS i_rv_status ON reviews(status, id);
""")


def gen_code():
    while True:
        c = "".join(random.choices(string.ascii_lowercase + string.digits, k=7))
        if not db.execute("SELECT 1 FROM users WHERE code=?", (c,)).fetchone():
            return c


def _migrate_v2():
    """Со старой версии (суммы в десятых долях, старые claims) на новую (сотые)."""
    if db.execute("PRAGMA user_version").fetchone()[0] >= 2:
        return
    db.execute("BEGIN")
    db.execute("UPDATE users SET balance=balance*10, onboard_done=onboard_total")  # старые юзеры без стартовых
    db.execute("UPDATE users SET ref_bonus_paid=1 WHERE done>=ref_need")           # бонус за них уже выдан
    for r in db.execute("SELECT id FROM users WHERE code IS NULL").fetchall():
        db.execute("UPDATE users SET code=? WHERE id=?", (gen_code(), r["id"]))
    old = db.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='claims'").fetchone()
    if old:
        for r in db.execute("SELECT user_id, task_id, status, due FROM claims").fetchall():
            tk = f"db:{-r['task_id']}" if r["task_id"] < 0 else f"m:{r['task_id']}"
            st = {"hold": "hold", "paid": "paid"}.get(r["status"], "skip")
            db.execute("INSERT OR IGNORE INTO cl(user_id,tkey,status,due) VALUES(?,?,?,?)", (r["user_id"], tk, st, r["due"]))
    db.execute("PRAGMA user_version=2")
    db.execute("COMMIT")



def migrate():
    _migrate_v2()
    if db.execute("PRAGMA user_version").fetchone()[0] < 3:
        db.execute("BEGIN")
        db.execute("UPDATE users SET ref_custom=1 WHERE ref IN (SELECT id FROM users WHERE is_partner=1)")
        db.execute("UPDATE users SET ref_bonus_amt=0, ref_need=0 WHERE ref_custom=0")   # 0 = брать текущие настройки
        db.execute("PRAGMA user_version=3")
        db.execute("COMMIT")


migrate()


def q(sql, *a):
    return db.execute(sql, a)


@contextlib.contextmanager
def tx():
    db.execute("BEGIN")
    try:
        yield
    except BaseException:
        db.execute("ROLLBACK")
        raise
    else:
        db.execute("COMMIT")


def get_meta(k, default=None):
    r = q("SELECT v FROM meta WHERE k=?", k).fetchone()
    return r["v"] if r else default


def set_meta(k, v):
    q("INSERT OR REPLACE INTO meta VALUES(?,?)", k, v)


SETTINGS = {   # ключ: (переменная, тип, подпись, эмодзи)
    "reward": ("REWARD", "stars", "Награда за задание", "⭐"),
    "penalty": ("PENALTY", "stars", "Штраф сверху за отписку", "🚫"),
    "onboard": ("ONBOARD", "int", "Стартовых заданий (без награды)", "🚀"),
    "ref_bonus": ("REF_BONUS", "stars", "Бонус за друга", "🤝"),
    "ref_need": ("REF_NEED", "int", "Заданий друга для бонуса", "🎯"),
    "ref_pct": ("REF_PCT", "int", "% от заработка друга", "💸"),
    "bonus_stars": ("BONUS_STARS", "stars", "Награда Дара кошки", "🐟"),
    "bonus_need": ("BONUS_NEED", "int", "Заданий для Дара кошки", "🐾"),
    "wd_tasks": ("WD_TASKS", "int", "Заданий за неделю для вывода", "🎁"),
    "nft_min": ("NFT_MIN", "stars", "NFT-вывод от (баланс)", "💎"),
    "monitor_h": ("MONITOR_H", "int", "Часов следить за отпиской", "👁"),
    "prizes": ("WEEK_PRIZES", "list", "Призы недели (места 1-5)", "🏆"),
    "ad_rub": ("AD_RUB", "float", "Твой доход за задание, ₽", "💵"),
    "star_rub": ("STAR_RUB", "float", "Цена 1 звезды, ₽", "🪙"),
    "churn": ("CHURN", "int", "% отписок (для расчёта)", "📉"),
}


def parse_setting(kind, raw):
    raw = str(raw).replace(",", ".") if kind != "list" else str(raw)
    if kind == "stars":
        v = int(round(float(raw) * STAR))
        assert v >= 0
        return v
    if kind == "int":
        v = int(float(raw))
        assert v >= 0
        return v
    if kind == "float":
        v = float(raw)
        assert v >= 0
        return v
    vals = [int(round(float(x.replace(",", ".")) * STAR)) for x in raw.replace(";", " ").replace(",", " ").split()]
    assert 1 <= len(vals) <= 5 and all(v >= 0 for v in vals)
    return vals


def setting_text(key):
    g, kind, *_ = SETTINGS[key]
    v = globals()[g]
    if kind == "stars":
        return fmt(v)
    if kind == "list":
        return ", ".join(f"{x / STAR:g}" for x in v) + " ⭐"
    return f"{v:g}" if kind == "float" else str(v)


def apply_setting(key, raw):
    g, kind, *_ = SETTINGS[key]
    v = parse_setting(kind, raw)
    globals()[g] = v
    set_meta("set:" + key, json.dumps(v))
    return setting_text(key)


def load_settings():
    for key, (g, *_rest) in SETTINGS.items():
        v = get_meta("set:" + key)
        if v is not None:
            globals()[g] = json.loads(v)


def fmt(v):
    s = f"{v / STAR:.2f}".rstrip("0").rstrip(".")
    return f"{s} ⭐"


def dur(sec):
    sec = max(int(sec), 0)
    h, m = sec // 3600, sec % 3600 // 60
    return f"{h} ч {m} мин" if h else f"{m} мин"


load_settings()


def get_user(uid):
    return q("SELECT * FROM users WHERE id=?", uid).fetchone()


def add_balance(uid, delta, reason):
    q("UPDATE users SET balance=balance+? WHERE id=?", delta, uid)
    bal = q("SELECT balance FROM users WHERE id=?", uid).fetchone()[0]
    q("INSERT INTO ledger(user_id,delta,reason,ts,bal) VALUES(?,?,?,?,?)", uid, delta, reason, int(time.time()), bal)


def register(uid, first_name, username, arg=None):
    u = get_user(uid)
    if u:
        q("UPDATE users SET name=?, username=? WHERE id=?", first_name or "", username or "", uid)
        return get_user(uid)
    ref = None
    if arg:
        if arg.startswith("r"):
            r = q("SELECT id FROM users WHERE code=?", arg[1:]).fetchone()
            ref = r["id"] if r else None
        elif arg.isdecimal() and len(arg) < 16:
            r = get_user(int(arg))
            ref = r["id"] if r else None
    if ref == uid:
        ref = None
    total, to, bonus, custom = ONBOARD, 0, 0, 0       # 0 = брать бонус и порог из текущих настроек (/xpanel)
    if ref:
        p = get_user(ref)
        if p["is_partner"]:
            total = p["p_onboard"] or ONBOARD
            bonus = p["p_bonus"] or 0
            to = ref if p["p_to"] == "partner" else 0
            custom = 1
    q("""INSERT INTO users(id,name,username,ref,code,onboard_total,onboard_to,ref_bonus_amt,ref_need,ref_custom,created)
         VALUES(?,?,?,?,?,?,?,?,?,?,?)""", uid, first_name or "", username or "", ref, gen_code(), total, to, bonus, 0,
      custom, int(time.time()))
    return get_user(uid)


def is_verified(uid):
    u = get_user(uid)
    return bool(u and u["verified"])


def hold_count(uid):
    return q("SELECT COUNT(*) FROM cl WHERE user_id=? AND status='hold' AND onboarding=0", uid).fetchone()[0]


# ======================= ИНТЕРФЕЙС =======================
BTN_EARN, BTN_WALLET, BTN_BONUS = "⭐ Заработать звёзды", "👤 Профиль", "🐱 Дар кошки"
BTN_FRIENDS, BTN_GIFT, BTN_GUIDE = "🤝 Друзья", "🎁 Вывод подарком", "📖 Инструкция"
BTN_SUPPORT, BTN_ADMIN = "🛟 Поддержка", "🛠 Админка"
BTN_TOP, BTN_REVIEWS = "🏆 Топ", "💬 Отзывы"


def menu_kb(uid):
    K = KeyboardButton
    rows = [[K(text=BTN_EARN)],
            [K(text=BTN_WALLET), K(text=BTN_BONUS)],
            [K(text=BTN_FRIENDS), K(text=BTN_TOP)],
            [K(text=BTN_GIFT), K(text=BTN_REVIEWS)],
            [K(text=BTN_GUIDE), K(text=BTN_SUPPORT)]]
    if uid in ADMINS:
        rows.append([K(text=BTN_ADMIN)])
    return ReplyKeyboardMarkup(keyboard=rows, resize_keyboard=True, is_persistent=True)


def welcome():
    return (f"{HEAD}\n{LINE}\n"
            f"⭐ Подписывайся на каналы и запускай ботов: +{fmt(REWARD)} за задание, {HOLD_TXT} на баланс.\n"
            f"🐱 Дар кошки: {fmt(BONUS_STARS)} за {BONUS_NEED} заданий.\n"
            f"🤝 {fmt(REF_BONUS)} за друга + {REF_PCT}% от его заработка.\n"
            f"🎁 Вывод подарками Telegram: выполни {WD_TASKS} задания за неделю, и можно выводить.\n\n"
            f"Выбирай действие в меню внизу 👇")


def guide_text():
    return (f"📌 {HEAD}: как это работает\n{LINE}\n"
            f"1️⃣ Сначала {ONBOARD} стартовых задания. За них звёзды не начисляются, это вход в бота.\n"
            f"2️⃣ Дальше «{BTN_EARN}»: нажми «Перейти», подпишись или запусти бота, вернись и нажми «✅ Подтвердить».\n"
            f"3️⃣ За каждое задание +{fmt(REWARD)}, {HOLD_TXT} на баланс. Не нравится задание: «Пропустить».\n"
            f"4️⃣ Нельзя отписываться: награда сгорает и штраф {fmt(PENALTY)} сверху (всего {fmt(REWARD + PENALTY)}). "
            f"Мы следим за подпиской {MONITOR_H} ч.\n"
            f"5️⃣ «{BTN_BONUS}»: {BONUS_NEED} заданий = {fmt(BONUS_STARS)}. Забрать нужно за 12 часов, получить можно раз в сутки.\n"
            f"6️⃣ «{BTN_FRIENDS}»: {fmt(REF_BONUS)} за друга, который выполнит {REF_NEED} заданий, плюс {REF_PCT}% от его заработка. "
            f"Каждую неделю призы за топ-5 по друзьям («{BTN_TOP}»).\n"
            f"7️⃣ Вывод подарком Telegram: выполни {WD_TASKS} задания за неделю. Заявка получает номер, канал выплат указан в разделе вывода.\n\n"
            f"🛟 Поддержка: @{SUPPORT}")


CHANNEL_TEXT = (f"{HEAD}\n{LINE}\n📢 Обязательная подписка\n\n"
                f"Чтобы пользоваться ботом, подпишись на наш канал и нажми «Я подписался».")


def channel_kb():
    rows = []
    if CHANNEL_URL:
        rows.append([Btn(text="🐱 Канал Kot Free Stars", url=CHANNEL_URL)])
    rows.append([Btn(text="✅ Я подписался", callback_data="sub:check")])
    return Kb(inline_keyboard=rows)


async def screen(m: Message, text, kb=None, reply_kb=None):
    """Новый экран: сначала показываем его, потом убираем нажатие юзера и прошлый экран (чат остаётся чистым)."""
    uid = m.from_user.id
    old = q("SELECT msg_id FROM screens WHERE user_id=?", uid).fetchone()
    sent = await m.answer(text, reply_markup=kb if kb is not None else reply_kb)
    q("INSERT OR REPLACE INTO screens VALUES(?,?)", uid, sent.message_id)
    async def quiet(aw):
        with contextlib.suppress(Exception):
            await aw
    dels = [quiet(m.delete())] + ([quiet(m.bot.delete_message(uid, old[0]))] if old else [])
    await asyncio.gather(*dels)


async def show(t, text, kb=None):
    """Для сообщений: новый экран, для inline-кнопок: правим то же сообщение."""
    if isinstance(t, Message):
        return await screen(t, text, kb)
    try:
        await t.message.edit_text(text, reply_markup=kb)
    except TelegramBadRequest as e:
        if "not modified" not in str(e):
            await t.message.answer(text, reply_markup=kb)


async def send_guide(bot, uid):
    """Закреплённая инструкция (один раз на версию)."""
    u = get_user(uid)
    if not u or u["guide_ver"] >= GUIDE_VER:
        return
    kb = Kb(inline_keyboard=[[Btn(text="🛟 Поддержка", url=f"https://t.me/{SUPPORT}")]])
    msg = await bot.send_message(uid, guide_text(), reply_markup=kb)
    q("UPDATE users SET guide_ver=? WHERE id=?", GUIDE_VER, uid)
    try:
        await bot.unpin_all_chat_messages(uid)
        await bot.pin_chat_message(uid, msg.message_id, disable_notification=True)
    except TelegramAPIError:
        pass


# ======================= ПРОВЕРКА НА ЧЕЛОВЕКА =======================
EMOJI = ["🍎", "🚗", "🐶", "⭐", "🎈", "🍕", "🔥", "🌳", "🎁", "🐱"]


def new_captcha(uid):
    opts = random.sample(EMOJI, 6)
    ans = random.choice(opts)
    q("""INSERT INTO captcha(user_id, answer) VALUES(?,?)
         ON CONFLICT(user_id) DO UPDATE SET answer=excluded.answer""", uid, ans)
    kb = Kb(inline_keyboard=[[Btn(text=e, callback_data=f"cap:{e}") for e in opts[:3]],
                             [Btn(text=e, callback_data=f"cap:{e}") for e in opts[3:]]])
    return f"{HEAD}\n{LINE}\n🤖 Подтверди, что ты не бот: нажми {ans}", kb


# ======================= ЭТАПЫ ДОСТУПА =======================
_sub_cache = {}


async def subscribed(bot, chat, uid):
    m = await bot.get_chat_member(chat, uid)
    return m.status in ("member", "administrator", "creator") or bool(getattr(m, "is_member", False))


async def channel_ok(bot, uid):
    if not CHANNEL:
        return True
    if _sub_cache.get(uid, 0) > time.time():
        return True
    try:
        ok = await subscribed(bot, CHANNEL, uid)
    except TelegramAPIError:
        logging.warning("не могу проверить подписку на %s: бот должен быть админом канала", CHANNEL)
        return True
    if ok:
        _sub_cache[uid] = time.time() + 600
    return ok


async def stage(bot, uid):
    u = get_user(uid)
    if not u or not u["verified"]:
        return "captcha"
    if not await channel_ok(bot, uid):
        return "channel"
    if u["onboard_done"] < u["onboard_total"]:
        return "onboard"
    return "ok"


def admin_bypass(uid):
    return uid in ADMINS and get_meta("admin_gate", "off") == "off"


async def stage_screen(t, st):
    uid = t.from_user.id
    if st == "captcha":
        text, kb = new_captcha(uid)
        await show(t, text, kb)
    elif st == "channel":
        await show(t, CHANNEL_TEXT, channel_kb())
    elif st == "onboard":
        await send_task(t)


async def advance(t):
    uid = t.from_user.id
    st = await stage(t.bot, uid)
    if st != "ok":
        return await stage_screen(t, st)
    if isinstance(t, Message):
        await t.answer(welcome(), reply_markup=menu_kb(uid))
    else:
        await show(t, f"{HEAD}\n{LINE}\n🎉 Доступ открыт!")
        await t.message.answer(welcome(), reply_markup=menu_kb(uid))
    await send_guide(t.bot, uid)


class Guard(BaseMiddleware):
    async def __call__(self, handler, event, data):
        u = event.from_user
        chat = getattr(event, "chat", None)
        if u is None or (chat is not None and chat.type != "private"):
            return await handler(event, data)
        if admin_bypass(u.id):
            register(u.id, u.first_name, u.username)
            q("UPDATE users SET verified=1, onboard_done=onboard_total WHERE id=? AND (verified=0 OR onboard_done<onboard_total)", u.id)
            return await handler(event, data)
        if u.id in ADMINS and isinstance(event, Message) and (event.text or "").startswith("/"):
            return await handler(event, data)
        if isinstance(event, Message) and (event.text or "").strip().lower().startswith("/myid"):
            return await handler(event, data)
        st = await stage(data["bot"], u.id)
        if st == "ok":
            return await handler(event, data)
        if isinstance(event, CallbackQuery):
            d = event.data or ""
            if ((st == "captcha" and d.startswith("cap:")) or (st == "channel" and d.startswith("sub:"))
                    or (st == "onboard" and (d.startswith("tk:") or d == "tasks"))):
                return await handler(event, data)
            await stage_screen(event, st)
            return await event.answer()
        if (event.text or "").startswith("/start"):
            return await handler(event, data)
        await stage_screen(event, st)


dp = Dispatcher()
dp.message.filter(F.chat.type == "private")
dp.message.outer_middleware(Guard())
dp.callback_query.outer_middleware(Guard())


@dp.message(Command("myid"))
async def myid(m: Message):
    """Чтобы понять, почему нет админки: сравни ID с ADMIN_ID на хостинге."""
    await m.answer(f"Твой Telegram ID: {m.from_user.id}\nАдмин-доступ: {'да' if m.from_user.id in ADMINS else 'нет'}")


@dp.message(CommandStart())
async def start(m: Message, command: CommandObject):
    u = m.from_user
    register(u.id, u.first_name, u.username, command.args)
    await advance(m)


@dp.callback_query(F.data.startswith("cap:"))
async def cap(c: CallbackQuery):
    uid, choice = c.from_user.id, c.data[4:]
    register(uid, c.from_user.first_name, c.from_user.username)
    row = q("SELECT answer, wrong, until FROM captcha WHERE user_id=?", uid).fetchone()
    if not row:
        text, kb = new_captcha(uid)
        await show(c, text, kb)
        return await c.answer()
    if row["until"] > time.time():
        return await c.answer("Слишком много ошибок, подожди минуту", show_alert=True)
    if choice == row["answer"]:
        q("UPDATE users SET verified=1 WHERE id=?", uid)
        q("DELETE FROM captcha WHERE user_id=?", uid)
        await c.answer("Готово ✅")
        return await advance(c)
    wrong = row["wrong"] + 1
    if wrong >= 5:
        q("UPDATE captcha SET wrong=0, until=? WHERE user_id=?", int(time.time()) + 60, uid)
        return await c.answer("Слишком много ошибок, подожди минуту", show_alert=True)
    q("UPDATE captcha SET wrong=? WHERE user_id=?", wrong, uid)
    text, kb = new_captcha(uid)
    await show(c, text, kb)
    await c.answer("Неверно, попробуй ещё")


@dp.callback_query(F.data == "sub:check")
async def sub_check(c: CallbackQuery):
    _sub_cache.pop(c.from_user.id, None)
    if not await channel_ok(c.bot, c.from_user.id):
        return await c.answer("Подписку не вижу. Подпишись на канал и нажми ещё раз.", show_alert=True)
    await c.answer("Подписка есть ✅")
    await advance(c)


# ======================= СЕРВИСЫ ЗАДАНИЙ =======================
async def http_post(url, payload, headers):
    async with ClientSession(timeout=ClientTimeout(total=12)) as s:
        async with s.post(url, json=payload, headers=headers) as r:
            return await r.json(content_type=None)


# ---- MGram (основной) ----
MG_DONE = {"completed", "complete", "done", "success", "confirmed", "paid", "approved", "ok", "subscribed"}


MG_ERR = ""


async def mg_call(path, payload):
    global MG_ERR
    try:
        j = await http_post("https://api.mgram.biz" + path, payload, {"Authorization": f"Bearer {MG_KEY}"})
    except Exception as e:
        logging.exception("mgram %s", path)
        MG_ERR = f"{type(e).__name__}: {e}"[:250]
        return None
    logging.info("mgram %s -> %s", path, j)
    if not isinstance(j, dict) or j.get("ok") is False:
        MG_ERR = str(j)[:300]
        return None
    MG_ERR = ""
    d = j.get("data", j)
    return d if isinstance(d, dict) else None


def mg_done(t):
    return (str(t.get("status", "")).lower() in MG_DONE or t.get("done") is True or t.get("completed") is True)


def is_max(link, typ=""):
    """Задания, ведущие в мессенджер Max, не показываем."""
    return bool(re.match(r"https?://([^/]*\.)?max\.(ru|me|app)(/|$)", (link or "").lower())) or "max" == str(typ).lower()


def tg_payload(tgu):
    p = {"user_id": tgu.id}
    for k in ("language_code", "is_premium", "first_name", "username"):
        v = getattr(tgu, k, None)
        if v:
            p[k] = v
    return p


def claimed(uid, tkey):
    return q("SELECT 1 FROM cl WHERE user_id=? AND tkey=?", uid, tkey).fetchone() is not None


async def mg_next(uid, tgu, bot):
    if not MG_KEY:
        return None
    data = await mg_call("/tasks", tg_payload(tgu))
    if not data or data.get("skip"):      # skip: заданий нет или всё выполнено
        return None
    for t in data.get("tasks") or []:
        tid = t.get("id")
        if tid is None or mg_done(t) or not t.get("link") or is_max(t["link"], t.get("type")):
            continue
        tkey = f"mg:{tid}"
        if claimed(uid, tkey):
            continue
        return {"tkey": tkey, "title": t.get("title") or t.get("button_text") or "Спонсор", "link": t["link"],
                "button": t.get("button_text"), "type": t.get("type") or ""}
    return None


async def mg_check(tgu, bot, tkey):
    """«Подтвердить»: True выполнено, False нет, None сервис не ответил."""
    tid = int(tkey.split(":")[1])
    data = await mg_call("/tasks/check", {"user_id": tgu.id, "task_ids": [tid]})
    if data is None or str(data.get("status", "")).lower() == "error":
        return None
    for t in data.get("tasks") or []:
        if t.get("id") == tid:
            return mg_done(t)
    return str(data.get("status", "")).lower() == "completed"      # задание ушло из списка: засчитано, только если всё completed


# ---- DarkBoost (дополнительный) ----
async def darkboost(path, payload):
    return await http_post(f"https://darkboosts.com/api/v1/tasks/{path}", payload, {"Auth": DB_KEY})


async def db_next(uid, tgu, bot):
    if not DB_KEY:
        return None
    try:
        d = await darkboost("next", {"user_id": uid, "chat_id": uid, "username": tgu.username or ""})
    except Exception:
        logging.exception("darkboost next")
        return None
    if d.get("status") != "ok":
        logging.info("darkboost next: %s", d)
        return None
    tkey = f"db:{d['session_id']}"
    if claimed(uid, tkey):
        return None
    if is_max(d["task"].get("link"), d["task"].get("type")):     # Max пропускаем
        with contextlib.suppress(Exception):
            await darkboost("skip", {"user_id": uid, "session_id": d["session_id"]})
        q("INSERT OR IGNORE INTO cl(user_id,tkey,status,created) VALUES(?,?,'skip',?)", uid, tkey, int(time.time()))
        return None
    return {"tkey": tkey, "title": d["task"]["title"], "link": d["task"]["link"]}


async def db_check(tgu, bot, tkey):
    try:
        d = await darkboost("check", {"user_id": tgu.id, "session_id": int(tkey.split(":")[1])})
    except Exception:
        logging.exception("darkboost check")
        return None
    logging.info("darkboost check: %s", d)
    return d.get("status") == "ok"


# ---- Flowly: подключается, когда будет документация API (см. README) ----

# ---- свои задания (канал, где бот админ) ----
async def m_next(uid, tgu, bot):
    for _ in range(5):
        row = q("""SELECT id, url, chat FROM tasks t WHERE active=1
            AND NOT EXISTS(SELECT 1 FROM cl WHERE user_id=? AND tkey='m:'||t.id)
            AND slots > (SELECT COUNT(*) FROM cl WHERE tkey='m:'||t.id AND status IN ('hold','paid'))
            ORDER BY RANDOM() LIMIT 1""", uid).fetchone()
        if not row:
            return None
        try:
            already = await subscribed(bot, row["chat"], uid)
        except TelegramAPIError:
            return None
        if is_max(row["url"]):
            q("INSERT OR IGNORE INTO cl(user_id,tkey,status,created) VALUES(?,?,'skip',?)", uid, f"m:{row['id']}", int(time.time()))
            continue
        if already:   # уже был подписан до задания: не оплачиваем
            q("INSERT OR IGNORE INTO cl(user_id,tkey,status,created) VALUES(?,?,'skip',?)", uid, f"m:{row['id']}", int(time.time()))
            continue
        return {"tkey": f"m:{row['id']}", "title": "Подписка на канал", "link": row["url"]}
    return None


async def m_check(tgu, bot, tkey):
    row = q("SELECT chat, slots FROM tasks WHERE id=? AND active=1", int(tkey.split(":")[1])).fetchone()
    if not row:
        return False
    try:
        return await subscribed(bot, row["chat"], tgu.id)
    except TelegramAPIError:
        return None


PROVIDERS = [mg_next, db_next, m_next]            # порядок: MGram → DarkBoost → свои
CHECKERS = {"mg": mg_check, "db": db_check, "m": m_check}


async def next_offer(uid, tgu, bot):
    for prov in PROVIDERS:
        try:
            o = await prov(uid, tgu, bot)
        except Exception:
            logging.exception("provider %s", prov.__name__)
            continue
        if o:
            return o
    return None


# ======================= ЗАДАНИЯ: ЭКРАНЫ =======================
MG_UNSUB = {"refunded", "cancelled", "canceled", "left", "unsubscribed", "revoked"}
DEFAULT_BC = "Задания обновились, жми /start 🎁"


def weekly_tasks(uid):
    return q("""SELECT COUNT(*) FROM cl WHERE user_id=? AND onboarding=0 AND status IN ('hold','paid')
                AND created>?""", uid, int(time.time()) - 7 * 86400).fetchone()[0]


def wd_block(uid):
    """Единственное условие вывода: WD_TASKS заданий за неделю. Возвращает текст отказа или None."""
    n = weekly_tasks(uid)
    if n < WD_TASKS:
        return f"Для вывода выполни {WD_TASKS} задания за неделю. Сейчас: {n}/{WD_TASKS}."
    return None


async def send_task(t, avoid=None):
    uid = t.from_user.id
    u = get_user(uid)
    onb = u["onboard_done"] < u["onboard_total"]
    head = f"{HEAD}\n{LINE}\n"
    o = await next_offer(uid, t.from_user, t.bot)
    if not o:
        kb = Kb(inline_keyboard=[[Btn(text="🔄 Обновить", callback_data="tasks")]])
        extra = f"🚀 Стартовые задания: {u['onboard_done']}/{u['onboard_total']}\n\n" if onb else ""
        diag = ""
        if uid in ADMINS:
            own = q("SELECT COUNT(*) FROM tasks WHERE active=1").fetchone()[0]
            diag = (f"\n\n🔧 Только для админа:\nMGram: {'ключ задан' if MG_KEY else 'КЛЮЧ НЕ ЗАДАН'}"
                    + (f", ошибка: {MG_ERR}" if MG_ERR else "")
                    + f"\nDarkBoost: {'ключ задан' if DB_KEY else 'не подключён'}\nСвои задания: {own}"
                    "\nПроверка MGram: /mgram_test · своё задание: /addtask @канал https://t.me/канал 100")
        await show(t, head + extra + "😿 Заданий пока нет, загляни чуть позже." + diag, kb)
        return None
    if onb:
        prize = (f"🚀 Стартовое задание {u['onboard_done'] + 1} из {u['onboard_total']}\n"
                 "За стартовые звёзды не начисляются: это вход в бота.")
    else:
        prize = f"Вознаграждение: +{fmt(REWARD)}" + ("" if HOLD_DAYS == 0 else f" · {HOLD_TXT}")
    action = "Запусти бота" if "bot" in str(o.get("type", "")).lower() else "Подпишись на канал"
    text = (head + "💡 Получай Звёзды за простые задания!\n\n"
            f"✅ {action} и нажми «Подтвердить»\n📌 {o['title']}\n\n" + prize)
    kb = Kb(inline_keyboard=[[Btn(text=o.get("button") or "🔗 Перейти", url=o["link"]),
                              Btn(text="✅ Подтвердить", callback_data=f"tk:c:{o['tkey']}")],
                             [Btn(text="⏭ Пропустить", callback_data=f"tk:s:{o['tkey']}")]])
    await show(t, text, kb)
    return "same" if avoid == o["tkey"] else None


@dp.callback_query(F.data == "tasks")
async def tasks_cb(c: CallbackQuery):
    await send_task(c)
    await c.answer()


# ---- Дар кошки (бонус за задания) ----
def bonus_refresh(uid):
    u = get_user(uid)
    if u["bonus_ready"] and time.time() > u["bonus_ready"] + BONUS_WINDOW:
        q("UPDATE users SET bonus_ready=0, bonus_burned=bonus_burned+? WHERE id=?", BONUS_STARS, uid)   # не забрал: сгорел


def bonus_on_task(uid):
    """+1 к счётчику; True, если бонус только что открылся."""
    bonus_refresh(uid)
    q("UPDATE users SET bonus_count=bonus_count+1 WHERE id=?", uid)
    u, now = get_user(uid), int(time.time())
    if not u["bonus_ready"] and u["bonus_count"] >= BONUS_NEED and now >= u["bonus_next"]:
        q("UPDATE users SET bonus_count=bonus_count-?, bonus_ready=?, bonus_next=? WHERE id=?",
          BONUS_NEED, now, now + BONUS_COOLDOWN, uid)
        return True
    return False


def register_completion(uid, tkey):
    """Задание подтверждено. Возвращает (onboarding, finished_onboarding, bonus_unlocked) или None."""
    u = get_user(uid)
    onb = u["onboard_done"] < u["onboard_total"]
    now = int(time.time())
    with tx():
        if not q("INSERT OR IGNORE INTO cl(user_id,tkey,status,due,onboarding,created,last_check) VALUES(?,?,'hold',?,?,?,?)",
                 uid, tkey, now + HOLD, int(onb), now, now).rowcount:
            return None
        if onb:
            q("UPDATE users SET onboard_done=onboard_done+1 WHERE id=?", uid)
            res = (True, u["onboard_done"] + 1 >= u["onboard_total"], False)
        else:
            res = (False, False, bonus_on_task(uid))
    if HOLD == 0:   # без удержания: звёзды сразу на баланс
        credit(uid, tkey)
    return res


async def complete_task(c: CallbackQuery, tkey):
    uid = c.from_user.id
    r = register_completion(uid, tkey)
    if r is None:
        await c.answer()
        return await send_task(c)
    onb, finished, unlocked = r
    if unlocked:
        await c.answer(f"🐱 Дар кошки открыт! Забери {fmt(BONUS_STARS)} в разделе «{BTN_BONUS}» в течение 12 часов.",
                       show_alert=True)
    elif onb:
        await c.answer("Стартовое задание выполнено ✅")
    elif HOLD == 0:
        await c.answer(f"Выполнено ✅ +{fmt(REWARD)} на баланс")
    else:
        await c.answer(f"Выполнено ✅ Награда придёт {HOLD_TXT}")
    if finished:
        return await advance(c)
    await send_task(c)


@dp.callback_query(F.data.startswith("tk:"))
async def tk(c: CallbackQuery):
    """c: «Подтвердить», s: «Пропустить», n: старая кнопка «Следующее задание» (в старых сообщениях)."""
    parts = c.data.split(":", 2)
    if len(parts) != 3:
        return await c.answer()
    _, act, tkey = parts
    uid, prov = c.from_user.id, tkey.split(":")[0]
    if claimed(uid, tkey):          # старое сообщение или двойное нажатие
        await c.answer()
        return await send_task(c)
    if act == "s":
        return await do_skip(c, tkey)
    try:
        res = await CHECKERS[prov](c.from_user, c.bot, tkey) if prov in CHECKERS else False
    except (ValueError, IndexError):
        await c.answer("Задание устарело")
        return await send_task(c)
    if res is None:
        return await c.answer("Сервис не отвечает, попробуй чуть позже", show_alert=True)
    if not res:
        if act == "n":
            return await do_skip(c, tkey, "Задание не выполнено, показываю следующее")
        return await c.answer("Выполнения не вижу. Нажми «Перейти», выполни задание и снова «Подтвердить».",
                              show_alert=True)
    await complete_task(c, tkey)


async def do_skip(c: CallbackQuery, tkey, toast=None):
    uid, prov = c.from_user.id, tkey.split(":")[0]
    if prov == "db":
        try:
            d = await darkboost("skip", {"user_id": uid, "session_id": int(tkey.split(":")[1])})
        except Exception:
            logging.exception("darkboost skip")
            return await c.answer("Сервис не отвечает, попробуй позже", show_alert=True)
        logging.info("darkboost skip: %s", d)
        if d.get("status") == "skip_guarded":
            return await c.answer(f"Слишком много пропусков подряд, подожди {d.get('retry_after') or 30} сек. "
                                  "или выполни это задание.", show_alert=True)
    q("INSERT OR REPLACE INTO cl(user_id,tkey,status,created) VALUES(?,?,'skip',?)", uid, tkey, int(time.time()))
    r = await send_task(c, avoid=tkey)
    if r == "same":
        return await c.answer("Не получилось пропустить, выполни это задание или попробуй ещё раз", show_alert=True)
    await c.answer(toast)


# ======================= НАЧИСЛЕНИЯ, ШТРАФЫ =======================
def release_holds():
    """Удержания больше нет: всё, что висело «на проверке», уходит на баланс."""
    n = 0
    for r in q("SELECT user_id, tkey FROM cl WHERE status='hold'").fetchall():
        credit(r["user_id"], r["tkey"])
        n += 1
    return n


def credit(uid, tkey):
    with tx():
        c = q("SELECT onboarding FROM cl WHERE user_id=? AND tkey=? AND status='hold'", uid, tkey).fetchone()
        if not c:
            return
        q("UPDATE cl SET status='paid' WHERE user_id=? AND tkey=?", uid, tkey)
        u = get_user(uid)
        if c["onboarding"]:
            if u["onboard_to"]:   # стартовые задания друга-партнёра идут партнёру, иначе остаются у владельца
                add_balance(u["onboard_to"], REWARD, f"стартовое задание приглашённого {uid}")
            return
        add_balance(uid, REWARD, "задание")
        q("UPDATE users SET done=done+1 WHERE id=?", uid)
        if u["ref"] and get_user(u["ref"]):
            com = REWARD * REF_PCT // 100
            if com:
                add_balance(u["ref"], com, f"{REF_PCT}% от заработка друга {uid}")
                q("UPDATE users SET ref_earned=ref_earned+? WHERE id=?", com, u["ref"])
            bonus_amt, need = u["ref_bonus_amt"] or REF_BONUS, u["ref_need"] or REF_NEED
            if not u["ref_bonus_paid"] and u["done"] + 1 >= need:
                add_balance(u["ref"], bonus_amt, f"бонус за друга {uid}")
                q("UPDATE users SET ref_earned=ref_earned+? WHERE id=?", bonus_amt, u["ref"])
                q("UPDATE users SET ref_bonus_paid=1, ref_valid_ts=? WHERE id=?", int(time.time()), uid)


def penalize(uid, tkey):
    """Отписка. Возвращает размер штрафа (0 для стартовых), None если нечего штрафовать."""
    with tx():
        c = q("SELECT status, onboarding FROM cl WHERE user_id=? AND tkey=? AND status IN ('hold','paid')",
              uid, tkey).fetchone()
        if not c:
            return None
        q("UPDATE cl SET status='refunded' WHERE user_id=? AND tkey=?", uid, tkey)
        if c["onboarding"]:
            return 0
        if c["status"] == "paid":
            add_balance(uid, -(REWARD + PENALTY), "штраф: отписка после начисления")
            q("UPDATE users SET done=MAX(done-1,0) WHERE id=?", uid)
        else:
            add_balance(uid, -PENALTY, "штраф: отписка до начисления (награда сгорела)")
        return REWARD + PENALTY


BOT_REF = None


async def penalize_notify(uid, tkey):
    loss = penalize(uid, tkey)
    if loss and BOT_REF:
        with contextlib.suppress(TelegramAPIError):
            await BOT_REF.send_message(uid, f"⚠️ Ты отписался от задания. Награда сгорела, штраф: {fmt(loss)} всего.")


async def still_ok(bot, uid, tkey):
    """True: подписан, False: отписался (штрафуем), None: не знаем."""
    prov = tkey.split(":")[0]
    if prov == "m":
        row = q("SELECT chat FROM tasks WHERE id=?", int(tkey.split(":")[1])).fetchone()
        if not row:
            return None
        try:
            return await subscribed(bot, row["chat"], uid)
        except TelegramAPIError:
            return None
    if prov == "mg" and MG_KEY:
        tid = int(tkey.split(":")[1])
        data = await mg_call("/tasks/check", {"user_id": uid, "task_ids": [tid]})
        for t in (data or {}).get("tasks") or []:
            if t.get("id") == tid:
                if str(t.get("status", "")).lower() in MG_UNSUB:   # штрафуем только по явному статусу отписки
                    return False
                return True if mg_done(t) else None
    return None   # DarkBoost: отписки приходят webhook'ом


async def monitor(bot):
    """Следим за подпиской на СВОИ каналы MONITOR_H часов. MGram и DarkBoost сообщают об отписке вебхуками."""
    now = int(time.time())
    rows = q("""SELECT user_id, tkey FROM cl WHERE status IN ('hold','paid') AND tkey LIKE 'm:%' AND created>?
                AND last_check<? ORDER BY last_check LIMIT 100""", now - MONITOR_H * 3600, now - 300).fetchall()
    for r in rows:
        q("UPDATE cl SET last_check=? WHERE user_id=? AND tkey=?", now, r["user_id"], r["tkey"])
        try:
            if await still_ok(bot, r["user_id"], r["tkey"]) is False:
                await penalize_notify(r["user_id"], r["tkey"])
        except Exception:
            logging.exception("monitor %s", dict(r))
        await asyncio.sleep(0.05)


async def checker(bot):
    while True:
        try:
            release_holds()
            await monitor(bot)
        except Exception:
            logging.exception("checker")
        await asyncio.sleep(60)


admin = F.from_user.id.in_(ADMINS)   # фильтр: команды и кнопки только для твоего ID


# ======================= МЕНЮ =======================
@dp.message(F.text == BTN_EARN)
async def earn(m: Message):
    await send_task(m)


def profile_stats(uid):
    earned = q("""SELECT COALESCE(SUM(delta),0) FROM ledger WHERE user_id=? AND delta>0 AND reason NOT LIKE 'админ%'
                  AND reason NOT LIKE 'возврат%' AND reason NOT LIKE 'отмена%'""", uid).fetchone()[0]
    tasks = q("SELECT COUNT(*) FROM cl WHERE user_id=? AND status IN ('hold','paid')", uid).fetchone()[0]
    out = (q("SELECT COALESCE(SUM(stars),0) FROM withdrawals WHERE user_id=? AND status='sent'", uid).fetchone()[0] * STAR
           + q("SELECT COALESCE(SUM(price),0) FROM nft WHERE user_id=? AND status='done'", uid).fetchone()[0])
    return earned, tasks, out


@dp.message(F.text == BTN_WALLET)
async def wallet(m: Message):
    u = get_user(m.from_user.id)
    hold = hold_count(u["id"])
    earned, tasks, out = profile_stats(u["id"])
    wk = weekly_tasks(u["id"])
    lines = [f"{HEAD}\n{LINE}\n👤 Профиль\n", f"🆔 {u['id']}", f"💰 Баланс: {fmt(u['balance'])}"]
    if hold:
        lines.append(f"⏳ На проверке: {fmt(hold * REWARD)} ({hold} зад.), придёт {HOLD_TXT}")
    lines += ["", "📊 Статистика:", f"• Всего заработано: {fmt(earned)}", f"• Заданий выполнено: {tasks}",
              f"• Всего выведено: {fmt(out)}", "",
              f"🎁 Вывод: {min(wk, WD_TASKS)}/{WD_TASKS} заданий за неделю" + (" ✅" if wk >= WD_TASKS else ""),
              f"🐱 До Дара кошки: ещё {max(BONUS_NEED - u['bonus_count'], 0)} зад."]
    for w in q("SELECT stars, due, gift_id FROM withdrawals WHERE user_id=? AND status='pending' ORDER BY due",
               u["id"]).fetchall():
        lines.append(f"🎁 В очереди на вывод: {wd_label(w)} (через {dur(w['due'] - time.time())})")
    for n in q("SELECT id, status, price FROM nft WHERE user_id=? AND status IN ('new','paid')", u["id"]).fetchall():
        lines.append(f"💎 NFT #{n['id']}: ждём подтверждения цены" if n["status"] == "new"
                     else f"💎 NFT #{n['id']}: оплачен ({fmt(n['price'])}), отправим {NFT_TIME}")
    await show(m, "\n".join(lines))


@dp.message(F.text == BTN_BONUS)
async def bonus(m: Message):
    uid = m.from_user.id
    bonus_refresh(uid)
    u, now = get_user(uid), time.time()
    head = f"{HEAD}\n{LINE}\n🐱 Дар кошки\n\n"
    if u["bonus_ready"]:
        left = u["bonus_ready"] + BONUS_WINDOW - now
        kb = Kb(inline_keyboard=[[Btn(text=f"🐟 Забрать {fmt(BONUS_STARS)}", callback_data="bonus:claim")]])
        return await show(m, head + f"🐟 Кошка принесла тебе {fmt(BONUS_STARS)}! Забери в течение {dur(left)}, "
                                    "пока она не убежала.", kb)
    cd = ""
    if u["bonus_next"] > now:
        cd = f"\n🐾 Кошка отдыхает: следующий дар через {dur(u['bonus_next'] - now)}."
    await show(m, head + f"Выполни {BONUS_NEED} заданий, и кошка принесёт тебе {fmt(BONUS_STARS)} 🐟\n\n"
                         f"Прогресс: {min(u['bonus_count'], BONUS_NEED)}/{BONUS_NEED}{cd}\n\n"
                         "Дар можно получить раз в сутки и забрать за 12 часов.")


@dp.callback_query(F.data == "bonus:claim")
async def bonus_claim(c: CallbackQuery):
    uid = c.from_user.id
    bonus_refresh(uid)
    with tx():
        if not get_user(uid)["bonus_ready"]:
            ok = False
        else:
            q("UPDATE users SET bonus_ready=0 WHERE id=?", uid)
            add_balance(uid, BONUS_STARS, "Дар кошки")
            ok = True
    if not ok:
        await show(c, f"{HEAD}\n{LINE}\n🐾 Дар кошки уже забран или сгорел.")
        return await c.answer()
    await show(c, f"{HEAD}\n{LINE}\n🐟 Дар кошки получен: +{fmt(BONUS_STARS)} на баланс!")
    await c.answer("Дар получен ✅")


def share_text():
    return (f"🐱 Kot Free Stars: зарабатывай звёзды ⭐ за простые задания!\n\n"
            f"🎁 За друга {fmt(REF_BONUS)} после выполнения {REF_NEED} заданий\n"
            f"💸 И ещё {REF_PCT}% от его заработка\n\nЗаходи по моей ссылке 👇")


def nick(u):
    return f"@{u['username']}" if u["username"] else (u["name"] or "Друг")


def mask_name(u):
    s = (u["username"] or u["name"] or "user") if u else "user"
    return s[:2] + "***"


def friend_line(r):
    hold = hold_count(r["id"])
    need = r["ref_need"] or REF_NEED
    total = r["onboard_total"] + need
    tasks = r["done"] + hold
    got = min(r["onboard_done"], r["onboard_total"]) + min(tasks, need)
    if r["onboard_done"] < r["onboard_total"]:
        stage_ = f"стартовое {r['onboard_done']}/{r['onboard_total']}"
    elif tasks >= need:
        stage_ = f"✅ прошёл, заданий: {tasks}"
    else:
        stage_ = f"задание {tasks}/{need}"
    return f"• {nick(r)}: {stage_} · {int(got * 100 / total)}%"


@dp.message(F.text == BTN_FRIENDS)
async def friends(m: Message):
    u = get_user(m.from_user.id)
    link = f"https://t.me/{BOT_USERNAME}?start=r{u['code']}"
    refs = q("SELECT * FROM users WHERE ref=? ORDER BY created DESC", u["id"]).fetchall()
    text = (f"{HEAD}\n{LINE}\n🤝 Друзья\n\n"
            f"🎁 {fmt(REF_BONUS)} за друга, который выполнит {REF_NEED} заданий\n"
            f"💸 {REF_PCT}% от заработка каждого друга\n"
            f"🏆 Топ-5 недели получают призы: раздел «{BTN_TOP}»\n\n"
            f"🔗 Твоя ссылка:\n{link}\n")
    if m.from_user.id in ADMINS:   # общие цифры видит только админ
        started = sum(1 for r in refs if r["onboard_done"] >= r["onboard_total"])
        text += (f"\n👑 Только для админа:\nПриглашено: {len(refs)} · прошли старт: {started}\n"
                 f"Заработано с друзей: {fmt(u['ref_earned'])}\n")
    if refs:
        text += "\n📊 Твои друзья:\n" + "\n".join(friend_line(r) for r in refs[:20])
    share = f"https://t.me/share/url?url={quote(link)}&text={quote(share_text())}"
    await show(m, text, Kb(inline_keyboard=[[Btn(text="📤 Отправить друзьям", url=share)]]))


@dp.message(F.text == BTN_GUIDE)
async def guide(m: Message):
    await show(m, guide_text())


@dp.message(F.text == BTN_SUPPORT)
async def support(m: Message):
    await show(m, f"{HEAD}\n{LINE}\n🛟 Поддержка\n\nЕсли что-то не работает или не пришли звёзды, пиши: @{SUPPORT}",
               Kb(inline_keyboard=[[Btn(text="🛟 Написать в поддержку", url=f"https://t.me/{SUPPORT}")]]))


# ---- время по Москве, топы ----
MSK = 3 * 3600


def msk_day_start(ts):
    return ((int(ts) + MSK) // 86400) * 86400 - MSK


def msk_week_start(ts):
    d = msk_day_start(ts)
    return d - time.gmtime(d + MSK).tm_wday * 86400


def top_referrers(start, end, limit=5):
    return q("""SELECT ref AS uid, COUNT(*) AS n FROM users WHERE ref IS NOT NULL AND ref_bonus_paid=1
                AND ref_valid_ts>=? AND ref_valid_ts<? GROUP BY ref ORDER BY n DESC, MIN(ref_valid_ts) LIMIT ?""",
             start, end, limit).fetchall()


@dp.message(F.text == BTN_TOP)
async def top(m: Message):
    uid = m.from_user.id
    start = msk_week_start(time.time())
    rows = top_referrers(start, start + 7 * 86400, 5)
    lines = []
    for i in range(5):
        prize = fmt(WEEK_PRIZES[i]) if i < len(WEEK_PRIZES) else "—"
        if i < len(rows):
            lines.append(f"{i + 1}. {mask_name(get_user(rows[i]['uid']))} · друзей: {rows[i]['n']} · приз {prize}")
        else:
            lines.append(f"{i + 1}. свободно · приз {prize}")
    mine = q("""SELECT COUNT(*) FROM users WHERE ref=? AND ref_bonus_paid=1 AND ref_valid_ts>=? AND ref_valid_ts<?""",
             uid, start, start + 7 * 86400).fetchone()[0]
    text = (f"{HEAD}\n{LINE}\n🏆 Топ недели по друзьям\n(друг засчитывается, когда выполнит {REF_NEED} заданий)\n\n"
            + "\n".join(lines) + f"\n\nТвои друзья на этой неделе: {mine}\nИтоги недели: в понедельник в 00:00 МСК")
    for k in ("daily_text", "week_text"):
        if get_meta(k):
            text += "\n\n" + get_meta(k)
    await show(m, text)


# ---- вывод подарками Telegram ----
def chan_line():
    ref = PAYOUT_CHANNEL if PAYOUT_CHANNEL.startswith("@") else PAYOUT_URL
    return f"\n\nКанал с выводами: {ref}" if ref else ""


def when_txt():
    return f"вручную, обычно в течение {WITHDRAW_HOURS} ч"


async def gift_list(bot, uid):
    bal = get_user(uid)["balance"]
    try:
        catalog = (await bot.get_available_gifts()).gifts
    except TelegramAPIError:
        logging.exception("get_available_gifts")
        return "🎁 Список подарков сейчас недоступен, попробуй через минуту.", None
    items = sorted((g for g in catalog if g.remaining_count != 0 and g.star_count * STAR <= bal),
                   key=lambda g: g.star_count)[:20]
    btns = [Btn(text=f"{g.star_count}⭐", callback_data=f"buy:{g.id}") for g in items]
    rows = [btns[i:i + 2] for i in range(0, len(btns), 2)]
    rows += [[Btn(text=f"💎 Premium на {mo} мес · {price} ⭐", callback_data=f"buy:prem:{mo}")]
             for mo, price in PREMIUM.items() if bal >= price * STAR]
    if not rows:
        return f"Заработано: {fmt(bal)}\n\nПока не хватает звёзд даже на самый дешёвый подарок (от 15 ⭐)." + chan_line(), None
    extra = "" if WITHDRAW_HOURS == 0 else f"\nПодарок придёт {when_txt()}."
    return f"Заработано: {fmt(bal)}\n\nВыбери сумму для вывода{extra}" + chan_line(), Kb(inline_keyboard=rows)


def withdraw_choice(bal):
    return (f"Заработано: {fmt(bal)}\n\nВыбери способ:\n"
            f"🎁 Обычные подарки: придут {when_txt()}\n"
            f"💎 NFT-подарок: пришли ссылку на нужный NFT. ⚠️ Вывод NFT занимает {NFT_TIME}." + chan_line(),
            Kb(inline_keyboard=[[Btn(text=f"🎁 Обычные подарки ({when_txt()})", callback_data="wd:reg")],
                                [Btn(text="💎 NFT-подарок (12–72 ч)", callback_data="wd:nft")]]))


@dp.message(F.text == BTN_GIFT)
async def gifts(m: Message, bot: Bot):
    uid = m.from_user.id
    block = wd_block(uid)
    if block:
        return await show(m, f"{HEAD}\n{LINE}\n🎁 {block}")
    bal = get_user(uid)["balance"]
    if bal >= NFT_MIN:
        text, kb = withdraw_choice(bal)
    else:
        text, kb = await gift_list(bot, uid)
    await show(m, text, kb)


@dp.callback_query(F.data.startswith("wd:"))
async def wd_cb(c: CallbackQuery, bot: Bot):
    uid, act = c.from_user.id, c.data[3:]
    block = wd_block(uid)
    if block:
        return await c.answer(block, show_alert=True)
    bal = get_user(uid)["balance"]
    if act == "reg":
        text, kb = await gift_list(bot, uid)
    elif act == "nft":
        if bal < NFT_MIN:
            return await c.answer(f"NFT выводится от {fmt(NFT_MIN)}", show_alert=True)
        text = (f"{HEAD}\n{LINE}\n💎 Вывод NFT-подарка\n\n"
                "1️⃣ Найди нужный NFT в Telegram и скопируй ссылку вида t.me/nft/…\n"
                "2️⃣ Пришли её сюда одним сообщением\n"
                "3️⃣ Мы проверим цену и подтвердим заявку. Звёзды спишутся только после подтверждения.\n\n"
                f"⚠️ Вывод NFT занимает {NFT_TIME}.\nТвой баланс: {fmt(bal)}")
        kb = Kb(inline_keyboard=[[Btn(text="⬅️ Назад", callback_data="wd:menu")]])
    else:
        text, kb = withdraw_choice(bal) if bal >= NFT_MIN else await gift_list(bot, uid)
    await show(c, text, kb)
    await c.answer()


def active_nft(uid):
    return q("SELECT * FROM nft WHERE user_id=? AND status IN ('new','paid') ORDER BY id DESC", uid).fetchone()


async def notify(bot, chat, text):
    with contextlib.suppress(TelegramAPIError):
        await bot.send_message(chat, text)


@dp.message(F.text.regexp(r"(?s).*t\.me/nft/[\w\-]+"))
async def nft_link(m: Message, bot: Bot):
    uid = m.from_user.id
    link = "https://" + re.search(r"t\.me/nft/[\w\-]+", m.text).group(0)
    u = get_user(uid)
    head = f"{HEAD}\n{LINE}\n💎 "
    if u["balance"] < NFT_MIN:
        return await show(m, head + f"NFT выводится от {fmt(NFT_MIN)}. У тебя {fmt(u['balance'])}.")
    block = wd_block(uid)
    if block:
        return await show(m, head + block)
    if active_nft(uid):
        return await show(m, head + "У тебя уже есть активная заявка на NFT. Дождись, пока её обработают.")
    now = int(time.time())
    nid = q("INSERT INTO nft(user_id,link,status,created,updated) VALUES(?,?,'new',?,?)", uid, link, now, now).lastrowid
    await show(m, head + f"Заявка на NFT №{nid} принята\n{link}\n\n⚠️ Вывод NFT занимает {NFT_TIME}.\n"
                         "Мы проверим цену и подтвердим заявку. Звёзды спишутся только после подтверждения.")
    who = f"@{u['username']}" if u["username"] else (u["name"] or "без ника")
    for adm in ADMINS:
        await notify(bot, adm, f"💎 Заявка NFT #{nid} от {who} (id {uid}), баланс {fmt(u['balance'])}\n{link}\n\n"
                               f"Подтвердить цену: /nft {nid} цена_⭐\nОтклонить: /nft {nid} no причина")


@dp.callback_query(F.data.startswith("buy:"))
async def buy(c: CallbackQuery, bot: Bot):
    uid, gid = c.from_user.id, c.data[4:]
    block = wd_block(uid)
    if block:
        return await c.answer(block, show_alert=True)
    if gid.startswith("prem:"):
        stars = PREMIUM.get(int(gid.split(":")[1]) if gid.split(":")[1].isdigit() else 0)
        if not stars:
            return await c.answer("Такого варианта нет", show_alert=True)
        label = f"Premium на {gid.split(':')[1]} мес"
    else:
        try:
            gift = next((g for g in (await bot.get_available_gifts()).gifts if g.id == gid), None)
        except TelegramAPIError:
            return await c.answer("Telegram не отвечает, попробуй через минуту", show_alert=True)
        if not gift:
            return await c.answer("Подарок больше недоступен", show_alert=True)
        stars, label = gift.star_count, f"подарок за {gift.star_count} ⭐"
    cost, now = stars * STAR, int(time.time())
    wid = None
    with tx():   # резервируем звёзды сразу: двойной клик не даст два подарка (без await внутри транзакции)
        if q("UPDATE users SET balance=balance-? WHERE id=? AND balance>=?", cost, uid, cost).rowcount:
            wid = q("INSERT INTO withdrawals(user_id, gift_id, stars, status, created, due) VALUES(?,?,?,'pending',?,?)",
                uid, gid, stars, now, now + WITHDRAW_HOURS * 3600).lastrowid
            q("INSERT INTO ledger(user_id,delta,reason,ts,bal) VALUES(?,?,?,?,(SELECT balance FROM users WHERE id=?))",
              uid, -cost, f"заявка №{wid} на вывод: {label}", now, uid)
    if wid is None:
        return await c.answer("Не хватает звёзд", show_alert=True)
    await announce_request(bot, wid)
    await show(c, f"{HEAD}\n{LINE}\n🎁 Заявка №{wid}: {label}\n"
                  f"Принята. Подарок отправит администратор вручную, обычно в течение {WITHDRAW_HOURS} ч. "
                  "Когда отправим, напишем сообщением." + chan_line())
    await c.answer(f"Заявка №{wid} принята ✅")


def wd_label(w):
    if w["gift_id"].startswith("prem:"):
        return f"Premium на {w['gift_id'].split(':')[1]} мес"
    return f"подарок за {w['stars']} ⭐"


async def post_payout(bot, text):
    if PAYOUT_CHANNEL:
        await notify(bot, PAYOUT_CHANNEL, text)


def who_is(u):
    return f"@{u['username']}" if u["username"] else f"без ника, id {u['id']}"


async def announce_request(bot, wid):
    """Заявка на вывод: тебе с кнопками и в канал выплат с юзернеймом."""
    w = q("SELECT * FROM withdrawals WHERE id=?", wid).fetchone()
    u = get_user(w["user_id"])
    text = f"🆕 Заявка на вывод №{wid}\n👤 {who_is(u)} ({u['name'] or '—'})\n🎁 {wd_label(w)}"
    prof = f"https://t.me/{u['username']}" if u["username"] else f"tg://user?id={u['id']}"
    kb = Kb(inline_keyboard=[[Btn(text="✅ Отправил", callback_data=f"wdok:{wid}"), Btn(text="❌ Отклонить", callback_data=f"wdno:{wid}")],
                             [Btn(text="👤 Профиль", url=prof)]])
    for adm in ADMINS:
        with contextlib.suppress(TelegramAPIError):
            await bot.send_message(adm, text + f"\n💰 Остаток: {fmt(u['balance'])}", reply_markup=kb)
    await post_payout(bot, text + "\n⏳ Ожидает отправки")


async def finish_withdrawal(bot, wid, ok):
    """ok=True: подарок отправлен. ok=False: заявка отклонена, звёзды возвращаются."""
    w = q("SELECT * FROM withdrawals WHERE id=? AND status='pending'", wid).fetchone()
    if not w:
        return None
    uid = w["user_id"]
    u = get_user(uid)
    if ok:
        q("UPDATE withdrawals SET status='sent', via='manual' WHERE id=?", wid)
        await notify(bot, uid, f"🎁 Заявка №{wid}: {wd_label(w)} отправлен! Проверь профиль.")
        await post_payout(bot, f"✅ Выплата №{wid} выполнена\n👤 {who_is(u)}\n🎁 {wd_label(w)}")
        return "sent"
    with tx():
        q("UPDATE withdrawals SET status='cancelled' WHERE id=?", wid)
        add_balance(uid, w["stars"] * STAR, f"возврат: заявка №{wid} отклонена")
    await notify(bot, uid, f"Заявка №{wid} отклонена, звёзды вернул на баланс. Вопросы: @{SUPPORT}")
    await post_payout(bot, f"❌ Заявка №{wid} отклонена")
    return "cancelled"


@dp.callback_query(F.data.regexp(r"^wd(ok|no):\d+$"), admin)
async def wd_admin(c: CallbackQuery, bot: Bot):
    ok = c.data.startswith("wdok")
    r = await finish_withdrawal(bot, int(c.data.split(":")[1]), ok)
    if r is None:
        return await c.answer("Уже обработана", show_alert=True)
    label = "✅ Отправлено" if ok else "❌ Отклонена, звёзды возвращены"
    with contextlib.suppress(TelegramAPIError):
        await c.message.edit_text(f"{c.message.text}\n\n{label}", reply_markup=None)
    await c.answer(label)


# ======================= РАССЫЛКА, ИТОГИ ДНЯ И НЕДЕЛИ =======================
async def broadcast(bot, text, report_to=None):
    sent = blocked = 0
    for r in q("SELECT id FROM users WHERE blocked=0 AND verified=1").fetchall():
        for attempt in range(2):
            try:
                await bot.send_message(r["id"], text)
                sent += 1
            except TelegramRetryAfter as e:
                await asyncio.sleep(e.retry_after + 1)
                continue
            except TelegramForbiddenError:
                q("UPDATE users SET blocked=1 WHERE id=?", r["id"])
                blocked += 1
            except TelegramAPIError:
                pass
            break
        await asyncio.sleep(0.05)
    if report_to:
        await notify(bot, report_to, f"📨 Рассылка завершена: доставлено {sent}, заблокировали бота {blocked}.")
    return sent, blocked


async def daily_results(bot, day_start):
    end = day_start + 86400
    ref_top = top_referrers(day_start, end, 3)
    earn_top = q("""SELECT user_id AS uid, COUNT(*) AS n FROM cl WHERE created>=? AND created<? AND onboarding=0
                    AND status IN ('hold','paid') GROUP BY user_id ORDER BY n DESC LIMIT 3""", day_start, end).fetchall()
    new = q("SELECT COUNT(*) FROM users WHERE created>=? AND created<?", day_start, end).fetchone()[0]
    tasks = q("SELECT COUNT(*) FROM cl WHERE created>=? AND created<? AND onboarding=0 AND status IN ('hold','paid')",
              day_start, end).fetchone()[0]
    pays = q("SELECT COUNT(*), COALESCE(SUM(stars),0) FROM withdrawals WHERE status='sent' AND created>=? AND created<?",
             day_start, end).fetchone()
    medals = "🥇🥈🥉"
    lines = [f"📅 Итоги дня {time.strftime('%d.%m', time.gmtime(day_start + MSK))}", "", "🏆 Топ приглашений:"]
    lines += [f"{medals[i]} {mask_name(get_user(r['uid']))}: друзей {r['n']}" for i, r in enumerate(ref_top)] or ["пока никого"]
    lines += ["", "⭐ Топ по заданиям:"]
    lines += [f"{medals[i]} {mask_name(get_user(r['uid']))}: {r['n']} зад." for i, r in enumerate(earn_top)] or ["пока никого"]
    lines += ["", f"👥 Новых: {new} · ✅ Заданий: {tasks} · 💸 Выплат: {pays[0]} ({pays[1]} ⭐)"]
    text = "\n".join(lines)
    set_meta("daily_text", text)
    await post_payout(bot, text)
    return text


async def weekly_results(bot, week_start):
    rows = top_referrers(week_start, week_start + 7 * 86400, 5)
    medals = ["🥇", "🥈", "🥉", "4️⃣", "5️⃣"]
    lines = [f"🏆 Итоги недели {time.strftime('%d.%m', time.gmtime(week_start + MSK))}"
             f"–{time.strftime('%d.%m', time.gmtime(week_start + 6 * 86400 + MSK))}", ""]
    for i, r in enumerate(rows):
        prize = WEEK_PRIZES[i] if i < len(WEEK_PRIZES) else 0
        if prize:
            add_balance(r["uid"], prize, f"приз недели: место {i + 1}")
            await notify(bot, r["uid"], f"🏆 Ты занял {i + 1} место в топе недели по друзьям! Приз: +{fmt(prize)}")
        lines.append(f"{medals[i]} {mask_name(get_user(r['uid']))}: друзей {r['n']} · приз {fmt(prize)}")
    if not rows:
        lines.append("На этой неделе победителей нет")
    text = "\n".join(lines)
    set_meta("week_text", text)
    await post_payout(bot, text)
    return text


async def tick_schedule(bot):
    now = int(time.time())
    today, wk = msk_day_start(now), msk_week_start(now)
    last = get_meta("last_day")
    if last is None:
        set_meta("last_day", str(today))
        set_meta("last_week", str(wk))
    else:
        if int(last) < today:   # наступила полночь по Москве
            set_meta("last_day", str(today))
            await daily_results(bot, today - 86400)
        if int(get_meta("last_week", str(wk))) < wk:   # наступил понедельник
            set_meta("last_week", str(wk))
            await weekly_results(bot, wk - 7 * 86400)
    freq = int(get_meta("bc_freq", "0") or 0)
    if freq and now - int(get_meta("bc_last", "0") or 0) >= freq:
        set_meta("bc_last", str(now))
        asyncio.create_task(broadcast(bot, get_meta("bc_text", DEFAULT_BC)))


async def scheduler(bot):
    while True:
        try:
            await tick_schedule(bot)
        except Exception:
            logging.exception("scheduler")
        await asyncio.sleep(30)




# ======================= ОТЗЫВЫ (с модерацией) =======================
RV_PAGE = 4
RV_COOLDOWN = 7 * 86400
BAD_WORDS = ("хуй", "хуе", "хуя", "пизд", "блят", "бляд", "ебан", "ебат", "ебал", "сука", "суки", "мудак", "гандон",
             "пидор", "пидар", "залуп", "fuck", "shit")
LINK_RE = re.compile(r"(https?://|www\.|t\.me|@\w{3,}|\b[\w-]+\.(com|ru|org|me|net|io|xyz|su)\b)", re.I)
LATEST = "id IN (SELECT MAX(id) FROM reviews WHERE status='approved' GROUP BY user_id)"


def rv_check(text):
    """Автомодерация: причина отказа или None. Дальше отзыв всё равно смотрит админ."""
    t = (text or "").strip()
    if not 5 <= len(t) <= 300:
        return "Отзыв должен быть от 5 до 300 символов."
    if LINK_RE.search(t):
        return "В отзыве нельзя оставлять ссылки и @упоминания."
    if any(w in t.lower() for w in BAD_WORDS):
        return "В отзыве нельзя использовать нецензурные слова."
    if re.search(r"(.)\1{7,}", t):
        return "Слишком много повторяющихся символов."
    return None


def rv_state(uid):
    """Оценка, которую юзер уже выбрал и теперь пишет текст (живёт 15 минут)."""
    v = get_meta(f"rv:{uid}")
    if not v:
        return None
    rating, ts = v.split(":")
    return int(rating) if time.time() - int(ts) < 900 else None


def rv_screen(page):
    cnt = q(f"SELECT COUNT(*), AVG(rating) FROM reviews WHERE status='approved' AND {LATEST}").fetchone()
    head = f"{HEAD}\n{LINE}\n💬 Отзывы\n\n"
    head += (f"⭐ Средняя оценка: {cnt[1]:.1f} из 5 · отзывов: {cnt[0]}\n\n" if cnt[0]
             else "Отзывов пока нет. Будь первым!\n\n")
    rows = q(f"""SELECT r.*, u.username, u.name FROM reviews r JOIN users u ON u.id=r.user_id
                 WHERE r.status='approved' AND r.{LATEST} ORDER BY r.id DESC LIMIT ? OFFSET ?""",
             RV_PAGE + 1, page * RV_PAGE).fetchall()
    body = "\n\n".join(f"{'⭐' * r['rating']} · {mask_name(r)} · {time.strftime('%d.%m', time.gmtime(r['created'] + MSK))}"
                        f"\n{r['text'] or '(без текста)'}" for r in rows[:RV_PAGE])
    nav = ([Btn(text="⬅️", callback_data=f"rv:p:{page - 1}")] if page else []) + \
          ([Btn(text="➡️", callback_data=f"rv:p:{page + 1}")] if len(rows) > RV_PAGE else [])
    kb = Kb(inline_keyboard=[[Btn(text="✍️ Оставить отзыв", callback_data="rv:new")]] + ([nav] if nav else []))
    return head + body, kb


@dp.message(F.text == BTN_REVIEWS)
async def reviews(m: Message):
    text, kb = rv_screen(0)
    await show(m, text, kb)


def rv_admin_text(r):
    u = get_user(r["user_id"])
    return (f"💬 Отзыв #{r['id']} на модерации\n{'⭐' * r['rating']} от {nick(u)} (id {u['id']})\n\n{r['text']}")


def rv_admin_kb(rid):
    return Kb(inline_keyboard=[[Btn(text="✅ Опубликовать", callback_data=f"rv:ok:{rid}"),
                                Btn(text="❌ Отклонить", callback_data=f"rv:no:{rid}")]])


@dp.callback_query(F.data.regexp(r"^rv:(new|s|x|r:[1-5]|p:\d+)$"))
async def rv_user(c: CallbackQuery):
    uid, d, now = c.from_user.id, c.data[3:], int(time.time())
    if d.startswith("p:"):
        text, kb = rv_screen(int(d[2:]))
        await show(c, text, kb)
    elif d == "new":
        last = q("SELECT MAX(created) FROM reviews WHERE user_id=?", uid).fetchone()[0] or 0
        if now - last < RV_COOLDOWN:
            return await c.answer(f"Отзыв можно оставить раз в 7 дней. Следующий через {dur(last + RV_COOLDOWN - now)}.",
                                  show_alert=True)
        kb = Kb(inline_keyboard=[[Btn(text=f"{i}⭐", callback_data=f"rv:r:{i}") for i in range(1, 6)],
                                 [Btn(text="⬅️ Назад", callback_data="rv:p:0")]])
        await show(c, f"{HEAD}\n{LINE}\n✍️ Поставь оценку от 1 до 5 звёзд", kb)
    elif d.startswith("r:"):
        n = int(d[2:])
        set_meta(f"rv:{uid}", f"{n}:{now}")
        kb = Kb(inline_keyboard=[[Btn(text="Без текста", callback_data="rv:s"), Btn(text="Отмена", callback_data="rv:x")]])
        await show(c, f"{HEAD}\n{LINE}\nТвоя оценка: {'⭐' * n}\n\nНапиши отзыв одним сообщением (5-300 символов, без ссылок и @). "
                      "Перед публикацией его проверит модератор.\nИли нажми «Без текста».", kb)
    elif d == "s":
        n = rv_state(uid)
        if n is None:
            return await c.answer("Время вышло, начни заново", show_alert=True)
        q("DELETE FROM meta WHERE k=?", f"rv:{uid}")
        q("INSERT INTO reviews(user_id,rating,text,status,created,moderated) VALUES(?,?,'','approved',?,?)", uid, n, now, now)
        text, kb = rv_screen(0)
        await show(c, "✅ Спасибо, оценка учтена!\n\n" + text, kb)
    elif d == "x":
        q("DELETE FROM meta WHERE k=?", f"rv:{uid}")
        text, kb = rv_screen(0)
        await show(c, text, kb)
    await c.answer()


async def rv_waiting(m: Message):
    return rv_state(m.from_user.id) is not None and not (m.text or "").startswith("/")


@dp.message(F.text, rv_waiting)
async def rv_text(m: Message, bot: Bot):
    uid = m.from_user.id
    n = rv_state(uid)
    why = rv_check(m.text)
    if why:
        return await show(m, f"{HEAD}\n{LINE}\n❌ {why}\nНапиши отзыв ещё раз одним сообщением.",
                          Kb(inline_keyboard=[[Btn(text="Отмена", callback_data="rv:x")]]))
    now = int(time.time())
    rid = q("INSERT INTO reviews(user_id,rating,text,status,created) VALUES(?,?,?,'pending',?)",
            uid, n, m.text.strip(), now).lastrowid
    q("DELETE FROM meta WHERE k=?", f"rv:{uid}")
    await show(m, f"{HEAD}\n{LINE}\n✅ Отзыв отправлен на модерацию. Он появится в разделе «{BTN_REVIEWS}» после проверки.")
    r = q("SELECT * FROM reviews WHERE id=?", rid).fetchone()
    for adm in ADMINS:
        with contextlib.suppress(TelegramAPIError):
            await bot.send_message(adm, rv_admin_text(r), reply_markup=rv_admin_kb(rid))


@dp.callback_query(F.data.regexp(r"^rv:(ok|no):\d+$"), admin)
async def rv_mod(c: CallbackQuery, bot: Bot):
    act, rid = c.data[3:].split(":")
    r = q("SELECT * FROM reviews WHERE id=? AND status='pending'", int(rid)).fetchone()
    if not r:
        return await c.answer("Уже обработан", show_alert=True)
    ok = act == "ok"
    q("UPDATE reviews SET status=?, moderated=? WHERE id=?", "approved" if ok else "rejected", int(time.time()), r["id"])
    await notify(bot, r["user_id"], "✅ Твой отзыв опубликован, спасибо!" if ok else "❌ Твой отзыв не прошёл модерацию.")
    label = "✅ Опубликован" if ok else "❌ Отклонён"
    with contextlib.suppress(TelegramAPIError):
        await c.message.edit_text(f"{rv_admin_text(r)}\n\n{label}",
                                  reply_markup=Kb(inline_keyboard=[[Btn(text="💬 Следующий на модерации", callback_data="adm:rv")]]))
    await c.answer(label)


# ======================= АДМИНКА =======================
PAGE = 8


def ts_fmt(ts):
    return time.strftime("%d.%m %H:%M", time.gmtime(ts))


def withdrawn_total():
    return (q("SELECT COALESCE(SUM(stars),0) FROM withdrawals WHERE status='sent'").fetchone()[0] * STAR
            + q("SELECT COALESCE(SUM(price),0) FROM nft WHERE status='done'").fetchone()[0])


def panel_text():
    now = int(time.time())
    n = q("SELECT COUNT(*) FROM users").fetchone()[0]
    today = q("SELECT COUNT(*) FROM users WHERE created>=?", msk_day_start(now)).fetchone()[0]
    week = q("SELECT COUNT(*) FROM users WHERE created>?", now - 7 * 86400).fetchone()[0]
    blocked = q("SELECT COUNT(*) FROM users WHERE blocked=1").fetchone()[0]
    refs = q("SELECT COUNT(*) FROM users WHERE ref IS NOT NULL AND ref_bonus_paid=1").fetchone()[0]
    bal = q("SELECT COALESCE(SUM(balance),0) FROM users").fetchone()[0]
    wait = (q("SELECT COUNT(*) FROM withdrawals WHERE status IN ('pending','check')").fetchone()[0]
            + q("SELECT COUNT(*) FROM nft WHERE status IN ('new','paid')").fetchone()[0])
    freq = int(get_meta("bc_freq", "0") or 0)
    bc = f"каждые {dur(freq)}" if freq else "выключена"
    pending_rv = q("SELECT COUNT(*) FROM reviews WHERE status='pending'").fetchone()[0]
    return (f"📊 Панель (время МСК)\n\n👥 Участников: {n}\n➕ Сегодня: {today}\n📅 За неделю: {week}\n"
            f"🚫 Заблокировали бота: {blocked}\n🤝 Засчитано рефералов: {refs}\n💰 Звёзд на балансах: {fmt(bal)}\n"
            f"⏳ Заявок на выводе: {wait}\n✅ Выведено за всё время: {fmt(withdrawn_total())}\n\n"
            f"💬 Отзывов на модерации: {pending_rv}\n\n"
            f"📣 Рассылка: {bc}\n✉️ Текст: {get_meta('bc_text', DEFAULT_BC)}\n\n"
            f"Баланс человека: /user ID или /user @ник (или просто пришли ник)\n"
            f"Настройки наград: /xpanel · Прибыль: /profit · Состояние: /status")


def panel_kb():
    freq = int(get_meta("bc_freq", "0") or 0)
    opts = [("1 мин", 60), ("5 мин", 300), ("15 мин", 900), ("1 час", 3600), ("6 часов", 21600), ("24 часа", 86400)]
    btns = [Btn(text=("✅ " if freq == v else "") + t, callback_data=f"adm:bf:{v}") for t, v in opts]
    return Kb(inline_keyboard=[
        [Btn(text="🔄 Обновить", callback_data="adm:home"), Btn(text="📨 Разослать сейчас", callback_data="adm:bn")],
        btns[:3], btns[3:],
        [Btn(text=("✅ " if freq == 0 else "") + "Выключить рассылку", callback_data="adm:bf:0")],
        [Btn(text="✏️ Изменить текст", callback_data="adm:bt"), Btn(text="✉️ Своё сообщение всем", callback_data="adm:bm")],
        [Btn(text="💬 Отзывы на модерации", callback_data="adm:rv")],
        [Btn(text="⚙️ Награды и настройки", callback_data="adm:s")],
        [Btn(text="📈 Прибыль", callback_data="adm:eco")],
        [Btn(text="👥 Пользователи", callback_data="adm:u:0"), Btn(text="📄 CSV", callback_data="adm:x")]])


@dp.message(F.text == BTN_ADMIN, admin)
@dp.message(Command("admin"), admin)
@dp.message(Command("panel"), admin)
async def admin_panel(m: Message):
    await show(m, panel_text(), panel_kb())


def settings_kb():
    rows = [[Btn(text=f"{e} {label}: {setting_text(k)}", callback_data=f"adm:se:{k}")]
            for k, (g, kind, label, e) in SETTINGS.items()]
    return Kb(inline_keyboard=rows + [[Btn(text="⬅️ В панель", callback_data="adm:home")]])


SETTINGS_TEXT = "⚙️ Панель настроек\nНажми на параметр, чтобы изменить:"


@dp.message(Command("xpanel"), admin)
async def xpanel(m: Message):
    await show(m, SETTINGS_TEXT, settings_kb())


def margin_task(r):
    """Чистая прибыль с одного задания при награде r (в сотых звезды), ₽."""
    ad, star, ch, rec = AD_RUB, STAR_RUB, CHURN / 100, 0.5
    rs = r / STAR
    return ad * (1 - ch) - rs * star * (1 + REF_PCT / 100) + ch * rec * (rs + PENALTY / STAR) * star


def partner_margin(onboard_n, bonus, to_partner):
    ad, star, ch = AD_RUB, STAR_RUB, CHURN / 100
    starter = onboard_n * ad * (1 - ch) - (onboard_n * REWARD / STAR * star if to_partner else 0)
    return starter + REF_NEED * margin_task(REWARD) - bonus / STAR * star


def profit_text():
    mt = margin_task(REWARD)
    ref = partner_margin(ONBOARD, REF_BONUS, False)
    day = BONUS_NEED * mt - BONUS_STARS / STAR * STAR_RUB
    prizes = sum(WEEK_PRIZES) / STAR * STAR_RUB
    r = REWARD
    while r > 0 and margin_task(r) < 0:
        r -= 1
    ok = lambda v: "✅" if v >= 0 else "⚠️"
    return (f"📈 Прибыль (по допущениям: доход {AD_RUB:g} ₽/задание, звезда {STAR_RUB:g} ₽, отписок {CHURN}%)\n\n"
            f"{ok(mt)} Задание: {mt:+.2f} ₽ (награда {fmt(REWARD)}, с учётом {REF_PCT}% рефереру и штрафов)\n"
            f"{ok(ref)} Друг с бонусом {fmt(REF_BONUS)}: {ref:+.2f} ₽ (стартовые задания дают доход без выплат)\n"
            f"{ok(day)} Дар кошки {fmt(BONUS_STARS)} за {BONUS_NEED} зад.: {day:+.2f} ₽ на человека\n"
            f"💸 Призы недели: {prizes:.0f} ₽ в неделю\n\n"
            f"Безубыточная награда за задание ≈ {r / STAR:.2f} ⭐. Подставь свои цифры в /xpanel: "
            f"«Твой доход за задание» и «Цена 1 звезды».\n"
            f"Вывод сразу: ты платишь звёзды раньше, чем рекламные сети начислят деньги (у них обычно удержание ~72 ч).")


@dp.message(Command("profit"), admin)
async def profit_cmd(m: Message):
    await m.answer(profit_text())


@dp.message(Command("status"), admin)
async def status_cmd(m: Message, bot: Bot):
    ok = lambda b: "✅" if b else "❌"
    mg_secret = bool(MG_SECRET or get_meta("mg_secret"))
    stars = None
    with contextlib.suppress(TelegramAPIError):
        stars = (await bot.get_my_star_balance()).amount
    pending_wd = q("SELECT COUNT(*) FROM withdrawals WHERE status='pending'").fetchone()[0]
    mon = q("SELECT COUNT(*) FROM cl WHERE status IN ('hold','paid') AND created>?", int(time.time()) - MONITOR_H * 3600).fetchone()[0]
    await m.answer(
        f"🩺 Состояние\n{ok(MG_KEY)} MGram ключ · {ok(mg_secret and PUBLIC_URL)} MGram webhook (отписки), нужен /mgram_webhook\n"
        f"{ok(DB_KEY)} DarkBoost ключ · {ok(DB_SECRET and PUBLIC_URL)} DarkBoost webhook (включи его в @boosts_app)\n"
        f"{ok(CHANNEL)} Обязательный канал · {ok(PAYOUT_CHANNEL)} Канал выплат\n"
        f"MGram: {MG_ERR or 'без ошибок'} · заявок на вывод ждут: {pending_wd}\n"
        f"Звёзды бота: {stars if stars is not None else '?'} ⭐ · долг пользователям: {fmt(q('SELECT COALESCE(SUM(balance),0) FROM users').fetchone()[0])}\n"
        f"Под наблюдением (отписки): {mon} заданий за {MONITOR_H} ч\n"
        f"Удержание: {HOLD_TXT} · вывод: {when_txt()}")


@dp.my_chat_member()
async def on_block(ev: ChatMemberUpdated):
    if ev.chat.type == "private":
        q("UPDATE users SET blocked=? WHERE id=?", 1 if ev.new_chat_member.status == "kicked" else 0, ev.chat.id)


async def awaiting(m: Message):
    return bool(get_meta(f"await:{m.from_user.id}")) and not (m.text or "").startswith("/")


@dp.message(Command("cancel"), admin)
async def cancel_cmd(m: Message):
    q("DELETE FROM meta WHERE k=?", f"await:{m.from_user.id}")
    await m.answer("Отменено")


@dp.message(F.text, admin, awaiting)
async def admin_input(m: Message, bot: Bot):
    key = f"await:{m.from_user.id}"
    mode = get_meta(key)
    if mode.startswith("set:"):
        try:
            v = apply_setting(mode[4:], m.text.strip())
        except (ValueError, AssertionError):
            return await m.answer("Не понял значение. Пришли число (для звёзд можно дробное, например 0.3) или /cancel.")
        q("DELETE FROM meta WHERE k=?", key)
        return await m.answer(f"Готово: {SETTINGS[mode[4:]][2]} = {v}", reply_markup=settings_kb())
    q("DELETE FROM meta WHERE k=?", key)
    if mode == "bc_text":
        set_meta("bc_text", m.text)
        return await m.answer("Текст рассылки обновлён.", reply_markup=panel_kb())
    if mode == "bc_once":
        asyncio.create_task(broadcast(bot, m.text, m.from_user.id))
        return await m.answer("Рассылка запущена, напишу, когда закончу.")


def user_card(uid):
    u = get_user(uid)
    if not u:
        return None, None
    hold = hold_count(uid)
    refs = q("SELECT COUNT(*) FROM users WHERE ref=?", uid).fetchone()[0]
    now = time.time()
    b = f"{u['bonus_count']}/{BONUS_NEED}"
    if u["bonus_ready"] and now < u["bonus_ready"] + BONUS_WINDOW:
        b += " (готов к получению)"
    partner = f"\n🤝 Партнёр: бонус {fmt(u['p_bonus'])}, стартовых {u['p_onboard']}, идут: {u['p_to']}" if u["is_partner"] else ""
    refunded = q("SELECT COUNT(*) FROM cl WHERE user_id=? AND status='refunded' AND onboarding=0", uid).fetchone()[0]
    burned = refunded * (REWARD + PENALTY) + u["bonus_burned"]
    ops = q("SELECT * FROM ledger WHERE user_id=? ORDER BY id DESC LIMIT 8", uid).fetchall()
    log = "\n".join(f"{'+' if o['delta'] >= 0 else ''}{fmt(o['delta'])} · {o['reason']} ({ts_fmt(o['ts'])})" for o in ops) or "нет"
    text = (f"👤 {u['name'] or '—'} (@{u['username'] or '—'}) · id {uid}\n"
            f"💰 Баланс: {fmt(u['balance'])} · ⏳ на проверке: {fmt(hold * REWARD)} ({hold})\n"
            f"🔥 Сгорело: {fmt(burned)} (отписок: {refunded}, не забранных бонусов: {fmt(u['bonus_burned'])})\n"
            f"✅ Заданий: {u['done']} (+{hold}) · старт: {u['onboard_done']}/{u['onboard_total']}\n"
            f"🤝 Пригласил: {refs} · заработано с друзей: {fmt(u['ref_earned'])} · пригласил его: {u['ref'] or '—'}\n"
            f"🔥 Бонус: {b}{partner}\n\n🧾 Последние операции:\n{log}")
    row = [Btn(text=t, callback_data=f"adm:a:{uid}:{v}") for t, v in (("−5", -5), ("−1", -1), ("+1", 1), ("+5", 5))]
    prof = f"https://t.me/{u['username']}" if u["username"] else f"tg://user?id={uid}"
    kb = Kb(inline_keyboard=[[Btn(text="👤 Открыть профиль", url=prof)], row,
                             [Btn(text="⬅️ К списку", callback_data="adm:u:0")]])
    return text, kb


@dp.callback_query(F.data.startswith("adm:"), admin)
async def adm_cb(c: CallbackQuery, bot: Bot):
    p = c.data.split(":")
    if p[1] == "home":
        await show(c, panel_text(), panel_kb())
    elif p[1] == "bf":
        set_meta("bc_freq", p[2])
        set_meta("bc_last", str(int(time.time())))
        await show(c, panel_text(), panel_kb())
    elif p[1] == "bn":
        asyncio.create_task(broadcast(bot, get_meta("bc_text", DEFAULT_BC), c.from_user.id))
        await c.answer("Рассылка запущена")
        return
    elif p[1] in ("bt", "bm"):
        set_meta(f"await:{c.from_user.id}", "bc_text" if p[1] == "bt" else "bc_once")
        await c.message.answer("Пришли текст " + ("для автоматической рассылки" if p[1] == "bt"
                                                  else "сообщения, оно уйдёт сразу всем") + " (или /cancel)")
    elif p[1] == "s":
        await show(c, SETTINGS_TEXT, settings_kb())
    elif p[1] == "rv":
        r = q("SELECT * FROM reviews WHERE status='pending' ORDER BY id LIMIT 1").fetchone()
        back = [Btn(text="🏠 Админка", callback_data="adm:home")]
        if not r:
            await show(c, "💬 Отзывов на модерации нет.", Kb(inline_keyboard=[back]))
        else:
            kb = rv_admin_kb(r["id"])
            kb.inline_keyboard.append(back)
            await show(c, rv_admin_text(r), kb)
    elif p[1] == "se":
        if len(p) < 3 or p[2] not in SETTINGS:
            return await c.answer()
        set_meta(f"await:{c.from_user.id}", "set:" + p[2])
        g, kind, label, e = SETTINGS[p[2]]
        hint = {"stars": "в звёздах, можно дробно (0.3)", "int": "целое число", "float": "число",
                "list": "числа через запятую, 5 мест (5,3,2,1,1)"}[kind]
        await c.message.answer(f"{e} {label}\nСейчас: {setting_text(p[2])}\nПришли новое значение ({hint}) или /cancel")
    elif p[1] == "eco":
        await c.message.answer(profit_text())
    elif p[1] == "u":
        page = int(p[2])
        rows = q("SELECT * FROM users ORDER BY done DESC, balance DESC, id LIMIT ? OFFSET ?", PAGE + 1, page * PAGE).fetchall()
        btns = [[Btn(text=f"{(r['name'] or r['id'])[:14]} · {fmt(r['balance'])} · {r['done']} зад.",
                     callback_data=f"adm:c:{r['id']}")] for r in rows[:PAGE]]
        nav = []
        if page:
            nav.append(Btn(text="⬅️", callback_data=f"adm:u:{page - 1}"))
        if len(rows) > PAGE:
            nav.append(Btn(text="➡️", callback_data=f"adm:u:{page + 1}"))
        await show(c, f"{HEAD}\n{LINE}\n👥 Пользователи (по числу заданий), стр. {page + 1}",
                   Kb(inline_keyboard=btns + ([nav] if nav else []) + [[Btn(text="🏠 Админка", callback_data="adm:home")]]))
    elif p[1] == "c":
        text, kb = user_card(int(p[2]))
        await show(c, text or "Не найден", kb)
    elif p[1] == "a":
        uid, v = int(p[2]), int(p[3])
        if get_user(uid):
            add_balance(uid, v * STAR, f"админ: быстрая правка {v:+d} ⭐")
        text, kb = user_card(uid)
        await show(c, text or "Не найден", kb)
    elif p[1] == "x":
        await send_export(bot, c.from_user.id)
    await c.answer()


async def send_export(bot, chat_id):
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["id", "имя", "username", "баланс", "заданий", "на проверке", "старт", "пригласил", "друзей", "с друзей", "создан"])
    for u in q("SELECT * FROM users ORDER BY id").fetchall():
        refs = q("SELECT COUNT(*) FROM users WHERE ref=?", u["id"]).fetchone()[0]
        w.writerow([u["id"], u["name"], u["username"], u["balance"] / STAR, u["done"], hold_count(u["id"]),
                    f"{u['onboard_done']}/{u['onboard_total']}", u["ref"] or "", refs, u["ref_earned"] / STAR,
                    ts_fmt(u["created"])])
    await bot.send_document(chat_id, BufferedInputFile(buf.getvalue().encode("utf-8-sig"), filename="users.csv"))


@dp.message(Command("export"), admin)
async def export_cmd(m: Message, bot: Bot):
    await send_export(bot, m.from_user.id)


def find_user(arg):
    arg = (arg or "").strip()
    if arg.lstrip("@").isdigit() and not arg.startswith("@"):
        return get_user(int(arg))
    return q("SELECT * FROM users WHERE lower(username)=lower(?)", arg.lstrip("@")).fetchone()


@dp.message(Command("user"), admin)
async def user_cmd(m: Message, command: CommandObject):
    u = find_user(command.args)
    text, kb = user_card(u["id"]) if u else ("Не найден. /user id или /user @ник", None)
    await m.answer(text, reply_markup=kb)


@dp.message(F.text.regexp(r"^(@\w{3,32}|\d{5,15})$"), admin)
async def search_text(m: Message):
    """Админ пишет ник или id: показываем профиль, баланс и сколько сгорело."""
    u = find_user(m.text)
    text, kb = user_card(u["id"]) if u else ("Не найден. Пришли @ник или id.", None)
    await m.answer(text, reply_markup=kb)


@dp.message(Command("payouts"), admin)
async def payouts_cmd(m: Message):
    rows = q("SELECT w.*, u.username, u.name FROM withdrawals w JOIN users u ON u.id=w.user_id WHERE w.status='pending' ORDER BY w.id").fetchall()
    text = "\n".join(f"№{w['id']} · {who_is({'username': w['username'], 'id': w['user_id']})} · {wd_label(w)}" for w in rows) or "Заявок нет"
    await m.answer(text + "\n\n/payout номер done: отправил · /payout номер cancel: отклонить и вернуть звёзды")


@dp.message(Command("payout"), admin)
async def payout_cmd(m: Message, command: CommandObject, bot: Bot):
    try:
        wid, act = (command.args or "").split()
        wid = int(wid)
        assert act in ("done", "cancel")
    except (ValueError, AssertionError):
        return await m.answer("/payout номер done|cancel")
    r = await finish_withdrawal(bot, wid, act == "done")
    await m.answer("Заявка не найдена или уже обработана" if r is None else ("Готово, человек уведомлён" if r == "sent" else "Отклонено, звёзды возвращены"))


@dp.message(Command("nfts"), admin)
async def nfts_cmd(m: Message):
    rows = q("SELECT * FROM nft WHERE status IN ('new','paid') ORDER BY id").fetchall()
    await m.answer("\n".join(f"#{n['id']} · {n['user_id']} · {n['status']} · "
                             f"{fmt(n['price']) if n['price'] else 'цена не задана'}\n{n['link']}" for n in rows)
                   or "Активных заявок на NFT нет")


@dp.message(Command("nft"), admin)
async def nft_cmd(m: Message, command: CommandObject, bot: Bot):
    a = (command.args or "").split(maxsplit=2)
    usage = ("/nft id цена_⭐: подтвердить цену и списать звёзды\n/nft id done: NFT отправлен\n"
             "/nft id no [причина]: отклонить (если уже списано, звёзды вернутся)")
    try:
        n = q("SELECT * FROM nft WHERE id=?", int(a[0])).fetchone()
        assert n and len(a) > 1
    except (ValueError, IndexError, AssertionError):
        return await m.answer("Заявка не найдена.\n" + usage)
    nid, uid, act, now = n["id"], n["user_id"], a[1].lower(), int(time.time())
    if act == "done":
        if n["status"] != "paid":
            return await m.answer("Сначала подтверди цену (заявка должна быть оплачена).")
        q("UPDATE nft SET status='done', updated=? WHERE id=?", now, nid)
        await notify(bot, uid, f"💎 Твой NFT по заявке #{nid} отправлен! Проверь профиль.")
        await post_payout(bot, f"✅ Выплата NFT №{nid}\n👤 {mask_name(get_user(uid))}\n💎 NFT")
        return await m.answer("Готово, юзер уведомлён.")
    if act == "no":
        if n["status"] not in ("new", "paid"):
            return await m.answer("Заявка уже закрыта.")
        why = a[2] if len(a) > 2 else ""
        with tx():
            q("UPDATE nft SET status='rejected', updated=? WHERE id=?", now, nid)
            if n["status"] == "paid":
                add_balance(uid, n["price"], f"возврат: NFT #{nid} отклонён")
        await notify(bot, uid, f"💎 Заявка на NFT #{nid} отклонена" + (f": {why}" if why else "") +
                     (". Звёзды вернулись на баланс." if n["status"] == "paid" else ". Звёзды не списывались."))
        return await m.answer("Отклонено.")
    try:
        price = int(round(float(act.replace(",", ".")) * STAR))
        assert price > 0
    except (ValueError, AssertionError):
        return await m.answer(usage)
    if n["status"] != "new":
        return await m.answer("Цена уже подтверждена или заявка закрыта.")
    ok = False
    with tx():
        if q("UPDATE users SET balance=balance-? WHERE id=? AND balance>=?", price, uid, price).rowcount:
            ok = True
            bal = get_user(uid)["balance"]
            q("INSERT INTO ledger(user_id,delta,reason,ts,bal) VALUES(?,?,?,?,?)", uid, -price, f"вывод NFT #{nid}", now, bal)
            q("UPDATE nft SET status='paid', price=?, updated=? WHERE id=?", price, now, nid)
    if not ok:
        return await m.answer(f"У юзера не хватает звёзд (баланс {fmt(get_user(uid)['balance'])}).")
    await notify(bot, uid, f"💎 Заявка на NFT #{nid} подтверждена. Списано {fmt(price)}.\n"
                           f"NFT отправим {NFT_TIME}, мы напишем, когда он будет у тебя.")
    await m.answer(f"Списано {fmt(price)}. Купи NFT, отправь человеку и нажми /nft {nid} done")


@dp.message(Command("give"), admin)
async def give_cmd(m: Message, command: CommandObject):
    try:
        uid, amount, *why = (command.args or "").split()
        uid, delta = int(uid), int(round(float(amount.replace(",", ".")) * STAR))
    except ValueError:
        return await m.answer("/give id ⭐ [причина]\nПример: /give 123456 5 компенсация. Минус списывает.")
    if not get_user(uid):
        return await m.answer("Пользователь не найден")
    add_balance(uid, delta, "админ: " + (" ".join(why) or "ручная правка"))
    await m.answer(f"Готово. Баланс {uid}: {fmt(get_user(uid)['balance'])}")


@dp.message(Command("partner"), admin)
async def partner_cmd(m: Message, command: CommandObject):
    a = (command.args or "").split()
    try:
        uid = int(a[0])
        if not get_user(uid):
            return await m.answer("Пользователь не найден")
        if a[1] == "off":
            q("UPDATE users SET is_partner=0 WHERE id=?", uid)
            return await m.answer("Партнёрский режим выключен (для новых приглашённых)")
        bonus, onboard = int(round(float(a[1].replace(",", ".")) * STAR)), int(a[2])
        to = a[3] if len(a) > 3 else "partner"
        assert to in ("partner", "user")
    except (ValueError, IndexError, AssertionError):
        return await m.answer("/partner id бонус_⭐ стартовых [partner|user]\nПример: /partner 123456 15 17\n"
                              "partner: награда за стартовые идёт партнёру, user: приглашённому.\n/partner id off: выключить")
    q("UPDATE users SET is_partner=1, p_bonus=?, p_onboard=?, p_to=? WHERE id=?", bonus, onboard, to, uid)
    pm = partner_margin(onboard, bonus, to == "partner")
    await m.answer(f"Партнёр {uid}: бонус {fmt(bonus)}, стартовых {onboard}, награда за них: {to}.\n"
                   "Действует для новых приглашённых по его ссылке.\n\n"
                   f"{'✅' if pm >= 0 else '⚠️ УБЫТОК'} Прибыль с одного приглашённого партнёром: {pm:+.2f} ₽ "
                   f"(по твоим цифрам доход/звезда/отписки, см. /xpanel)")


@dp.message(Command("gate"), admin)
async def gate_cmd(m: Message):
    new = "on" if get_meta("admin_gate", "off") == "off" else "off"
    set_meta("admin_gate", new)
    register(m.from_user.id, m.from_user.first_name, m.from_user.username)
    if new == "on":   # пройти путь нового юзера заново
        q("UPDATE users SET verified=0, onboard_done=0 WHERE id=?", m.from_user.id)
    await m.answer("Теперь ты проходишь проверки как обычный юзер (капча, канал, стартовые)." if new == "on"
                   else "Проверки для админа выключены.")


@dp.message(Command("addtask"), admin)
async def addtask(m: Message, command: CommandObject):
    try:
        chat, url, slots = (command.args or "").split()
        tid = q("INSERT INTO tasks(chat, url, slots) VALUES(?,?,?)", chat, url, int(slots)).lastrowid
        await m.answer(f"Задание #{tid} добавлено")
    except ValueError:
        await m.answer("/addtask @channel https://t.me/channel 100")


@dp.message(Command("deltask"), admin)
async def deltask(m: Message, command: CommandObject):
    q("UPDATE tasks SET active=0 WHERE id=?", command.args)
    await m.answer("Отключено")


@dp.message(Command("topup"), admin)
async def topup(m: Message, command: CommandObject):
    a = command.args or ""
    if not a.isdecimal() or int(a) < 1:
        return await m.answer("/topup 100")
    await m.answer_invoice(title="Пополнение бота", description="Звёзды на подарки", payload="topup",
                           currency="XTR", prices=[LabeledPrice(label="Stars", amount=int(a))])


@dp.pre_checkout_query()
async def pre_checkout(p: PreCheckoutQuery):
    await p.answer(ok=p.from_user.id in ADMINS, error_message="Оплата недоступна")


@dp.message(Command("stats"), admin)
async def stats(m: Message, bot: Bot):
    stars = (await bot.get_my_star_balance()).amount
    await m.answer(panel_text() + f"\n\n⭐ На балансе бота: {stars}")


@dp.message(Command("mgram_test"), admin)
async def mg_test(m: Message):
    """Проверка подключения MGram: показывает, что реально отвечает сервис."""
    if not MG_KEY:
        return await m.answer("❌ MGRAM_API_KEY не задан на хостинге.")
    data = await mg_call("/tasks", tg_payload(m.from_user))
    if data is None:
        return await m.answer(f"❌ MGram не ответил или отказал.\nОшибка: {MG_ERR or 'нет данных'}\n"
                              "Проверь ключ (@mgram → API access) и статус бота «Активен».")
    tasks = data.get("tasks") or []
    text = f"✅ MGram отвечает. skip={data.get('skip')} · status={data.get('status')} · заданий: {len(tasks)}"
    for t in tasks[:3]:
        text += f"\n• {t.get('type')} · {t.get('title') or t.get('button_text')} · {t.get('link')}"
    if data.get("skip"):
        text += "\n\nskip=true: заданий для тебя сейчас нет (все выполнены, нет рекламодателей или тест уже проходил)."
    await m.answer(text)


@dp.message(Command("mgram_webhook"), admin)
async def mg_webhook_cmd(m: Message):
    if not (MG_KEY and PUBLIC_URL):
        return await m.answer("Нужны MGRAM_API_KEY и PUBLIC_URL (адрес бота на хостинге, https://...).")
    d = await mg_call("/tasks/webhook", {"url": PUBLIC_URL + "/mgram/webhook"})
    if d and d.get("secret"):
        set_meta("mg_secret", str(d["secret"]))
        return await m.answer("Webhook MGram включён, секрет сохранён.")
    await m.answer(f"Ответ MGram: {str(d)[:300]}\nЕсли секрета нет, скопируй его в @mgram и задай MGRAM_WEBHOOK_SECRET.")


# ======================= WEBHOOK'И =======================
async def db_hook(request):
    raw = await request.read()
    sign = "sha256=" + hmac.new((DB_SECRET or "").encode(), raw, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(request.headers.get("X-DarkBoost-Signature", "").encode(), sign.encode()):
        return web.Response(status=403)
    e = json.loads(raw)
    if e.get("event") == "subscription":
        q("INSERT OR REPLACE INTO links VALUES(?,?,?)", e["session_id"], e["user_id"], e["offer_link"])
    elif e.get("event") == "unsubscription":
        for r in q("SELECT session_id FROM links WHERE user_id=? AND link=?", e["user_id"], e["offer_link"]).fetchall():
            await penalize_notify(e["user_id"], f"db:{r['session_id']}")
    return web.json_response({"ok": True})


async def mg_hook(request):
    raw = await request.read()
    secret = MG_SECRET or get_meta("mg_secret") or ""
    ts = request.headers.get("X-MGRAM-Timestamp", "")
    sign = "sha256=" + hmac.new(secret.encode(), ts.encode() + b"." + raw, hashlib.sha256).hexdigest()
    if not secret or not hmac.compare_digest(request.headers.get("X-MGRAM-Signature", "").encode(), sign.encode()):
        return web.Response(status=401)
    if not ts.isdigit() or abs(time.time() - int(ts)) > 300:
        return web.Response(status=401)
    e = json.loads(raw)
    if e.get("event") == "task.refunded" and e.get("task"):
        await penalize_notify(int(e["user_id"]), f"mg:{e['task'].get('id')}")
    return web.json_response({"ok": True})


# ======================= ЗАПУСК =======================
@dp.message(F.text)
async def fallback(m: Message):
    await screen(m, "Выбери действие в меню внизу 👇", reply_kb=menu_kb(m.from_user.id))


async def main():
    global BOT_REF
    logging.basicConfig(level=logging.INFO)
    bot = BOT_REF = Bot(TOKEN)
    if release_holds():
        logging.info("удержания сняты, звёзды переведены на баланс")
    jobs = [asyncio.create_task(checker(bot)), asyncio.create_task(scheduler(bot))]
    if DB_SECRET or MG_KEY:
        app = web.Application()
        app.router.add_post("/darkboost/webhook", db_hook)
        app.router.add_post("/mgram/webhook", mg_hook)
        runner = web.AppRunner(app)
        await runner.setup()
        await web.TCPSite(runner, port=PORT).start()
    try:
        await dp.start_polling(bot, allowed_updates=dp.resolve_used_update_types())
    finally:
        for j in jobs:
            j.cancel()


if __name__ == "__main__":
    asyncio.run(main())
