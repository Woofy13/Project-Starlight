import os, asyncio, logging, threading, json, hashlib
from datetime import datetime, timezone, timedelta
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler

import asyncpg
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.error import BadRequest, TelegramError
from telegram.ext import Application, CommandHandler, CallbackQueryHandler, ContextTypes

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
log = logging.getLogger(__name__)

SGT = timezone(timedelta(hours=8))

TOKEN = os.environ["TELEGRAM_BOT_TOKEN"].strip()
CHAT_ID = os.environ["TELEGRAM_CHAT_ID"].strip()
DATABASE_URL = os.environ["DATABASE_URL"].strip()

PORT = int(os.environ.get("PORT", "10000"))
WEBHOOK_SECRET = os.environ.get("WEBHOOK_SECRET") or hashlib.sha256(TOKEN.encode()).hexdigest()[:40]
WEBHOOK_PATH = "/tg/" + WEBHOOK_SECRET
BASE_URL = (os.environ.get("RENDER_EXTERNAL_URL") or "https://project-starlight.onrender.com").rstrip("/")
WEBHOOK_URL = BASE_URL + WEBHOOK_PATH

SERVERS = {
    "mio": "Mio",
    "bo": "Bo",
    "aaryn": "Aaryn",
    "marlon": "Marlon",
    "bendur": "Bendur",
}
SERVER_ORDER = ["mio", "bo", "marlon", "aaryn", "bendur"]
BOARD_MSG_KEY = "telegram_board_message_id"


async def get_pool():
    return await asyncpg.create_pool(DATABASE_URL, min_size=1, max_size=3)


async def seed(pool):
    async with pool.acquire() as conn:
        await conn.execute(
            "ALTER TABLE server_states ADD COLUMN IF NOT EXISTS updated_by text"
        )
        for sid, name in SERVERS.items():
            await conn.execute(
                "INSERT INTO server_states (id, name, status) VALUES ($1, $2, 'off') ON CONFLICT (id) DO NOTHING",
                sid, name,
            )
        await conn.execute(
            "DELETE FROM server_states WHERE id <> ALL($1::text[])",
            list(SERVERS.keys()),
        )


async def get_board_msg_id(pool):
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT value FROM bot_config WHERE key = $1", BOARD_MSG_KEY
        )
        return int(row["value"]) if row else None


async def save_board_msg_id(pool, msg_id: int):
    async with pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO bot_config (key, value) VALUES ($1, $2) "
            "ON CONFLICT (key) DO UPDATE SET value = $2",
            BOARD_MSG_KEY, str(msg_id),
        )


async def delete_board_msg_id(pool):
    async with pool.acquire() as conn:
        await conn.execute("DELETE FROM bot_config WHERE key = $1", BOARD_MSG_KEY)


async def get_servers(pool):
    async with pool.acquire() as conn:
        return await conn.fetch("SELECT * FROM server_states")


async def set_server_state(pool, server_id: str, actor: str, turn_on: bool):
    async with pool.acquire() as conn:
        if turn_on:
            return await conn.fetchrow(
                "UPDATE server_states "
                "SET status = 'on', updated_at = NOW(), updated_by = $2 "
                "WHERE id = $1 AND status = 'off' "
                "RETURNING status, updated_at, updated_by",
                server_id, actor,
            )
        return await conn.fetchrow(
            "UPDATE server_states "
            "SET status = 'off', updated_at = NULL, updated_by = NULL "
            "WHERE id = $1 AND status = 'on' AND (updated_by = $2 OR updated_by IS NULL) "
            "RETURNING status, updated_at, updated_by",
            server_id, actor,
        )


def to_sgt(dt):
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(SGT).strftime("%I:%M %p").lstrip("0")


def display_name(user):
    if user is None:
        return "Unknown"
    return user.username or user.first_name or "Unknown"


def escape_md(text):
    for ch in ("\\", "_", "*", "`", "["):
        text = text.replace(ch, "\\" + ch)
    return text


def build_board(rows):
    sorted_rows = sorted(
        (r for r in rows if r["id"] in SERVER_ORDER),
        key=lambda r: SERVER_ORDER.index(r["id"]),
    )
    lines = []
    for r in sorted_rows:
        if r["status"] == "on":
            since = to_sgt(r["updated_at"]) or "unknown"
            by = r.get("updated_by")
            if by:
                lines.append(f"🔴 {r['name']} — In Use (by {escape_md(by)} since {since})")
            else:
                lines.append(f"🔴 {r['name']} — In Use (Since {since})")
        else:
            lines.append(f"🟢 {r['name']} — Free")
    now = datetime.now(timezone.utc)
    updated = to_sgt(now)
    return "\n".join([
        "📡 *Project Starlight — Live Status*",
        *lines,
        f"🕐 Updated: {updated}",
    ])


def build_keyboard():
    buttons = [
        InlineKeyboardButton(f"{i + 1} · {SERVERS[sid]}", callback_data=f"toggle:{sid}")
        for i, sid in enumerate(SERVER_ORDER)
    ]
    return InlineKeyboardMarkup([buttons])


def get_board_lock(application):
    lock = application.bot_data.get("board_lock")
    if lock is None:
        lock = asyncio.Lock()
        application.bot_data["board_lock"] = lock
    return lock


async def _apply_board(application, pool, rows):
    application.bot_data["servers"] = rows
    text = build_board(rows)
    markup = build_keyboard()
    board_msg_id = application.bot_data.get("board_msg_id")
    if board_msg_id is None:
        board_msg_id = await get_board_msg_id(pool)
        application.bot_data["board_msg_id"] = board_msg_id

    if board_msg_id is not None:
        try:
            await application.bot.edit_message_text(
                chat_id=CHAT_ID,
                message_id=board_msg_id,
                text=text,
                parse_mode="Markdown",
                reply_markup=markup,
            )
            return
        except BadRequest as e:
            if "not modified" in str(e).lower():
                return
            log.warning("Board edit failed, recreating card: %s", e)
            try:
                await application.bot.delete_message(
                    chat_id=CHAT_ID, message_id=board_msg_id
                )
            except TelegramError as de:
                log.warning("Could not delete old card %s: %s", board_msg_id, de)
            await delete_board_msg_id(pool)
            application.bot_data["board_msg_id"] = None

    msg = await application.bot.send_message(
        chat_id=CHAT_ID,
        text=text,
        parse_mode="Markdown",
        reply_markup=markup,
    )
    if not msg or not msg.message_id:
        return
    await save_board_msg_id(pool, msg.message_id)
    application.bot_data["board_msg_id"] = msg.message_id
    try:
        await application.bot.pin_chat_message(
            chat_id=CHAT_ID, message_id=msg.message_id, disable_notification=True
        )
    except TelegramError as pe:
        log.warning("Could not pin card %s: %s", msg.message_id, pe)


async def send_or_update_board(application, pool, rows=None):
    async with get_board_lock(application):
        if rows is None:
            rows = [dict(r) for r in await get_servers(pool)]
        await _apply_board(application, pool, rows)


async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if str(update.effective_chat.id) != CHAT_ID:
        return
    await send_or_update_board(context.application, context.bot_data["pool"])


async def callback_toggle(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if str(update.effective_chat.id) != CHAT_ID:
        return
    query = update.callback_query
    server_id = query.data.replace("toggle:", "")
    actor = display_name(update.effective_user)
    app = context.application
    pool = context.bot_data["pool"]

    async with get_board_lock(app):
        rows = app.bot_data.get("servers")
        if rows is None:
            rows = [dict(r) for r in await get_servers(pool)]
            app.bot_data["servers"] = rows

        current = next((r for r in rows if r["id"] == server_id), None)
        if current is None:
            await query.answer()
            return

        owner = current.get("updated_by")
        if current["status"] == "on" and owner is not None and owner != actor:
            since = to_sgt(current["updated_at"]) or "unknown"
            await query.answer(
                text=f"{current['name']} is in use by {owner} since {since}",
                show_alert=True,
            )
            return

        answer_task = asyncio.create_task(query.answer())

        turning_on = current["status"] != "on"
        now = datetime.now(timezone.utc)
        optimistic = []
        for r in rows:
            d = dict(r)
            if d["id"] == server_id:
                if turning_on:
                    d["status"] = "on"
                    d["updated_at"] = now
                    d["updated_by"] = actor
                else:
                    d["status"] = "off"
                    d["updated_at"] = None
                    d["updated_by"] = None
            optimistic.append(d)

        try:
            await _apply_board(app, pool, optimistic)
        except TelegramError as e:
            log.warning("Could not push optimistic board for %s: %s", server_id, e)

        try:
            await answer_task
        except TelegramError:
            pass

        try:
            saved = await set_server_state(pool, server_id, actor, turning_on)
        except Exception as e:
            log.error("Failed to save toggle for %s: %s", server_id, e)
            saved = None

        if saved is None:
            fresh = [dict(r) for r in await get_servers(pool)]
            await _apply_board(app, pool, fresh)
            return

        for d in app.bot_data.get("servers", []):
            if d["id"] == server_id:
                d["status"] = saved["status"]
                d["updated_at"] = saved["updated_at"]
                d["updated_by"] = saved["updated_by"]
                break


class WebhookHandler(BaseHTTPRequestHandler):
    application = None
    loop = None
    ready = False
    webhook_path = "/"
    secret = ""

    def _send(self, code, body=b"ok"):
        self.send_response(code)
        self.send_header("Content-Type", "text/plain")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def do_GET(self):
        self._send(200)

    do_HEAD = do_GET
    do_PUT = do_GET
    do_DELETE = do_GET
    do_OPTIONS = do_GET
    do_PATCH = do_GET

    def do_POST(self):
        if self.path.split("?", 1)[0] != self.webhook_path:
            self._send(404)
            return
        if self.secret and self.headers.get("X-Telegram-Bot-Api-Secret-Token") != self.secret:
            self._send(403)
            return
        if not self.ready:
            self._send(503)
            return
        try:
            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(length) if length else b"{}"
            update = Update.de_json(json.loads(raw), self.application.bot)
        except Exception:
            log.exception("Malformed webhook update")
            self._send(200)
            return
        if update is not None:
            try:
                asyncio.run_coroutine_threadsafe(
                    self.application.update_queue.put(update), self.loop
                )
            except Exception:
                log.exception("Failed to enqueue update")
                self._send(503)
                return
        self._send(200)

    def log_message(self, *a):
        pass


def start_http_server(app, loop):
    WebhookHandler.application = app
    WebhookHandler.loop = loop
    WebhookHandler.webhook_path = WEBHOOK_PATH
    WebhookHandler.secret = WEBHOOK_SECRET
    WebhookHandler.ready = False
    server = ThreadingHTTPServer(("0.0.0.0", PORT), WebhookHandler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


async def reset_all_servers(pool):
    async with pool.acquire() as conn:
        await conn.execute(
            "UPDATE server_states SET status = 'off', updated_at = NULL, updated_by = NULL"
        )


async def daily_reset_loop(app, pool):
    while True:
        now = datetime.now(SGT)
        target = now.replace(hour=5, minute=0, second=0, microsecond=0)
        if now >= target:
            target += timedelta(days=1)
        await asyncio.sleep((target - now).total_seconds())
        log.info("Daily reset: setting all servers to free")
        await reset_all_servers(pool)
        await send_or_update_board(app, pool)


async def post_init(app: Application):
    pool = await get_pool()
    app.bot_data["pool"] = pool
    await seed(pool)
    try:
        await send_or_update_board(app, pool)
    except Exception:
        log.exception("Initial board render failed; will retry on next click")
    asyncio.create_task(daily_reset_loop(app, pool))


def main():
    app = Application.builder().token(TOKEN).updater(None).build()
    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("status", cmd_start))
    app.add_handler(CallbackQueryHandler(callback_toggle, pattern="^toggle:"))

    loop = asyncio.get_event_loop()
    server = start_http_server(app, loop)
    log.info("Listening on port %s, webhook target %s", PORT, WEBHOOK_URL)

    async def run():
        await app.initialize()
        await post_init(app)
        await app.start()
        WebhookHandler.ready = True
        await app.bot.set_webhook(
            url=WEBHOOK_URL,
            secret_token=WEBHOOK_SECRET,
            allowed_updates=["message", "callback_query"],
            drop_pending_updates=False,
        )
        log.info("Webhook registered; bot is live")
        await asyncio.Event().wait()

    try:
        loop.run_until_complete(run())
    except (KeyboardInterrupt, SystemExit):
        log.info("Stopping")
    finally:
        server.shutdown()
        try:
            loop.run_until_complete(app.stop())
            loop.run_until_complete(app.shutdown())
        except Exception:
            log.exception("Error during shutdown")


if __name__ == "__main__":
    asyncio.set_event_loop(asyncio.new_event_loop())
    main()
