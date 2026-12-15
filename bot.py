import asyncio, hashlib, hmac, json, logging, os, sqlite3, time

from aiohttp import ClientSession, ClientTimeout, web

from aiogram import Bot, Dispatcher, F
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest, TelegramForbiddenError
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.types import (CallbackQuery, InlineKeyboardButton as Btn,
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
HOLD = 3 * 86400      # проверка отписки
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
CREATE TABLE IF NOT EXISTS links(session_id INTEGER PRIMARY KEY, user_id INTEGER, link TEXT);
""")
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

MENU = Kb(inline_keyboard=[
    [Btn(text="⭐ Задания", callback_data="tasks")],
    [Btn(text="🎁 Вывести подарком", callback_data="gifts")],
    [Btn(text="👤 Баланс", callback_data="me"), Btn(text="👥 Друзья", callback_data="ref")],
])

@dp.message(CommandStart())
async def start(m: Message, command: CommandObject):
    a = command.args or ""
    add_user(m.from_user.id, int(a) if a.isdecimal() and len(a) < 16 else None)
    await m.answer(f"Подписывайся на каналы и получай {fmt(REWARD)} за задание.\n"
                   f"Награда приходит через {HOLD // 86400} дня, если не отписался.", reply_markup=MENU)

@dp.callback_query(F.data == "me")
async def me(c: CallbackQuery):
    add_user(c.from_user.id)
    bal = q("SELECT balance FROM users WHERE id=?", c.from_user.id).fetchone()[0]
    wait = q("SELECT COUNT(*) FROM claims WHERE user_id=? AND status='hold'", c.from_user.id).fetchone()[0]
    await c.message.answer(f"Баланс: {fmt(bal)}\nНа проверке: {fmt(wait * REWARD)}", reply_markup=MENU)
    await c.answer()

@dp.callback_query(F.data == "ref")
async def ref(c: CallbackQuery, bot: Bot):
    name = (await bot.me()).username
    await c.message.answer(f"{fmt(REF_BONUS)} за друга после {REF_NEED} его заданий:\n"
                           f"https://t.me/{name}?start={c.from_user.id}")
    await c.answer()

async def subscribed(bot, chat, uid):
    m = await bot.get_chat_member(chat, uid)
    return m.status in ("member", "administrator", "creator") or bool(getattr(m, "is_member", False))

async def darkboost(path, payload):
    async with ClientSession(timeout=ClientTimeout(total=15)) as s:
        async with s.post(f"https://darkboosts.com/api/v1/tasks/{path}",
                          json=payload, headers={"Auth": DB_KEY}) as r:
            r.raise_for_status()
            return await r.json()

async def db_task(c):
    u = c.from_user
    try:
        data = await darkboost("next", {"user_id": u.id, "chat_id": u.id, "username": u.username or ""})
        if data.get("status") != "ok":
            return False
        sid, task = data["session_id"], data["task"]
        kb = Kb(inline_keyboard=[[Btn(text="Выполнить", url=task["link"])],
                                 [Btn(text="Проверить", callback_data=f"db:check:{sid}")],
                                 [Btn(text="Пропустить", callback_data=f"db:skip:{sid}")]])
        await c.message.answer(f"Задание: {task['title']}", reply_markup=kb)
        return True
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
        await c.answer("Пропущено")
        return await c.message.delete()
    if data.get("status") != "ok":
        return await c.answer("Пока не выполнено", show_alert=True)
    if not data.get("rewarded"):
        return await c.answer("Выполнено, но сервис пока не начислил оплату", show_alert=True)
    # задания DarkBoost храним с отрицательным task_id
    q("INSERT OR IGNORE INTO claims VALUES(?,?,'hold',?)", uid, -sid, int(time.time()) + HOLD)
    await c.answer(f"Засчитано, награда через {HOLD // 86400} дня", show_alert=True)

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

@dp.callback_query(F.data == "tasks")
async def tasks(c: CallbackQuery):
    add_user(c.from_user.id)
    if DB_KEY and await db_task(c):
        return await c.answer()
    row = q("""SELECT id, url FROM tasks t WHERE active=1
        AND NOT EXISTS(SELECT 1 FROM claims WHERE user_id=? AND task_id=t.id AND status!='open')
        AND slots > (SELECT COUNT(*) FROM claims WHERE task_id=t.id AND status!='open')
        ORDER BY RANDOM() LIMIT 1""", c.from_user.id).fetchone()
    if not row:
        await c.message.answer("Заданий пока нет, загляни позже.", reply_markup=MENU)
    else:
        await c.message.answer("Сначала нажми «Начать», потом подпишись на канал.", reply_markup=Kb(
            inline_keyboard=[[Btn(text="Начать", callback_data=f"open:{row[0]}")]]))
    await c.answer()

@dp.callback_query(F.data.startswith(("open:", "check:")))
async def task_step(c: CallbackQuery, bot: Bot):
    step, tid = c.data.split(":")
    uid, tid = c.from_user.id, int(tid)
    task = q("SELECT chat, url, slots FROM tasks WHERE id=? AND active=1", tid).fetchone()
    if not task:
        return await c.answer("Задание закрыто", show_alert=True)
    try:
        sub = await subscribed(bot, task[0], uid)
    except TelegramAPIError:
        return await c.answer("Не получилось проверить, попробуй позже", show_alert=True)
    if step == "open":
        if sub:
            return await c.answer("Ты уже подписан, это задание не засчитается", show_alert=True)
        q("INSERT OR IGNORE INTO claims VALUES(?,?,'open',0)", uid, tid)
        await c.message.edit_text("Подпишись и нажми «Проверить».", reply_markup=Kb(inline_keyboard=[
            [Btn(text="Открыть канал", url=task[1])],
            [Btn(text="Проверить", callback_data=f"check:{tid}")]]))
        return await c.answer()
    if not sub:
        return await c.answer("Подписки не вижу", show_alert=True)
    used = q("SELECT COUNT(*) FROM claims WHERE task_id=? AND status!='open'", tid).fetchone()[0]
    if used >= task[2]:
        return await c.answer("Места закончились", show_alert=True)
    cur = q("UPDATE claims SET status='hold', due=? WHERE user_id=? AND task_id=? AND status='open'",
            int(time.time()) + HOLD, uid, tid)
    await c.answer("Засчитано, награда после проверки" if cur.rowcount else "Уже учтено", show_alert=True)

def credit(uid, tid):
    with db:
        db.execute("BEGIN")
        if not q("UPDATE claims SET status='paid' WHERE user_id=? AND task_id=? AND status='hold'",
                 uid, tid).rowcount:
            return
        q("UPDATE users SET balance=balance+?, done=done+1 WHERE id=?", REWARD, uid)
        done, ref_id = q("SELECT done, ref FROM users WHERE id=?", uid).fetchone()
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
        await asyncio.sleep(300)

@dp.callback_query(F.data == "gifts")
async def gifts(c: CallbackQuery, bot: Bot):
    add_user(c.from_user.id)
    bal = q("SELECT balance FROM users WHERE id=?", c.from_user.id).fetchone()[0]
    if bal < MIN_WITHDRAW:
        return await c.answer(f"Вывод от {fmt(MIN_WITHDRAW)}, у тебя {fmt(bal)}", show_alert=True)
    items = [g for g in (await bot.get_available_gifts()).gifts if g.remaining_count != 0 and g.star_count * 10 >= MIN_WITHDRAW]
    items.sort(key=lambda g: g.star_count)
    rows = [[Btn(text=f"{g.sticker.emoji or '🎁'} {g.star_count} ⭐", callback_data=f"buy:{g.id}")]
            for g in items[:20]]
    await c.message.answer("Выбери подарок:", reply_markup=Kb(inline_keyboard=rows))
    await c.answer()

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
        await c.message.answer("Не вышло отправить, звёзды вернул. Попробуй позже.")
        await bot.send_message(ADMIN, f"Вывод #{wid} не прошёл: {e.message}")
    except Exception:
        # неизвестно, ушёл ли подарок: не возвращаем автоматически
        logging.exception("gift %s", wid)
        await c.message.answer("Заявка на проверке у админа.")
        await bot.send_message(ADMIN, f"Проверь вывод #{wid}, юзер {uid}, {gift.star_count} ⭐")
    else:
        q("UPDATE withdrawals SET status='sent' WHERE id=?", wid)
        await c.message.answer("Подарок отправлен 🎁")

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
