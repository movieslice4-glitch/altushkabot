import asyncio, html, logging, os, random, sqlite3, time
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.filters import Command, CommandStart, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (CallbackQuery, ChatJoinRequest, InlineKeyboardButton as IB,
    InlineKeyboardMarkup as IM, InlineQuery, InlineQueryResultCachedPhoto, InlineQueryResultCachedVideo,
    FSInputFile, InputMediaPhoto, InputMediaVideo, InputPaidMediaPhoto, InputPaidMediaVideo, KeyboardButton,
    Message, PaidMediaPurchased, ReplyKeyboardMarkup)

def env(name):
    return os.getenv(name, "").strip().strip("\"'").strip()

errors = []

def ids(name, required=True):
    try:
        res = [int(x) for x in env(name).split(",") if x.strip()]
    except ValueError:
        errors.append(f"{name}: нужны только цифры (и минус), сейчас там другое")
        return [0]
    if not res and required:
        errors.append(f"{name}: переменная не задана")
    return res or [0]

TOKEN = env("BOT_TOKEN")
if ":" not in TOKEN:
    errors.append("BOT_TOKEN: не задан или скопирован не полностью")
OWNERS = set(ids("ADMIN_IDS"))
FREE_CH = ids("FREE_CHANNEL_ID")[0]
PAID_CH = ids("PAID_CHANNEL_ID")[0]
GROUP = ids("ADMIN_GROUP_ID", False)[0]
if os.getenv("RAILWAY_ENVIRONMENT") and not os.getenv("RAILWAY_VOLUME_MOUNT_PATH"):
    errors.append("Не подключён Volume (Mount path /data)")
if errors:
    raise SystemExit("ОШИБКА НАСТРОЙКИ:\n" + "\n".join(errors))
VERSION = "10"
TZ = ZoneInfo(os.getenv("TZ_NAME", "Europe/Warsaw"))

volume = os.getenv("RAILWAY_VOLUME_MOUNT_PATH")
db = sqlite3.connect(os.path.join(volume or ".", "bot.db"), isolation_level=None)
# Новые таблицы добавляйте так же; старые не удаляйте — данные сохранятся
db.executescript("""
CREATE TABLE IF NOT EXISTS users(id INTEGER PRIMARY KEY, name TEXT, lang TEXT, joined INTEGER, blocked INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS media(id INTEGER PRIMARY KEY, uid TEXT UNIQUE, file_id TEXT, kind TEXT, paid INTEGER, price INTEGER);
CREATE TABLE IF NOT EXISTS seen(user INTEGER, media INTEGER, PRIMARY KEY(user, media));
CREATE TABLE IF NOT EXISTS payments(id INTEGER PRIMARY KEY, user INTEGER, media INTEGER, stars INTEGER, ts INTEGER);
CREATE TABLE IF NOT EXISTS channels(id INTEGER PRIMARY KEY, link TEXT);
CREATE TABLE IF NOT EXISTS requests(user INTEGER, channel INTEGER, PRIMARY KEY(user, channel));
CREATE TABLE IF NOT EXISTS admins(id INTEGER PRIMARY KEY);
CREATE TABLE IF NOT EXISTS texts(key TEXT PRIMARY KEY, value TEXT);
""")
db.execute("UPDATE media SET price=10 WHERE paid=1 AND kind='photo' AND price>10")
if db.execute("PRAGMA user_version").fetchone()[0] < 1:
    # разовое снижение цен уже загруженных видео
    db.execute("""UPDATE media SET price=CASE price WHEN 25 THEN 15 WHEN 35 THEN 20 WHEN 40 THEN 25
        WHEN 45 THEN 30 WHEN 50 THEN 35 WHEN 70 THEN 45 WHEN 75 THEN 50 ELSE price END
        WHERE paid=1 AND kind='video'""")
    db.execute("PRAGMA user_version=1")

def q(sql, *a):
    return db.execute(sql, a).fetchall()

def one(sql, *a):
    return db.execute(sql, a).fetchone()

TEXTS = {
 "ru": {
  "hello": "Привет! Нажми кнопку или отправь /altushka — я найду случайное фото или видео.\n\nТакже можно написать {bot} в любом чате.\nПлатный контент в Stars: /paid",
  "sub": "Чтобы пользоваться ботом, подпишись на каналы и нажми «Я подписался».",
  "nosub": "Ты ещё не подписался и не подал заявку.",
  "caption": "Твоя случайная альтушка 🖤 внутри альтушка\n@dealtushkabot",
  "empty": "Новое уже закончилось, загляни позже 🖤",
  "paysupport": "По вопросам оплаты напиши администратору. Укажи время и сумму покупки.",
 },
 "en": {
  "hello": "Hi! Press a button or send /altushka and I will find a random photo or video.\n\nYou can also type {bot} in any chat.\nPaid content for Stars: /paid",
  "sub": "To use the bot, subscribe to the channels and press “I subscribed”.",
  "nosub": "You have not subscribed or sent a join request yet.",
  "caption": "Your random altushka 🖤\n@dealtushkabot",
  "empty": "Nothing new left, come back later 🖤",
  "paysupport": "For payment issues, message the admin with the time and amount.",
 }}
GET = {"ru": "Получить альтушку🖤", "en": "Get altushka🖤"}
PAY = {"ru": "Платные фото и видео🌟", "en": "Paid photos and videos🌟"}

router = Router()

def lang(uid):
    r = one("SELECT lang FROM users WHERE id=?", uid)
    return (r and r[0]) or "ru"

def text(uid, key, me=""):
    l = lang(uid)
    r = one("SELECT value FROM texts WHERE key=?", f"{l}_{key}")
    return (r[0] if r else TEXTS[l][key]).replace("{bot}", "@" + me)

def is_admin(uid):
    return uid in OWNERS or bool(one("SELECT 1 FROM admins WHERE id=?", uid))

async def notify(bot, msg):
    if GROUP:
        try:
            await bot.send_message(GROUP, msg)
        except Exception:
            logging.exception("notify")

def now():
    return datetime.now(TZ).strftime("%d.%m.%Y %H:%M")

def who(u):
    return f"{html.escape(u.full_name)} (@{u.username or '—'}, <code>{u.id}</code>)"

async def register(bot, u):
    r = one("SELECT blocked FROM users WHERE id=?", u.id)
    if not r:
        q("INSERT INTO users(id,name,joined) VALUES(?,?,?)", u.id, u.full_name, int(time.time()))
        await notify(bot, f"👤 Новый заход в бота\n{who(u)}\n{now()}")
    return not (r and r[0])

async def missing(bot, uid):
    res = []
    for cid, link in q("SELECT id,link FROM channels"):
        if one("SELECT 1 FROM requests WHERE user=? AND channel=?", uid, cid):
            continue
        try:
            m = await bot.get_chat_member(cid, uid)
            if m.status in ("creator", "administrator", "member") or getattr(m, "is_member", False):
                continue
        except Exception:
            logging.exception("check %s", cid)
        res.append(link)
    return res

async def gate(bot, u):
    """True, если пользователю можно пользоваться ботом."""
    if not await register(bot, u):
        return False
    if not one("SELECT lang FROM users WHERE id=?", u.id)[0]:
        kb = IM(inline_keyboard=[[IB(text="🇷🇺 Русский", callback_data="lang:ru"),
                                  IB(text="🇬🇧 English", callback_data="lang:en")]])
        await bot.send_message(u.id, "Выбери язык / Choose language", reply_markup=kb)
        return False
    links = await missing(bot, u.id)
    if links:
        en = lang(u.id) == "en"
        rows = [[IB(text=f"{'Channel' if en else 'Канал'} {i}", url=x)] for i, x in enumerate(links, 1)]
        rows.append([IB(text="✅ I subscribed" if en else "✅ Я подписался", callback_data="check")])
        await bot.send_message(u.id, text(u.id, "sub"), reply_markup=IM(inline_keyboard=rows))
        return False
    return True

def main_kb(uid):
    l = lang(uid)
    rows = [[KeyboardButton(text=GET[l])], [KeyboardButton(text=PAY[l])]]
    if is_admin(uid):
        b = [KeyboardButton(text=v) for v in MENU.values()]
        rows += [b[i:i + 2] for i in range(0, len(b), 2)]
    return ReplyKeyboardMarkup(resize_keyboard=True, is_persistent=True, keyboard=rows)

async def greet(bot, uid):
    await bot.send_message(uid, text(uid, "hello", (await bot.me()).username), reply_markup=main_kb(uid))

def pick(uid):
    r = one("""SELECT id,file_id,kind FROM media WHERE paid=0 AND id NOT IN
               (SELECT media FROM seen WHERE user=?) ORDER BY random() LIMIT 1""", uid)
    if r:
        q("INSERT OR IGNORE INTO seen VALUES(?,?)", uid, r[0])
    return r

MORE = IM(inline_keyboard=[[IB(text="🎲 Еще одну", callback_data="more")]])

def more_kb(uid):
    return MORE if lang(uid) == "ru" else IM(inline_keyboard=[[IB(text="🎲 One more", callback_data="more")]])

async def send_free(bot, uid):
    r = pick(uid)
    if not r:
        return await bot.send_message(uid, text(uid, "empty"))
    send = bot.send_photo if r[2] == "photo" else bot.send_video
    await send(uid, r[1], caption=text(uid, "caption"), reply_markup=more_kb(uid))

async def send_paid(bot, uid):
    r = one("""SELECT id,file_id,kind,price FROM media WHERE paid=1
               AND id NOT IN (SELECT media FROM payments WHERE user=?)
               AND id NOT IN (SELECT media FROM seen WHERE user=?) ORDER BY random() LIMIT 1""", uid, uid)
    if not r:
        return await bot.send_message(uid, text(uid, "empty"))
    mid, fid, kind, price = r
    price = min(price, 50 if kind == "video" else 10)  # потолок цены при любой базе
    item = InputPaidMediaPhoto(media=fid) if kind == "photo" else InputPaidMediaVideo(media=fid)
    await bot.send_paid_media(uid, star_count=price, media=[item], payload=f"{mid}:{price}")
    q("INSERT OR IGNORE INTO seen VALUES(?,?)", uid, mid)

def video_price(sec):
    tiers = ((30, 15), (60, 20), (90, 30), (120, 35), (150, 45))
    return next((p for limit, p in tiers if sec <= limit), 50)

def save_media(m: Message, paid):
    if m.photo:
        f, kind, price = m.photo[-1], "photo", random.choice((5, 10))
    elif m.video and m.video.duration <= 180:
        f, kind, price = m.video, "video", video_price(m.video.duration)
    else:
        return False
    old = one("SELECT 1 FROM media WHERE uid=?", f.file_unique_id)
    # повторная пересылка обновляет раздел и цену
    q("INSERT INTO media(uid,file_id,kind,paid,price) VALUES(?,?,?,?,?) "
      "ON CONFLICT(uid) DO UPDATE SET paid=excluded.paid, price=excluded.price",
      f.file_unique_id, f.file_id, kind, int(paid), price if paid else 0)
    return "dup" if old else "new"

async def tell_admins(bot, msg):
    for uid in OWNERS | {r[0] for r in q("SELECT id FROM admins")}:
        try:
            await bot.send_message(uid, msg)
        except Exception:
            logging.warning("Не удалось написать админу %s", uid)

@router.channel_post(F.photo | F.video | F.animation | F.document)
async def from_channel(m: Message, bot: Bot):
    if m.chat.id not in (FREE_CH, PAID_CH):
        if not one("SELECT 1 FROM channels WHERE id=?", m.chat.id):
            await tell_admins(bot, f"⚠️ Пост не добавлен. Канал «{html.escape(m.chat.title or '')}» имеет ID "
                f"<code>{m.chat.id}</code>, а в Railway указаны FREE_CHANNEL_ID={FREE_CH}, PAID_CHANNEL_ID={PAID_CH}")
        return
    paid = m.chat.id == PAID_CH
    name = "платный" if paid else "бесплатный"
    res = save_media(m, paid)
    if res == "dup":
        await tell_admins(bot, f"ℹ️ Этот файл уже есть в базе ({name} раздел). Кто его видел, повторно не получит")
    elif res:
        n = one("SELECT count(*) FROM media WHERE paid=?", int(paid))[0]
        await tell_admins(bot, f"✅ Новый файл добавлен в {name} раздел. Всего там: {n}")
    else:
        await tell_admins(bot, f"❌ Файл из канала ({name}) не добавлен: нужно обычное фото или видео "
            "до 3 минут. Файлы, GIF и видео без звука, ставшее GIF, не подходят")

async def check_channels(bot):
    me = (await bot.me()).id
    lines = []
    for name, cid in (("Бесплатный", FREE_CH), ("Платный", PAID_CH)):
        try:
            chat = await bot.get_chat(cid)
            status = (await bot.get_chat_member(cid, me)).status
            ok = "✅ бот админ" if status == "administrator" else "❌ бот НЕ админ"
            lines.append(f"{name}: «{html.escape(chat.title or '')}» — {ok}")
        except Exception:
            lines.append(f"{name}: ❌ канал {cid} не найден, проверьте ID и добавьте бота админом")
    if FREE_CH == PAID_CH:
        lines.append("❌ У обоих разделов один и тот же ID канала")
    await tell_admins(bot, "\n".join(lines))

@router.chat_join_request()
async def join_request(r: ChatJoinRequest):
    q("INSERT OR IGNORE INTO requests VALUES(?,?)", r.from_user.id, r.chat.id)

@router.purchased_paid_media()
async def purchased(p: PaidMediaPurchased, bot: Bot):
    mid, stars = map(int, p.paid_media_payload.split(":"))
    u = p.from_user
    q("INSERT INTO payments(user,media,stars,ts) VALUES(?,?,?,?)", u.id, mid, stars, int(time.time()))
    r = one("SELECT kind FROM media WHERE id=?", mid)
    what = {"photo": "Фото", "video": "Видео"}.get(r and r[0], "Контент")
    await notify(bot, f"🌟 Новая покупка\nЧто: {what} #{mid}\nКто: {who(u)}\nЦена: {stars} ⭐\nКогда: {now()}")

# ---------- пользователи ----------
router.message.filter(F.chat.type == "private")

@router.message(CommandStart())
async def start(m: Message, bot: Bot, state: FSMContext):
    await state.clear()
    if await gate(bot, m.from_user):
        await greet(bot, m.from_user.id)

@router.callback_query(F.data.startswith("lang:"))
async def set_lang(c: CallbackQuery, bot: Bot):
    await c.answer()
    await register(bot, c.from_user)
    q("UPDATE users SET lang=? WHERE id=?", "en" if c.data == "lang:en" else "ru", c.from_user.id)
    await c.message.delete()
    if await gate(bot, c.from_user):
        await greet(bot, c.from_user.id)

@router.callback_query(F.data == "check")
async def check(c: CallbackQuery, bot: Bot):
    if await missing(bot, c.from_user.id):
        return await c.answer(text(c.from_user.id, "nosub"), show_alert=True)
    await c.answer("✅")
    await c.message.delete()
    if await gate(bot, c.from_user):
        await greet(bot, c.from_user.id)

@router.callback_query(F.data == "more")
async def more(c: CallbackQuery, bot: Bot):
    await c.answer()
    uid = c.from_user.id
    if not await gate(bot, c.from_user):
        return
    r = pick(uid)
    if not r:
        return await bot.send_message(uid, text(uid, "empty"))
    cls = InputMediaPhoto if r[2] == "photo" else InputMediaVideo
    media = cls(media=r[1], caption=text(uid, "caption"))
    if c.message:
        await c.message.edit_media(media, reply_markup=more_kb(uid))
    else:  # сообщение отправлено через inline
        await bot.edit_message_media(media, inline_message_id=c.inline_message_id, reply_markup=more_kb(uid))

@router.message(StateFilter(None), Command("altushka"))
@router.message(StateFilter(None), F.text.in_(set(GET.values())))
async def altushka(m: Message, bot: Bot):
    if await gate(bot, m.from_user):
        await send_free(bot, m.from_user.id)

@router.message(StateFilter(None), Command("paid"))
@router.message(StateFilter(None), F.text.in_(set(PAY.values())))
async def paid(m: Message, bot: Bot):
    if await gate(bot, m.from_user):
        await send_paid(bot, m.from_user.id)

@router.message(Command("paysupport"))
async def paysupport(m: Message):
    await m.answer(text(m.from_user.id, "paysupport"))

@router.inline_query()
async def inline(i: InlineQuery, bot: Bot):
    uid = i.from_user.id
    r = one("SELECT blocked,lang FROM users WHERE id=?", uid)
    if not r or r[0] or not r[1] or await missing(bot, uid):
        return await i.answer([], cache_time=0, is_personal=True)
    res = []
    for mid, fid, kind in q("""SELECT id,file_id,kind FROM media WHERE paid=0 AND id NOT IN
            (SELECT media FROM seen WHERE user=?) ORDER BY random() LIMIT 10""", uid):
        cap = text(uid, "caption")
        if kind == "photo":
            res.append(InlineQueryResultCachedPhoto(id=str(mid), photo_file_id=fid, caption=cap))
        else:
            res.append(InlineQueryResultCachedVideo(id=str(mid), video_file_id=fid, title="🖤 Видео", caption=cap))
    await i.answer(res, cache_time=0, is_personal=True)

# ---------- админка ----------
class A(StatesGroup):
    wait = State()

MENU = {"block": "🚫 Блок / разблок", "profit": "💰 Прибыль", "channels": "📢 Каналы",
        "texts": "✏️ Тексты", "stats": "📊 Статистика", "admin": "👑 Добавить админа", "send": "📨 Рассылка"}
PROMPTS = {"block": "Пришли ID пользователя",
    "admin": "Пришли ID нового админа",
    "send": "Пришли сообщение для рассылки",
    "add": "Пришли: ID_канала ссылка\nНапример: -1001234567890 https://t.me/+abc\nЧтобы удалить, пришли только ID"}

@router.message(Command("admin"))
async def admin(m: Message, state: FSMContext):
    if is_admin(m.from_user.id):
        await state.clear()
        await m.answer("Кнопки админ-панели внизу. /cancel — отмена", reply_markup=main_kb(m.from_user.id))

@router.message(F.text.in_(set(MENU.values())))
async def menu_button(m: Message, state: FSMContext):
    if is_admin(m.from_user.id):
        await state.clear()
        act = next(k for k, v in MENU.items() if v == m.text)
        await run(act, "", m, state)

@router.message(Command("cancel"))
async def cancel(m: Message, state: FSMContext):
    await state.clear()
    await m.answer("Отменено")

TEXT_NAMES = {"hello": "Приветствие", "sub": "Просьба подписаться", "nosub": "Нет подписки",
    "caption": "Подпись под фото", "empty": "Всё просмотрено", "paysupport": "Помощь с оплатой"}
LANG_NAMES = {"ru": "рус", "en": "англ"}

@router.callback_query(F.data.startswith("a:"))
async def panel(c: CallbackQuery, state: FSMContext):
    if not is_admin(c.from_user.id):
        return await c.answer()
    await c.answer()
    act, _, arg = c.data[2:].partition(":")
    await run(act, arg, c.message, state)

async def run(act, arg, m, state):
    say = m.answer
    if act == "profit":
        day = datetime.now(TZ).replace(hour=0, minute=0, second=0, microsecond=0)
        out = []
        for name, back in (("Сегодня", 0), ("7 дней", 6), ("30 дней", 29)):
            s, n = one("SELECT coalesce(sum(stars),0),count(*) FROM payments WHERE ts>=?",
                       int((day - timedelta(days=back)).timestamp()))
            out.append(f"{name}: {s} ⭐ ({n} покупок)")
        await say("\n".join(out))
    elif act == "stats":
        t = int(time.time())
        count = lambda w, *a: one("SELECT count(*) FROM users WHERE " + w, *a)[0]
        m0, m1 = (one("SELECT count(*) FROM media WHERE paid=?", p)[0] for p in (0, 1))
        await say(f"Версия кода: {VERSION}\nВсего: {count('1')}\nНовых за 24 ч: {count('joined>?', t - 86400)}\n"
                  f"За 7 дней: {count('joined>?', t - 604800)}\nЗаблокировано: {count('blocked=1')}\n"
                  f"Бесплатных файлов: {m0}\nПлатных: {m1}")
    elif act == "channels":
        lst = "\n".join(f"<code>{i}</code> {l}" for i, l in q("SELECT id,link FROM channels")) or "Пока нет"
        await say(f"Обязательные каналы:\n{lst}", reply_markup=IM(inline_keyboard=[
            [IB(text="➕ Добавить / удалить", callback_data="a:add")]]))
    elif act == "texts":
        await say("Какой текст изменить?", reply_markup=IM(inline_keyboard=[
            [IB(text=f"{TEXT_NAMES[k]} ({LANG_NAMES[l]})", callback_data=f"a:t:{l}_{k}") for l in TEXTS] for k in TEXTS["ru"]]))
    elif act == "t":
        await state.set_state(A.wait)
        await state.update_data(act="t", key=arg)
        await say("Пришли новый текст. {bot} заменится на имя бота. Чтобы вернуть стандартный, пришли -")
    else:
        await state.set_state(A.wait)
        await state.update_data(act=act)
        await say(PROMPTS[act])

@router.message(A.wait)
async def admin_input(m: Message, bot: Bot, state: FSMContext):
    if not is_admin(m.from_user.id):
        return
    d = await state.get_data()
    act, parts = d["act"], (m.text or "").split()
    await state.clear()
    try:
        if act == "block":
            uid = int(parts[0])
            if is_admin(uid):
                return await m.answer("Админа заблокировать нельзя")
            q("INSERT OR IGNORE INTO users(id,joined) VALUES(?,?)", uid, int(time.time()))
            q("UPDATE users SET blocked=1-blocked WHERE id=?", uid)
            b = one("SELECT blocked FROM users WHERE id=?", uid)[0]
            await m.answer("Заблокирован" if b else "Разблокирован")
        elif act == "admin":
            q("INSERT OR IGNORE INTO admins VALUES(?)", int(parts[0]))
            await m.answer("Админ добавлен")
            await push_admin_kb(bot, int(parts[0]))
        elif act == "add":
            cid = int(parts[0])
            if len(parts) == 1:
                q("DELETE FROM channels WHERE id=?", cid)
                return await m.answer("Канал удалён")
            if not parts[1].startswith("https://t.me/"):
                raise ValueError
            await bot.get_chat(cid)
            q("INSERT OR REPLACE INTO channels VALUES(?,?)", cid, parts[1])
            await m.answer("Канал добавлен. Бот должен быть в нём админом!")
        elif act == "t":
            if m.text == "-":
                q("DELETE FROM texts WHERE key=?", d["key"])
            elif m.text:
                q("INSERT OR REPLACE INTO texts VALUES(?,?)", d["key"], m.html_text)
            else:
                raise ValueError
            await m.answer("Текст сохранён")
        elif act == "send":
            ok = 0
            for (uid,) in q("SELECT id FROM users WHERE blocked=0"):
                try:
                    await m.copy_to(uid)
                    ok += 1
                except Exception:
                    pass
                await asyncio.sleep(0.05)
            await m.answer(f"Доставлено: {ok}")
    except Exception:
        logging.exception("admin")
        await m.answer("Не получилось, проверь данные и попробуй снова через /admin")

@router.message(Command("del"))
async def delete(m: Message):
    r = m.reply_to_message
    if is_admin(m.from_user.id) and r and (r.photo or r.video):
        f = r.photo[-1] if r.photo else r.video
        q("DELETE FROM media WHERE uid=?", f.file_unique_id)
        await m.answer("Удалено из базы")

@router.message(Command("backup"))
async def backup(m: Message):
    if m.from_user.id in OWNERS:
        await m.answer_document(FSInputFile(os.path.join(volume or ".", "bot.db")))

class Load(StatesGroup):
    free = State()
    paid = State()

@router.message(Command("add_free", "add_paid"))
async def load_start(m: Message, state: FSMContext):
    if not is_admin(m.from_user.id):
        return
    paid = m.text.startswith("/add_paid")
    await state.set_state(Load.paid if paid else Load.free)
    await m.answer(f"Пересылай фото и видео для {'ПЛАТНОГО' if paid else 'бесплатного'} раздела. "
                   "Можно сразу по 100. Когда закончишь, отправь /done")

@router.message(Command("reset"))
async def reset_seen(m: Message):
    if is_admin(m.from_user.id):
        q("DELETE FROM seen WHERE user=?", m.from_user.id)
        await m.answer("Ваша история просмотров очищена. У других пользователей ничего не изменилось")

@router.message(Command("done"))
async def load_done(m: Message, state: FSMContext):
    if not is_admin(m.from_user.id):
        return
    await state.clear()
    n = dict(q("SELECT paid,count(*) FROM media GROUP BY paid"))
    await m.answer(f"Готово. В базе бесплатных: {n.get(0, 0)}, платных: {n.get(1, 0)}")

@router.message(StateFilter(Load.free, Load.paid), F.photo | F.video)
async def load_media(m: Message, state: FSMContext):
    if is_admin(m.from_user.id):
        if not save_media(m, await state.get_state() == Load.paid.state):
            await m.reply("❌ Пропущено: видео длиннее 3 минут")

@router.message(F.photo | F.video)
async def load_hint(m: Message):
    if is_admin(m.from_user.id):
        await m.answer("Чтобы добавить в базу, сначала отправь /add_free или /add_paid")

async def push_admin_kb(bot, uid):
    try:
        await bot.send_message(uid, f"⚙️ Бот обновлён, версия {VERSION}. Админ-кнопки под клавиатурой", reply_markup=main_kb(uid))
    except Exception:
        logging.warning("Не удалось отправить админ-кнопки %s: нажмите /start и проверьте ID", uid)

async def main():
    logging.basicConfig(level=logging.INFO)
    bot = Bot(TOKEN, default=DefaultBotProperties(parse_mode="HTML"))
    dp = Dispatcher()
    dp.include_router(router)
    logging.info("ALTUSHKA BOT запущен: @%s", (await bot.me()).username)
    for uid in OWNERS | {r[0] for r in q("SELECT id FROM admins")}:
        await push_admin_kb(bot, uid)
    await check_channels(bot)
    await dp.start_polling(bot)  # накопившиеся обновления не сбрасываются

if __name__ == "__main__":
    asyncio.run(main())
