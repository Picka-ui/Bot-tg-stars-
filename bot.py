"""Kot Free Stars: бот заданий со звёздами (MGram + DarkBoost)."""
import asyncio, contextlib, csv, hashlib, hmac, io, json, logging, os, random, sqlite3, string, time
from urllib.parse import quote

from aiohttp import ClientSession, ClientTimeout, web
from aiogram import BaseMiddleware, Bot, Dispatcher, F
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest, TelegramForbiddenError
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.types import (BufferedInputFile, CallbackQuery, InlineKeyboardButton as Btn,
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
WITHDRAW_HOURS = int(os.getenv("WITHDRAW_DELAY_HOURS", "24"))   # подарок приходит через N часов после заявки
HOLD_DAYS = int(os.getenv("HOLD_DAYS", "3"))   # через сколько дней начислять (проверка отписки)

# Все суммы в сотых долях звезды: 40 = 0.4 ⭐
STAR = 100
REWARD = 40                  # за задание
PENALTY = 20                 # штраф сверху при отписке (вместе с наградой: 0.6 ⭐)
ONBOARD = 3                  # стартовые задания без награды
REF_PCT = 5                  # % от заработка друга
REF_BONUS = 10 * STAR        # бонус за друга
REF_NEED = 5                 # заданий друга после стартовых
BONUS_NEED = 13              # заданий для бонуса дня
BONUS_STARS = 10 * STAR      # размер бонуса дня
BONUS_WINDOW = 12 * 3600     # сколько можно забрать
BONUS_COOLDOWN = 24 * 3600   # откат бонуса
MIN_WITHDRAW = 15 * STAR     # минимум вывода
PREMIUM = {3: 1000, 6: 1500, 12: 2500}   # Telegram Premium: месяцев -> цена в звёздах (задано Telegram)
HOLD = HOLD_DAYS * 86400
HOLD_TXT = f"через {HOLD_DAYS} дн." if HOLD_DAYS else "через несколько минут"
GUIDE_VER = 2

HEAD = "🐱 Kot Free Stars"
LINE = "━━━━━━━━━━━━━━"

# ======================= БАЗА =======================
db = sqlite3.connect(os.path.join(os.getenv("DATA_DIR", "."), "bot.db"), isolation_level=None)
db.row_factory = sqlite3.Row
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
""")
USER_COLS = [
    ("verified", "INTEGER DEFAULT 0"), ("guide_ver", "INTEGER DEFAULT 0"), ("name", "TEXT DEFAULT ''"),
    ("username", "TEXT DEFAULT ''"), ("code", "TEXT"), ("created", "INTEGER DEFAULT 0"),
    ("onboard_total", f"INTEGER DEFAULT {ONBOARD}"), ("onboard_done", "INTEGER DEFAULT 0"),
    ("onboard_to", "INTEGER DEFAULT 0"), ("ref_bonus_amt", f"INTEGER DEFAULT {REF_BONUS}"),
    ("ref_need", f"INTEGER DEFAULT {REF_NEED}"), ("ref_bonus_paid", "INTEGER DEFAULT 0"),
    ("ref_earned", "INTEGER DEFAULT 0"), ("is_partner", "INTEGER DEFAULT 0"), ("p_bonus", "INTEGER DEFAULT 0"),
    ("p_onboard", "INTEGER DEFAULT 0"), ("p_to", "TEXT DEFAULT 'partner'"), ("bonus_count", "INTEGER DEFAULT 0"),
    ("bonus_ready", "INTEGER DEFAULT 0"), ("bonus_next", "INTEGER DEFAULT 0"), ("bonus_burned", "INTEGER DEFAULT 0"),
]
have = {r["name"] for r in db.execute("PRAGMA table_info(users)")}
for name, ddl in USER_COLS:
    if name not in have:
        db.execute(f"ALTER TABLE users ADD COLUMN {name} {ddl}")
if "due" not in {r["name"] for r in db.execute("PRAGMA table_info(withdrawals)")}:
    db.execute("ALTER TABLE withdrawals ADD COLUMN due INTEGER DEFAULT 0")


def gen_code():
    while True:
        c = "".join(random.choices(string.ascii_lowercase + string.digits, k=7))
        if not db.execute("SELECT 1 FROM users WHERE code=?", (c,)).fetchone():
            return c


def migrate():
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


def fmt(v):
    s = f"{v / STAR:.2f}".rstrip("0").rstrip(".")
    return f"{s} ⭐"


def dur(sec):
    sec = max(int(sec), 0)
    h, m = sec // 3600, sec % 3600 // 60
    return f"{h} ч {m} мин" if h else f"{m} мин"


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
    total, to, bonus, need = ONBOARD, 0, REF_BONUS, REF_NEED
    if ref:
        p = get_user(ref)
        if p["is_partner"]:
            total = p["p_onboard"] or ONBOARD
            bonus = p["p_bonus"] or REF_BONUS
            to = ref if p["p_to"] == "partner" else 0
    q("""INSERT INTO users(id,name,username,ref,code,onboard_total,onboard_to,ref_bonus_amt,ref_need,created)
         VALUES(?,?,?,?,?,?,?,?,?,?)""", uid, first_name or "", username or "", ref, gen_code(), total, to, bonus, need,
      int(time.time()))
    return get_user(uid)


def is_verified(uid):
    u = get_user(uid)
    return bool(u and u["verified"])


def hold_count(uid):
    return q("SELECT COUNT(*) FROM cl WHERE user_id=? AND status='hold' AND onboarding=0", uid).fetchone()[0]


# ======================= ИНТЕРФЕЙС =======================
BTN_EARN, BTN_WALLET, BTN_BONUS = "⭐ Заработать звёзды", "💰 Кошелёк", "🔥 Бонус дня"
BTN_FRIENDS, BTN_GIFT, BTN_GUIDE = "🤝 Друзья", "🎁 Вывод подарком", "📖 Инструкция"
BTN_SUPPORT, BTN_ADMIN = "🛟 Поддержка", "🛠 Админка"


def menu_kb(uid):
    rows = [[KeyboardButton(text=BTN_EARN)],
            [KeyboardButton(text=BTN_WALLET), KeyboardButton(text=BTN_BONUS)],
            [KeyboardButton(text=BTN_FRIENDS), KeyboardButton(text=BTN_GIFT)],
            [KeyboardButton(text=BTN_GUIDE), KeyboardButton(text=BTN_SUPPORT)]]
    if uid in ADMINS:
        rows.append([KeyboardButton(text=BTN_ADMIN)])
    return ReplyKeyboardMarkup(keyboard=rows, resize_keyboard=True, is_persistent=True)


WELCOME = (f"{HEAD}\n{LINE}\n"
           f"⭐ Подписывайся на каналы и запускай ботов: {fmt(REWARD)} за задание.\n"
           f"🔥 Бонус {fmt(BONUS_STARS)} за {BONUS_NEED} заданий.\n"
           f"🤝 {fmt(REF_BONUS)} за друга + {REF_PCT}% от его заработка.\n"
           f"🎁 Звёзды выводятся подарками.\n\nВыбирай действие в меню внизу 👇")

GUIDE = (f"📌 {HEAD}: как это работает\n{LINE}\n"
         f"1️⃣ Сначала {ONBOARD} стартовых задания. За них звёзды не начисляются, это вход в бота.\n"
         f"2️⃣ Дальше «{BTN_EARN}»: открой задание, подпишись на канал или запусти бота, вернись и нажми «✅ Проверить».\n"
         f"3️⃣ За каждое задание {fmt(REWARD)}. Награда приходит {HOLD_TXT}, если ты не отписался.\n"
         f"4️⃣ Отписался: награда сгорает и штраф {fmt(PENALTY)} сверху (всего {fmt(REWARD + PENALTY)}).\n"
         f"5️⃣ «{BTN_BONUS}»: {BONUS_NEED} заданий = {fmt(BONUS_STARS)}. Забрать нужно за 12 часов, получить можно раз в сутки.\n"
         f"6️⃣ «{BTN_FRIENDS}»: {fmt(REF_BONUS)} за друга после стартовых и {REF_NEED} заданий, плюс {REF_PCT}% от его заработка.\n"
         f"7️⃣ Вывод подарком от {fmt(MIN_WITHDRAW)}.\n\n"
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
    """Новый экран: удаляем нажатие юзера и предыдущий экран бота, чтобы чат был чистым."""
    uid = m.from_user.id
    try:
        await m.delete()
    except TelegramAPIError:
        pass
    old = q("SELECT msg_id FROM screens WHERE user_id=?", uid).fetchone()
    if old:
        try:
            await m.bot.delete_message(uid, old[0])
        except TelegramAPIError:
            pass
    sent = await m.answer(text, reply_markup=kb if kb is not None else reply_kb)
    q("INSERT OR REPLACE INTO screens VALUES(?,?)", uid, sent.message_id)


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
    msg = await bot.send_message(uid, GUIDE, reply_markup=kb)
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
        await t.answer(WELCOME, reply_markup=menu_kb(uid))
    else:
        await show(t, f"{HEAD}\n{LINE}\n🎉 Доступ открыт!")
        await t.message.answer(WELCOME, reply_markup=menu_kb(uid))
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


async def mg_call(path, payload):
    try:
        j = await http_post("https://api.mgram.biz" + path, payload, {"Authorization": f"Bearer {MG_KEY}"})
    except Exception:
        logging.exception("mgram %s", path)
        return None
    logging.info("mgram %s -> %s", path, j)
    if not isinstance(j, dict) or j.get("ok") is False:
        return None
    d = j.get("data", j)
    return d if isinstance(d, dict) else None


def mg_done(t):
    return (str(t.get("status", "")).lower() in MG_DONE or t.get("done") is True or t.get("completed") is True)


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
    for t in (data or {}).get("tasks") or []:
        tkey = f"mg:{t.get('id')}"
        if mg_done(t) or claimed(uid, tkey) or not t.get("link"):
            continue
        return {"tkey": tkey, "title": t.get("title") or t.get("button_text") or "Спонсор", "link": t["link"],
                "button": t.get("button_text")}
    return None


async def mg_check(tgu, bot, tkey):
    tid = int(tkey.split(":")[1])
    data = await mg_call("/tasks/check", {"user_id": tgu.id, "task_ids": [tid]})
    if data is None:
        return None
    for t in data.get("tasks") or []:
        if t.get("id") == tid:
            return mg_done(t)
    return str(data.get("status", "")).lower() == "completed"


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
async def send_task(t, avoid=None):
    uid = t.from_user.id
    u = get_user(uid)
    onb = u["onboard_done"] < u["onboard_total"]
    head = f"{HEAD}\n{LINE}\n"
    if onb:
        head += (f"🚀 Стартовые задания: {u['onboard_done'] + 1} из {u['onboard_total']}\n"
                 f"За них звёзды не начисляются: это вход в бота.\n\n")
    o = await next_offer(uid, t.from_user, t.bot)
    if not o:
        kb = Kb(inline_keyboard=[[Btn(text="🔄 Обновить", callback_data="tasks")]])
        await show(t, head + "😿 Заданий пока нет, загляни чуть позже.", kb)
        return None
    reward = "" if onb else f"💰 Награда: {fmt(REWARD)} · придёт {HOLD_TXT}\n"
    text = (head + f"📌 {o['title']}\n{reward}\n"
            "1️⃣ Нажми кнопку задания: подпишись или запусти бота\n"
            "2️⃣ Подожди пару секунд и нажми «Следующее задание»\n\n"
            "Выполненное засчитается само, невыполненное пропустится.")
    kb = Kb(inline_keyboard=[[Btn(text=o.get("button") or "🔗 Выполнить", url=o["link"])],
                             [Btn(text="➡️ Следующее задание", callback_data=f"tk:n:{o['tkey']}")]])
    await show(t, text, kb)
    return "same" if avoid == o["tkey"] else None


@dp.callback_query(F.data == "tasks")
async def tasks_cb(c: CallbackQuery):
    await send_task(c)
    await c.answer()


# ---- бонус дня ----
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
    """Задание подтверждено провайдером. Возвращает (onboarding, finished_onboarding, bonus_unlocked) или None."""
    u = get_user(uid)
    onb = u["onboard_done"] < u["onboard_total"]
    now = int(time.time())
    with tx():
        if not q("INSERT OR IGNORE INTO cl(user_id,tkey,status,due,onboarding,created) VALUES(?,?,'hold',?,?,?)",
                 uid, tkey, now + HOLD, int(onb), now).rowcount:
            return None
        if onb:
            q("UPDATE users SET onboard_done=onboard_done+1 WHERE id=?", uid)
            return True, u["onboard_done"] + 1 >= u["onboard_total"], False
        return False, False, bonus_on_task(uid)


@dp.callback_query(F.data.startswith("tk:"))
async def tk(c: CallbackQuery):
    """«Следующее задание»: если задание выполнено, засчитываем, иначе пропускаем. Дальше показываем новое."""
    _, act, tkey = c.data.split(":", 2)
    uid, prov = c.from_user.id, tkey.split(":")[0]
    if claimed(uid, tkey):          # старое сообщение или двойное нажатие
        await c.answer()
        return await send_task(c)
    if act == "s":
        return await do_skip(c, tkey)
    res = await CHECKERS[prov](c.from_user, c.bot, tkey) if prov in CHECKERS else False
    if res is None:
        return await c.answer("Сервис не отвечает, попробуй чуть позже", show_alert=True)
    if not res:
        return await do_skip(c, tkey, "Задание не выполнено, показываю следующее")
    r = register_completion(uid, tkey)
    if r is None:
        await c.answer()
        return await send_task(c)
    onb, finished, unlocked = r
    if unlocked:
        await c.answer(f"🎉 Бонус дня открыт! Забери {fmt(BONUS_STARS)} в «{BTN_BONUS}» в течение 12 часов.",
                       show_alert=True)
    elif onb:
        await c.answer("Стартовое задание выполнено ✅")
    else:
        await c.answer(f"Выполнено ✅ Награда придёт {HOLD_TXT}")
    if finished:
        return await advance(c)
    await send_task(c)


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
            if not u["ref_bonus_paid"] and u["done"] + 1 >= u["ref_need"]:
                add_balance(u["ref"], u["ref_bonus_amt"], f"бонус за друга {uid}")
                q("UPDATE users SET ref_bonus_paid=1, ref_earned=ref_earned+? WHERE id=?", u["ref_bonus_amt"], u["ref"])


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
                return mg_done(t)
    return None   # DarkBoost: отписки приходят webhook'ом


async def checker(bot):
    while True:
        for r in q("SELECT user_id, tkey FROM cl WHERE status='hold' AND due<=?", int(time.time())).fetchall():
            try:
                if await still_ok(bot, r["user_id"], r["tkey"]) is False:
                    await penalize_notify(r["user_id"], r["tkey"])
                else:
                    credit(r["user_id"], r["tkey"])
            except Exception:
                logging.exception("check %s", dict(r))
            await asyncio.sleep(0.05)
        await process_withdrawals(bot)
        await asyncio.sleep(60)


# ======================= МЕНЮ =======================
@dp.message(F.text == BTN_EARN)
async def earn(m: Message):
    await send_task(m)


@dp.message(F.text == BTN_WALLET)
async def wallet(m: Message):
    u = get_user(m.from_user.id)
    hold = hold_count(u["id"])
    left = BONUS_NEED - u["bonus_count"]
    queue = "".join(f"\n🎁 В очереди на вывод: {wd_label(w)} (через {dur(w['due'] - time.time())})"
                    for w in q("SELECT stars, due, gift_id FROM withdrawals WHERE user_id=? AND status='pending' ORDER BY due",
                               u["id"]).fetchall())
    await show(m, f"{HEAD}\n{LINE}\n💰 Кошелёк\n\n"
                  f"💰 Баланс: {fmt(u['balance'])}\n"
                  f"⏳ На проверке: {fmt(hold * REWARD)} ({hold} зад.), придёт {HOLD_TXT}\n"
                  f"✅ Выполнено заданий: {u['done'] + hold}\n"
                  f"🔥 До бонуса дня: ещё {max(left, 0)} зад.{queue}\n\n"
                  f"🎁 Вывод подарком от {fmt(MIN_WITHDRAW)}, приходит через {WITHDRAW_HOURS} ч")


@dp.message(F.text == BTN_BONUS)
async def bonus(m: Message):
    uid = m.from_user.id
    bonus_refresh(uid)
    u, now = get_user(uid), time.time()
    head = f"{HEAD}\n{LINE}\n🔥 Бонус дня\n\n"
    if u["bonus_ready"]:
        left = u["bonus_ready"] + BONUS_WINDOW - now
        kb = Kb(inline_keyboard=[[Btn(text=f"🎁 Забрать {fmt(BONUS_STARS)}", callback_data="bonus:claim")]])
        return await show(m, head + f"🎉 Бонус {fmt(BONUS_STARS)} готов!\nЗабери за {dur(left)}, потом он сгорит.", kb)
    cd = ""
    if u["bonus_next"] > now:
        cd = f"\n⏳ Откат: следующий бонус можно получить через {dur(u['bonus_next'] - now)}."
    await show(m, head + f"Выполни {BONUS_NEED} заданий и получи {fmt(BONUS_STARS)}.\n"
                         f"Прогресс: {min(u['bonus_count'], BONUS_NEED)}/{BONUS_NEED}{cd}\n\n"
                         f"Бонус можно получить раз в сутки и забрать за 12 часов.")


@dp.callback_query(F.data == "bonus:claim")
async def bonus_claim(c: CallbackQuery):
    uid = c.from_user.id
    bonus_refresh(uid)
    with tx():
        if not get_user(uid)["bonus_ready"]:
            ok = False
        else:
            q("UPDATE users SET bonus_ready=0 WHERE id=?", uid)
            add_balance(uid, BONUS_STARS, "бонус дня")
            ok = True
    if not ok:
        await show(c, f"{HEAD}\n{LINE}\n🔥 Бонус уже забран или сгорел.")
        return await c.answer()
    await show(c, f"{HEAD}\n{LINE}\n🎉 Бонус {fmt(BONUS_STARS)} зачислен на баланс!")
    await c.answer("Бонус получен ✅")


def share_text():
    return (f"🐱 Kot Free Stars: зарабатывай звёзды ⭐ за простые задания!\n\n"
            f"🎁 За друга {fmt(REF_BONUS)} после подписки на спонсоров и выполнения {REF_NEED} заданий\n"
            f"💸 И ещё {REF_PCT}% от его заработка\n\nЗаходи по моей ссылке 👇")


def friend_line(r):
    nick = f"@{r['username']}" if r["username"] else (r["name"] or "Друг")
    hold = hold_count(r["id"])
    total = r["onboard_total"] + r["ref_need"]
    tasks = r["done"] + hold
    got = min(r["onboard_done"], r["onboard_total"]) + min(tasks, r["ref_need"])
    if r["onboard_done"] < r["onboard_total"]:
        stage_ = f"стартовое {r['onboard_done']}/{r['onboard_total']}"
    elif tasks >= r["ref_need"]:
        stage_ = f"✅ прошёл, заданий: {tasks}"
    else:
        stage_ = f"задание {tasks}/{r['ref_need']}"
    return f"• {nick}: {stage_} · {int(got * 100 / total)}%"


@dp.message(F.text == BTN_FRIENDS)
async def friends(m: Message):
    u = get_user(m.from_user.id)
    link = f"https://t.me/{BOT_USERNAME}?start=r{u['code']}"
    refs = q("SELECT * FROM users WHERE ref=? ORDER BY created DESC", u["id"]).fetchall()
    text = (f"{HEAD}\n{LINE}\n🤝 Друзья\n\n"
            f"🎁 {fmt(REF_BONUS)} за друга после подписки на спонсоров и выполнения {REF_NEED} заданий\n"
            f"💸 {REF_PCT}% от заработка каждого друга\n\n"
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
    await show(m, GUIDE)


@dp.message(F.text == BTN_SUPPORT)
async def support(m: Message):
    await show(m, f"{HEAD}\n{LINE}\n🛟 Поддержка\n\nЕсли что-то не работает или не пришли звёзды, пиши: @{SUPPORT}",
               Kb(inline_keyboard=[[Btn(text="🛟 Написать в поддержку", url=f"https://t.me/{SUPPORT}")]]))


# ---- вывод подарками ----
@dp.message(F.text == BTN_GIFT)
async def gifts(m: Message, bot: Bot):
    bal = get_user(m.from_user.id)["balance"]
    if bal < MIN_WITHDRAW:
        return await show(m, f"{HEAD}\n{LINE}\n🎁 Вывод от {fmt(MIN_WITHDRAW)}, у тебя {fmt(bal)}.")
    items = [g for g in (await bot.get_available_gifts()).gifts
             if g.remaining_count != 0 and g.star_count * STAR >= MIN_WITHDRAW]
    items.sort(key=lambda g: g.star_count)
    rows = [[Btn(text=f"{g.sticker.emoji or '🎁'} {g.star_count} ⭐", callback_data=f"buy:{g.id}")] for g in items[:20]]
    rows += [[Btn(text=f"💎 Premium на {mo} мес · {price} ⭐", callback_data=f"buy:prem:{mo}")]
             for mo, price in PREMIUM.items() if bal >= price * STAR]
    await show(m, f"{HEAD}\n{LINE}\n🎁 Выбери подарок. Баланс: {fmt(bal)}\nПодарок приходит через {WITHDRAW_HOURS} ч после заявки.\n💎 Premium появляется, когда хватает звёзд.",
               Kb(inline_keyboard=rows))


@dp.callback_query(F.data.startswith("buy:"))
async def buy(c: CallbackQuery, bot: Bot):
    uid, gid = c.from_user.id, c.data[4:]
    if gid.startswith("prem:"):
        stars = PREMIUM.get(int(gid.split(":")[1]) if gid.split(":")[1].isdigit() else 0)
        if not stars:
            return await c.answer("Такого варианта нет", show_alert=True)
        label = f"Premium на {gid.split(':')[1]} мес"
    else:
        gift = next((g for g in (await bot.get_available_gifts()).gifts if g.id == gid), None)
        if not gift or gift.star_count * STAR < MIN_WITHDRAW:
            return await c.answer("Подарок больше недоступен", show_alert=True)
        stars, label = gift.star_count, f"подарок за {gift.star_count} ⭐"
    cost, now = stars * STAR, int(time.time())
    with tx():   # резервируем звёзды сразу: двойной клик не даст два подарка
        if not q("UPDATE users SET balance=balance-? WHERE id=? AND balance>=?", cost, uid, cost).rowcount:
            return await c.answer("Не хватает звёзд", show_alert=True)
        q("INSERT INTO ledger(user_id,delta,reason,ts,bal) VALUES(?,?,?,?,(SELECT balance FROM users WHERE id=?))",
          uid, -cost, f"заявка на вывод: {label}", now, uid)
        q("INSERT INTO withdrawals(user_id, gift_id, stars, status, created, due) VALUES(?,?,?,'pending',?,?)",
          uid, gid, stars, now, now + WITHDRAW_HOURS * 3600)
    await show(c, f"{HEAD}\n{LINE}\n🎁 Заявка принята: {label}\n"
                  f"Придёт в течение {WITHDRAW_HOURS} ч. Звёзды уже зарезервированы.")
    await c.answer("Заявка принята ✅")


def wd_label(w):
    if w["gift_id"].startswith("prem:"):
        return f"Premium на {w['gift_id'].split(':')[1]} мес"
    return f"подарок за {w['stars']} ⭐"


async def pay_withdrawal(bot, wid):
    """Отправляет подарок по заявке. Возвращает sent | failed | check | None."""
    if not q("UPDATE withdrawals SET status='sending' WHERE id=? AND status='pending'", wid).rowcount:
        return None
    w = q("SELECT * FROM withdrawals WHERE id=?", wid).fetchone()
    uid = w["user_id"]
    try:
        if w["gift_id"].startswith("prem:"):
            await bot.gift_premium_subscription(user_id=uid, month_count=int(w["gift_id"].split(":")[1]),
                                                star_count=w["stars"])
        else:
            await bot.send_gift(gift_id=w["gift_id"], user_id=uid)
    except (TelegramBadRequest, TelegramForbiddenError) as e:
        with tx():
            q("UPDATE withdrawals SET status='failed' WHERE id=?", wid)
            add_balance(uid, w["stars"] * STAR, f"возврат: вывод #{wid} не прошёл")
        for chat, text in ((uid, f"Не получилось отправить ({wd_label(w)}), звёзды вернул на баланс. Попробуй вывести ещё раз."),
                           (ADMIN, f"Вывод #{wid} не прошёл: {e.message}")):
            with contextlib.suppress(TelegramAPIError):
                await bot.send_message(chat, text)
        return "failed"
    except Exception:
        logging.exception("gift %s", wid)   # неизвестно, ушёл ли подарок: автоматически не возвращаем
        q("UPDATE withdrawals SET status='check' WHERE id=?", wid)
        with contextlib.suppress(TelegramAPIError):
            await bot.send_message(ADMIN, f"Проверь вывод #{wid}, юзер {uid}, {w['stars']} ⭐ (статус check)")
        return "check"
    q("UPDATE withdrawals SET status='sent' WHERE id=?", wid)
    with contextlib.suppress(TelegramAPIError):
        await bot.send_message(uid, f"🎁 Готово: {wd_label(w)} отправлен! Проверь профиль.")
    return "sent"


async def process_withdrawals(bot):
    for w in q("SELECT id FROM withdrawals WHERE status='pending' AND due<=?", int(time.time())).fetchall():
        try:
            await pay_withdrawal(bot, w["id"])
        except Exception:
            logging.exception("withdrawal %s", w["id"])


# ======================= АДМИНКА =======================
admin = F.from_user.id.in_(ADMINS)
PAGE = 8


def ts_fmt(ts):
    return time.strftime("%d.%m %H:%M", time.gmtime(ts))


def admin_home_text():
    n, bal = q("SELECT COUNT(*), COALESCE(SUM(balance),0) FROM users").fetchone()
    hold = q("SELECT COUNT(*) FROM cl WHERE status='hold' AND onboarding=0").fetchone()[0]
    paid = q("SELECT COUNT(*) FROM cl WHERE status='paid'").fetchone()[0]
    gifts_ = q("SELECT COALESCE(SUM(stars),0) FROM withdrawals WHERE status='sent'").fetchone()[0]
    wait_n, wait_s = q("SELECT COUNT(*), COALESCE(SUM(stars),0) FROM withdrawals WHERE status='pending'").fetchone()
    new = q("SELECT COUNT(*) FROM users WHERE created>?", int(time.time()) - 86400).fetchone()[0]
    return (f"{HEAD} · Админка (время UTC)\n{LINE}\n👥 Пользователей: {n} (за сутки +{new})\n"
            f"💰 Долг пользователям: {fmt(bal)}\n⏳ Заданий на проверке: {hold}\n✅ Начислено заданий: {paid}\n"
            f"🎁 Выведено подарками: {gifts_} ⭐ · в очереди: {wait_n} ({wait_s} ⭐)\n\nКоманды: /user id|@ник (или просто пришли ник) · /give · /partner · /payouts · /export · /gate")


ADMIN_HOME_KB = Kb(inline_keyboard=[[Btn(text="👥 Пользователи", callback_data="adm:u:0")],
                                    [Btn(text="📄 Выгрузка CSV", callback_data="adm:x")]])


@dp.message(F.text == BTN_ADMIN, admin)
@dp.message(Command("admin"), admin)
async def admin_panel(m: Message):
    await show(m, admin_home_text(), ADMIN_HOME_KB)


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
        await show(c, admin_home_text(), ADMIN_HOME_KB)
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
    rows = q("SELECT * FROM withdrawals WHERE status IN ('pending','check') ORDER BY due").fetchall()
    text = "\n".join(f"#{w['id']} · {w['user_id']} · {w['stars']} ⭐ · {w['status']} · через {dur(w['due'] - time.time())}"
                     for w in rows) or "Заявок нет"
    await m.answer(text + "\n\n/payout id now: отправить сейчас · /payout id cancel: отменить и вернуть звёзды")


@dp.message(Command("payout"), admin)
async def payout_cmd(m: Message, command: CommandObject, bot: Bot):
    try:
        wid, act = (command.args or "").split()
        wid = int(wid)
        assert act in ("now", "cancel")
    except (ValueError, AssertionError):
        return await m.answer("/payout id now|cancel")
    w = q("SELECT * FROM withdrawals WHERE id=? AND status IN ('pending','check')", wid).fetchone()
    if not w:
        return await m.answer("Заявка не найдена или уже обработана")
    if act == "cancel":
        with tx():
            q("UPDATE withdrawals SET status='cancelled' WHERE id=?", wid)
            add_balance(w["user_id"], w["stars"] * STAR, f"отмена вывода #{wid}")
        return await m.answer("Отменено, звёзды возвращены")
    q("UPDATE withdrawals SET status='pending' WHERE id=?", wid)
    await m.answer(f"Результат: {await pay_withdrawal(bot, wid)}")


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
    await m.answer(f"Партнёр {uid}: бонус {fmt(bonus)}, стартовых {onboard}, награда за них: {to}.\n"
                   "Действует для новых приглашённых по его ссылке.")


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
    await m.answer(admin_home_text() + f"\n\n⭐ На балансе бота: {stars}")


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
    job = asyncio.create_task(checker(bot))
    if DB_SECRET or MG_KEY:
        app = web.Application()
        app.router.add_post("/darkboost/webhook", db_hook)
        app.router.add_post("/mgram/webhook", mg_hook)
        runner = web.AppRunner(app)
        await runner.setup()
        await web.TCPSite(runner, port=PORT).start()
    try:
        await dp.start_polling(bot)
    finally:
        job.cancel()


if __name__ == "__main__":
    asyncio.run(main())
