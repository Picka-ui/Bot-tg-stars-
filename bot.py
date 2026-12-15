import asyncio, hashlib, hmac, json, logging, os, random, sqlite3, time

from aiohttp import ClientSession, ClientTimeout, web

from aiogram import BaseMiddleware, Bot, Dispatcher, F
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest, TelegramForbiddenError
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.types import (CallbackQuery, KeyboardButton, ReplyKeyboardMarkup, InlineKeyboardButton as Btn,
                           InlineKeyboardMarkup as Kb, LabeledPrice, Message, PreCheckoutQuery)

TOKEN = os.environ["BOT_TOKEN"]
ADMIN = int(os.environ["ADMIN_ID"])
DB_KEY = os.getenv("DARKBOOST_KEY")           # без ключа работают только свои задания
DB_SECRET = os.getenv("DARKBOOST_SECRET")     # секрет webhook
PORT = int(os.getenv("PORT", "8080"))

# Все суммы храним в десятых долях звезды: 4 = 0.4 ⭐
REWARD = 4
REF_BONUS = 10        # бонус пригласившему
REF_NEED = 5          # после скольких заданий друга
BONUS_EVERY = 10      # бонус за каждые N заданий
BONUS = 10            # размер бонуса: 1 ⭐
HOLD_DAYS = int(os.getenv("HOLD_DAYS", "3"))   # через сколько дней начислять (проверка отписки)
HOLD = HOLD_DAYS * 86400
HOLD_TXT = f"через {HOLD_DAYS} дн." if HOLD_DAYS else "через несколько минут"
MIN_WITHDRAW = 150    # вывод от 15 ⭐

db = sqlite3.connect(os.path.join(os.getenv("DATA_DIR", "."), "bot.db"), isolation_level=None)
db.executescript("""
CREATE TABLE IF NOT EXISTS users(id INTEGER PRIMARY KEY, balance INTEGER DEFAULT 0,
  ref INTEGER, done INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS tasks(id INTEGER PRIMARY KEY, chat TEXT, url TEXT,
  slots INTEGER, active INTEGER DEFAULT 1);
CREATE TABLE IF NOT EXISTS claims(user_id INTEGER, task_id INTEGER, status TEXT, due INTEGER,
  PRIMARY KEY(user_id, task_id));
CREATE TABLE IF NOT EXISTS withdrawals(id INTEGER PRIMARY KEY, user_id INTEGER, gift_id TEXT,
  stars INTEGER, status TEXT, created INTEGER);
CREATE TABLE IF NOT EXISTS captcha(user_id INTEGER PRIMARY KEY, answer TEXT, wrong INTEGER DEFAULT 0, until INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS screens(user_id INTEGER PRIMARY KEY, msg_id INTEGER);
CREATE TABLE IF NOT EXISTS links(session_id INTEGER PRIMARY KEY, user_id INTEGER, link TEXT);
""")
try:
    db.execute("ALTER TABLE users ADD COLUMN verified INTEGER DEFAULT 0")
except sqlite3.OperationalError:
    pass
try:
    db.execute("ALTER TABLE users ADD COLUMN guide_pinned INTEGER DEFAULT 0")
except sqlite3.OperationalError:
    pass
dp = Dispatcher()
dp.message.filter(F.chat.type == "private")

def q(sql, *a):
    return db.execute(sql, a)

def fmt(v):
    return f"{v / 10:g} ⭐"

def add_user(uid, ref=None):
    if ref == uid or not q("SELECT 1 FROM users WHERE id=?", ref).fetchone():
        ref = None
    q("INSERT OR IGNORE INTO users(id, ref) VALUES(?,?)", uid, ref)

BTN_TASKS, BTN_BAL, BTN_REF = "⭐ Задания", "💰 Баланс", "👥 Рефералы"
BTN_GIFT, BTN_HELP = "🎁 Вывод подарком", "ℹ️ Как это работает"
MENU_KB = ReplyKeyboardMarkup(keyboard=[
    [KeyboardButton(text=BTN_TASKS)],
    [KeyboardButton(text=BTN_BAL), KeyboardButton(text=BTN_REF)],
    [KeyboardButton(text=BTN_GIFT)],
    [KeyboardButton(text=BTN_HELP)],
], resize_keyboard=True, is_persistent=True)
BACK_KB = None
WELCOME = (f"Подписывайся на каналы и получай {fmt(REWARD)} за задание.\n"
           f"Награда приходит {HOLD_TXT}, если не отписался.\n"
           f"Бонус {fmt(BONUS)} за каждые {BONUS_EVERY} заданий.")

GUIDE = (f"📌 Как выполнять задания\n\n"
         f"1. Нажми «{BTN_TASKS}».\n"
         f"2. Нажми «Выполнить» или «Открыть канал»: откроется канал или бот.\n"
         f"3. Подпишись на канал или запусти бота, подожди пару секунд.\n"
         f"4. Вернись сюда и нажми «✅ Проверить».\n"
         f"5. Награда {fmt(REWARD)} придёт {HOLD_TXT}. Не отписывайся и не блокируй бота, иначе она не придёт.\n\n"
         f"Не получается или не нравится задание: нажми «Пропустить».\n"
         f"Бонус {fmt(BONUS)} за каждые {BONUS_EVERY} заданий, вывод подарком от {fmt(MIN_WITHDRAW)}.")

async def send_guide(bot, uid):
    """Присылает инструкцию и закрепляет её в чате (один раз)."""
    if q("SELECT guide_pinned FROM users WHERE id=?", uid).fetchone()[0]:
        return
    msg = await bot.send_message(uid, GUIDE)
    q("UPDATE users SET guide_pinned=1 WHERE id=?", uid)
    try:
        await bot.pin_chat_message(uid, msg.message_id, disable_notification=True)
    except TelegramAPIError:
        pass

async def screen(m: Message, text, kb=None):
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
    sent = await m.answer(text, reply_markup=kb)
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

# ---------- проверка на человека ----------
EMOJI = ["🍎", "🚗", "🐶", "⭐", "🎈", "🍕", "🔥", "🌳", "🎁", "🐱"]

def is_verified(uid):
    r = q("SELECT verified FROM users WHERE id=?", uid).fetchone()
    return bool(r and r[0])

def new_captcha(uid):
    opts = random.sample(EMOJI, 6)
    ans = random.choice(opts)
    q("""INSERT INTO captcha(user_id, answer) VALUES(?,?)
         ON CONFLICT(user_id) DO UPDATE SET answer=excluded.answer""", uid, ans)
    kb = Kb(inline_keyboard=[[Btn(text=e, callback_data=f"cap:{e}") for e in opts[:3]],
                             [Btn(text=e, callback_data=f"cap:{e}") for e in opts[3:]]])
    return f"Подтверди, что ты не бот: нажми {ans}", kb

class Guard(BaseMiddleware):
    async def __call__(self, handler, event, data):
        u = event.from_user
        if u is None or u.id == ADMIN or is_verified(u.id):
            return await handler(event, data)
        if isinstance(event, CallbackQuery) and (event.data or "").startswith("cap:"):
            return await handler(event, data)
        if isinstance(event, Message) and (event.text or "").startswith("/start"):
            return await handler(event, data)
        add_user(u.id)
        text, kb = new_captcha(u.id)
        if isinstance(event, CallbackQuery):
            await show(event, text, kb)
            await event.answer()
        else:
            await event.answer(text, reply_markup=kb)

dp.message.outer_middleware(Guard())
dp.callback_query.outer_middleware(Guard())

@dp.message(CommandStart())
async def start(m: Message, command: CommandObject):
    a = command.args or ""
    add_user(m.from_user.id, int(a) if a.isdecimal() and len(a) < 16 else None)
    if m.from_user.id == ADMIN or is_verified(m.from_user.id):
        await m.answer(WELCOME, reply_markup=MENU_KB)
        return await send_guide(m.bot, m.from_user.id)
    text, kb = new_captcha(m.from_user.id)
    await m.answer(text, reply_markup=kb)

@dp.callback_query(F.data.startswith("cap:"))
async def cap(c: CallbackQuery):
    uid, choice = c.from_user.id, c.data[4:]
    add_user(uid)
    row = q("SELECT answer, wrong, until FROM captcha WHERE user_id=?", uid).fetchone()
    if not row:
        text, kb = new_captcha(uid)
        await show(c, text, kb)
        return await c.answer()
    answer, wrong, until = row
    if until > time.time():
        return await c.answer("Слишком много ошибок, подожди минуту", show_alert=True)
    if choice == answer:
        q("UPDATE users SET verified=1 WHERE id=?", uid)
        q("DELETE FROM captcha WHERE user_id=?", uid)
        await show(c, "Проверка пройдена ✅")
        await c.message.answer(WELCOME, reply_markup=MENU_KB)
        await send_guide(c.bot, uid)
        return await c.answer()
    wrong += 1
    if wrong >= 5:
        q("UPDATE captcha SET wrong=0, until=? WHERE user_id=?", int(time.time()) + 60, uid)
        return await c.answer("Слишком много ошибок, подожди минуту", show_alert=True)
    q("UPDATE captcha SET wrong=? WHERE user_id=?", wrong, uid)
    text, kb = new_captcha(uid)
    await show(c, text, kb)
    await c.answer("Неверно, попробуй ещё")

# ---------- меню ----------
@dp.message(F.text == BTN_HELP)
async def help_(m: Message):
    await show(m, GUIDE)

@dp.message(F.text == BTN_BAL)
async def me(m: Message):
    add_user(m.from_user.id)
    bal, done = q("SELECT balance, done FROM users WHERE id=?", m.from_user.id).fetchone()
    hold = q("SELECT COUNT(*) FROM claims WHERE user_id=? AND status='hold'", m.from_user.id).fetchone()[0]
    total = done + hold
    left = BONUS_EVERY - total % BONUS_EVERY
    await show(m, f"💰 Баланс: {fmt(bal)}\n"
                  f"⏳ На проверке: {fmt(hold * REWARD)} ({hold} зад.), придёт {HOLD_TXT} после выполнения\n"
                  f"✅ Выполнено заданий: {total}\n"
                  f"🎯 До бонуса {fmt(BONUS)}: ещё {left}")

@dp.message(F.text == BTN_REF)
async def ref(m: Message, bot: Bot):
    name = (await bot.me()).username
    await show(m, f"{fmt(REF_BONUS)} за друга после {REF_NEED} его заданий:\n"
                  f"https://t.me/{name}?start={m.from_user.id}")

async def subscribed(bot, chat, uid):
    m = await bot.get_chat_member(chat, uid)
    return m.status in ("member", "administrator", "creator") or bool(getattr(m, "is_member", False))

async def darkboost(path, payload):
    async with ClientSession(timeout=ClientTimeout(total=15)) as s:
        async with s.post(f"https://darkboosts.com/api/v1/tasks/{path}",
                          json=payload, headers={"Auth": DB_KEY}) as r:
            r.raise_for_status()
            return await r.json()

async def db_task(c, avoid=None):
    u = c.from_user
    try:
        data = await darkboost("next", {"user_id": u.id, "chat_id": u.id, "username": u.username or ""})
        if data.get("status") != "ok":
            logging.info("darkboost next: %s", data)
            return False
        sid, task = data["session_id"], data["task"]
        kb = Kb(inline_keyboard=[[Btn(text="Выполнить", url=task["link"])],
                                 [Btn(text="✅ Проверить", callback_data=f"db:check:{sid}")],
                                 [Btn(text="Пропустить", callback_data=f"db:skip:{sid}")]])
        await show(c, f"Задание: {task['title']}\n\nНажми «Выполнить», потом вернись и нажми «Проверить».", kb)
        return "same" if avoid is not None and sid == avoid else True
    except Exception:
        logging.exception("darkboost next")
        return False

@dp.callback_query(F.data.startswith("db:"))
async def db_step(c: CallbackQuery):
    _, action, sid = c.data.split(":")
    uid, sid = c.from_user.id, int(sid)
    add_user(uid)
    try:
        data = await darkboost(action, {"user_id": uid, "session_id": sid})
    except Exception:
        logging.exception("darkboost %s", action)
        return await c.answer("Сервис не отвечает, попробуй позже", show_alert=True)
    logging.info("darkboost %s %s: %s", action, sid, data)
    if action == "skip":
        if data.get("status") == "skip_guarded":
            wait = data.get("retry_after") or 30
            return await c.answer(f"Слишком много пропусков подряд, подожди {wait} сек.", show_alert=True)
        r = await send_task(c, avoid=sid)
        if r == "same":
            return await c.answer("Не получилось пропустить, выполни это задание или попробуй ещё раз", show_alert=True)
        return await c.answer()
    if data.get("status") != "ok":
        return await c.answer("Пока не выполнено", show_alert=True)
    # Подписка подтверждена. Оплата от DarkBoost может прийти позже (rewarded=0), это нормально:
    # мы всё равно ждём HOLD и начисляем, если юзер не отписался.
    q("INSERT OR IGNORE INTO claims VALUES(?,?,'hold',?)", uid, -sid, int(time.time()) + HOLD)
    await c.answer(f"Выполнено ✅ Награда придёт {HOLD_TXT}")
    await send_task(c)

async def hook(request):
    raw = await request.read()
    sign = "sha256=" + hmac.new(DB_SECRET.encode(), raw, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(request.headers.get("X-DarkBoost-Signature", "").encode(), sign.encode()):
        return web.Response(status=403)
    e = json.loads(raw)
    if e.get("event") == "subscription":
        q("INSERT OR REPLACE INTO links VALUES(?,?,?)", e["session_id"], e["user_id"], e["offer_link"])
    elif e.get("event") == "unsubscription":
        q("""DELETE FROM claims WHERE status='hold' AND user_id=? AND -task_id IN
             (SELECT session_id FROM links WHERE user_id=? AND link=?)""",
          e["user_id"], e["user_id"], e["offer_link"])
    return web.json_response({"ok": True})

async def send_task(c, avoid=None):
    uid = c.from_user.id
    bot = c.bot
    if DB_KEY:
        r = await db_task(c, avoid)
        if r:
            return "same" if r == "same" else None
    for _ in range(5):
        row = q("""SELECT id, url, chat FROM tasks t WHERE active=1
            AND NOT EXISTS(SELECT 1 FROM claims WHERE user_id=? AND task_id=t.id AND status!='open')
            AND slots > (SELECT COUNT(*) FROM claims WHERE task_id=t.id AND status IN ('hold','paid'))
            ORDER BY RANDOM() LIMIT 1""", uid).fetchone()
        if not row:
            return await show(c, "Заданий пока нет, загляни позже.", BACK_KB)
        try:
            already = await subscribed(bot, row[2], uid)
        except TelegramAPIError:
            return await show(c, "Не получилось загрузить задание, попробуй позже.", BACK_KB)
        if already:   # уже подписан до задания: такое не оплачиваем
            q("INSERT OR REPLACE INTO claims VALUES(?,?,'skip',0)", uid, row[0])
            continue
        q("INSERT OR REPLACE INTO claims VALUES(?,?,'open',0)", uid, row[0])
        kb = Kb(inline_keyboard=[[Btn(text="Открыть канал", url=row[1])],
                                 [Btn(text="✅ Проверить", callback_data=f"check:{row[0]}")],
                                 [Btn(text="Пропустить", callback_data=f"skip:{row[0]}")]])
        return await show(c, "Подпишись на канал и нажми «Проверить».", kb)
    await show(c, "Заданий пока нет, загляни позже.", BACK_KB)

@dp.message(F.text == BTN_TASKS)
async def tasks_msg(m: Message):
    add_user(m.from_user.id)
    await send_task(m)

@dp.callback_query(F.data == "tasks")
async def tasks(c: CallbackQuery):
    add_user(c.from_user.id)
    await send_task(c)
    await c.answer()

@dp.callback_query(F.data.startswith("skip:"))
async def skip(c: CallbackQuery):
    q("UPDATE claims SET status='skip' WHERE user_id=? AND task_id=? AND status='open'",
      c.from_user.id, int(c.data[5:]))
    await send_task(c)
    await c.answer()

@dp.callback_query(F.data.startswith("check:"))
async def check(c: CallbackQuery, bot: Bot):
    uid, tid = c.from_user.id, int(c.data[6:])
    task = q("SELECT chat, slots FROM tasks WHERE id=? AND active=1", tid).fetchone()
    if not task:
        await c.answer("Задание закрыто", show_alert=True)
        return await send_task(c)
    if not q("SELECT 1 FROM claims WHERE user_id=? AND task_id=? AND status='open'", uid, tid).fetchone():
        return await c.answer("Это задание уже учтено", show_alert=True)
    try:
        sub = await subscribed(bot, task[0], uid)
    except TelegramAPIError:
        return await c.answer("Не получилось проверить, попробуй позже", show_alert=True)
    if not sub:
        return await c.answer("Подписки не вижу", show_alert=True)
    used = q("SELECT COUNT(*) FROM claims WHERE task_id=? AND status IN ('hold','paid')", tid).fetchone()[0]
    if used >= task[1]:
        await c.answer("Места закончились", show_alert=True)
        return await send_task(c)
    q("UPDATE claims SET status='hold', due=? WHERE user_id=? AND task_id=? AND status='open'",
      int(time.time()) + HOLD, uid, tid)
    await c.answer(f"Выполнено ✅ Награда придёт {HOLD_TXT}")
    await send_task(c)

def credit(uid, tid):
    with db:
        db.execute("BEGIN")
        if not q("UPDATE claims SET status='paid' WHERE user_id=? AND task_id=? AND status='hold'",
                 uid, tid).rowcount:
            return
        q("UPDATE users SET balance=balance+?, done=done+1 WHERE id=?", REWARD, uid)
        done, ref_id = q("SELECT done, ref FROM users WHERE id=?", uid).fetchone()
        if done % BONUS_EVERY == 0:
            q("UPDATE users SET balance=balance+? WHERE id=?", BONUS, uid)
        if done == REF_NEED and ref_id:
            q("UPDATE users SET balance=balance+? WHERE id=?", REF_BONUS, ref_id)

async def checker(bot: Bot):
    while True:
        for uid, tid in q("SELECT user_id, task_id FROM claims WHERE task_id<0 AND status='hold' AND due<=?",
                          int(time.time())).fetchall():
            credit(uid, tid)
        rows = q("""SELECT c.user_id, c.task_id, t.chat FROM claims c JOIN tasks t ON t.id=c.task_id
                    WHERE c.status='hold' AND c.due<=?""", int(time.time())).fetchall()
        for uid, tid, chat in rows:
            try:
                if await subscribed(bot, chat, uid):
                    credit(uid, tid)
                else:
                    q("DELETE FROM claims WHERE user_id=? AND task_id=?", uid, tid)
            except Exception:
                logging.exception("check failed %s %s", uid, tid)
            await asyncio.sleep(0.1)
        await asyncio.sleep(60)

@dp.message(F.text == BTN_GIFT)
async def gifts(m: Message, bot: Bot):
    add_user(m.from_user.id)
    bal = q("SELECT balance FROM users WHERE id=?", m.from_user.id).fetchone()[0]
    if bal < MIN_WITHDRAW:
        return await show(m, f"Вывод от {fmt(MIN_WITHDRAW)}, у тебя {fmt(bal)}.")
    items = [g for g in (await bot.get_available_gifts()).gifts
             if g.remaining_count != 0 and g.star_count * 10 >= MIN_WITHDRAW]
    items.sort(key=lambda g: g.star_count)
    rows = [[Btn(text=f"{g.sticker.emoji or '🎁'} {g.star_count} ⭐", callback_data=f"buy:{g.id}")]
            for g in items[:20]]
    await show(m, f"Выбери подарок. Твой баланс: {fmt(bal)}", Kb(inline_keyboard=rows))

@dp.callback_query(F.data.startswith("buy:"))
async def buy(c: CallbackQuery, bot: Bot):
    uid, gid = c.from_user.id, c.data[4:]
    gift = next((g for g in (await bot.get_available_gifts()).gifts if g.id == gid), None)
    if not gift or gift.star_count * 10 < MIN_WITHDRAW:
        return await c.answer("Подарок больше недоступен", show_alert=True)
    cost = gift.star_count * 10
    # списываем до отправки, чтобы двойной клик не дал два подарка
    if not q("UPDATE users SET balance=balance-? WHERE id=? AND balance>=?", cost, uid, cost).rowcount:
        return await c.answer("Не хватает звёзд", show_alert=True)
    wid = q("INSERT INTO withdrawals(user_id, gift_id, stars, status, created) VALUES(?,?,?,'sending',?)",
            uid, gid, gift.star_count, int(time.time())).lastrowid
    await c.answer("Отправляю…")
    try:
        await bot.send_gift(gift_id=gid, user_id=uid)
    except (TelegramBadRequest, TelegramForbiddenError) as e:
        q("UPDATE users SET balance=balance+? WHERE id=?", cost, uid)
        q("UPDATE withdrawals SET status='failed' WHERE id=?", wid)
        await show(c, "Не вышло отправить, звёзды вернул. Попробуй позже.", BACK_KB)
        await bot.send_message(ADMIN, f"Вывод #{wid} не прошёл: {e.message}")
    except Exception:
        # неизвестно, ушёл ли подарок: не возвращаем автоматически
        logging.exception("gift %s", wid)
        await show(c, "Заявка на проверке у админа.", BACK_KB)
        await bot.send_message(ADMIN, f"Проверь вывод #{wid}, юзер {uid}, {gift.star_count} ⭐")
    else:
        q("UPDATE withdrawals SET status='sent' WHERE id=?", wid)
        await show(c, "Подарок отправлен 🎁", BACK_KB)

admin = F.from_user.id == ADMIN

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
    await p.answer(ok=p.from_user.id == ADMIN, error_message="Оплата недоступна")

@dp.message(Command("stats"), admin)
async def stats(m: Message, bot: Bot):
    users, debt = q("SELECT COUNT(*), COALESCE(SUM(balance),0) FROM users").fetchone()
    stars = (await bot.get_my_star_balance()).amount
    await m.answer(f"Юзеров: {users}\nДолг юзерам: {fmt(debt)}\nНа балансе бота: {stars} ⭐")

@dp.message(F.text)
async def fallback(m: Message):
    await show(m, "Выбери действие в меню внизу 👇")

async def main():
    logging.basicConfig(level=logging.INFO)
    bot = Bot(TOKEN)
    job = asyncio.create_task(checker(bot))
    if DB_SECRET:
        app = web.Application()
        app.router.add_post("/darkboost/webhook", hook)
        runner = web.AppRunner(app)
        await runner.setup()
        await web.TCPSite(runner, port=PORT).start()
    try:
        await dp.start_polling(bot)
    finally:
        job.cancel()

if __name__ == "__main__":
    asyncio.run(main())
