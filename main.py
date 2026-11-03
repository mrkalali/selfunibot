"""Run with python main.py; initialize offline with --init-db."""

import argparse
import asyncio
import logging
import sys
from contextlib import contextmanager
from datetime import timedelta

from sqlalchemy import delete, select
from sqlalchemy.exc import IntegrityError

from bale_api import BaleClient, BaleError
from config import Config
from database import Database, put_setting
from handlers import Context, dispatch
from keyboards import keyboard
from models import Conversation, Outbox, Setting, User, utcnow
from permissions import DomainError, allowed
from services.payment_service import eligible_payment
from services.reservation_service import expire_holds
from services.ticket_service import accessible
from services.user_service import identify

log = logging.getLogger("selfunibot")


def cursor(session):
    row = session.get(Setting, "poll_offset")
    return row.value if row else 0


def event_from(update):
    """Only authenticated sender fields; never forward_from, text IDs or bot authors."""
    callback = update.get("callback_query")
    message = (
        callback.get("message", {})
        if isinstance(callback, dict)
        else update.get("message", {})
    )
    if not isinstance(message, dict):
        return None
    sender = (
        callback.get("from", {})
        if isinstance(callback, dict)
        else message.get("from", {})
    )
    chat = message.get("chat", {})
    if not isinstance(sender, dict) or not isinstance(chat, dict):
        return None
    sender_id = sender.get("id")
    if (
        type(sender_id) is not int
        or not 0 < sender_id < 2**52
        or sender.get("is_bot")
        or chat.get("type") != "private"
        or chat.get("id") != sender_id
        or message.get("sender_chat")
    ):
        return None
    action = callback.get("data") if callback else None
    if action is not None and (
        not isinstance(action, str) or len(action.encode()) > 64
    ):
        return None
    return {
        "sender_id": sender_id,
        "chat_id": chat["id"],
        "message": message,
        "action": action,
        "callback_id": str(callback.get("id", "")) if callback else None,
        "text": message.get("text") if not callback else None,
        "can_edit": bool(callback and message.get("text")),
    }


class Application:
    def __init__(self, config, db, api):
        self.config, self.db, self.api = config, db, api

    async def process_update(self, update):
        update_id = update.get("update_id")
        if type(update_id) is not int or update_id < 0:
            raise BaleError()
        with self.db.transaction() as s:
            if update_id < cursor(s):
                return
        event = event_from(update)
        image = None
        input_error = None
        if event and event["callback_id"]:
            try:
                await self.api.call(
                    "answerCallbackQuery", callback_query_id=event["callback_id"]
                )
            except BaleError:
                pass  # Every result/error is also sent in chat.
        if event and not event["callback_id"] and event["message"].get("photo"):
            try:
                with self.db.transaction() as s:
                    user = identify(s, event["sender_id"], event["chat_id"])
                    state = s.get(Conversation, user.id)
                    if (
                        not state
                        or state.flow != "receipt"
                        or state.expires_at <= utcnow()
                    ):
                        raise DomainError(
                            "ابتدا پرداخت را از «رزروهای من» انتخاب کنید."
                        )
                    eligible_payment(s, user, state.data["payment_id"])
                photos = event["message"]["photo"]
                photo = max(
                    photos, key=lambda p: p.get("width", 0) * p.get("height", 0)
                )
                file_id = photo["file_id"]
                if not isinstance(file_id, str) or len(file_id) > 512:
                    raise DomainError("تصویر معتبر نیست.")
                digest = await self.api.receipt(file_id, self.config.receipt_max_bytes)
                image = {
                    "file_id": file_id,
                    "hash": digest,
                    "tracking": event["message"].get("caption"),
                }
            except DomainError as error:
                input_error = str(error)
            except BaleError:
                input_error = "دریافت تصویر از بله ناموفق بود. لطفاً همین تصویر را دوباره ارسال کنید."
            except (KeyError, TypeError, ValueError):
                input_error = "قالب تصویر معتبر نیست. رسید را به صورت عکس ارسال کنید."
        with self.db.transaction() as s:
            if update_id < cursor(s):
                return
            if event:
                user = identify(s, event["sender_id"], event["chat_id"])
                ctx = Context(
                    s,
                    self.config,
                    user,
                    event["message"].get("message_id"),
                    event["can_edit"],
                )
                try:
                    with s.begin_nested():
                        if input_error:
                            raise DomainError(input_error)
                        dispatch(
                            ctx, action=event["action"], text=event["text"], image=image
                        )
                except (DomainError, IntegrityError, ValueError, IndexError) as error:
                    # A savepoint rolls back ALL business mutations and messages;
                    # an error reply and the update offset are committed together.
                    ctx.guard, ctx.ticket_guard, ctx.can_edit = None, None, False
                    text = (
                        str(error)
                        if isinstance(error, DomainError)
                        else "اطلاعات نامعتبر یا تکراری است. لطفاً ورودی را بررسی کنید."
                    )
                    ctx.respond(text, keyboard([("انصراف", "cancel")]))
            put_setting(s, "poll_offset", update_id + 1)

    def maintain(self):
        with self.db.transaction() as s:
            expire_holds(s)
            s.execute(delete(Conversation).where(Conversation.expires_at <= utcnow()))
            # Remove successfully delivered private payloads after seven days.
            s.execute(
                delete(Outbox).where(Outbox.sent_at < utcnow() - timedelta(days=7))
            )

    async def deliver(self, limit=20):
        for _ in range(limit):
            with self.db.transaction() as s:
                row = s.scalar(
                    select(Outbox)
                    .where(
                        Outbox.sent_at.is_(None),
                        Outbox.failed.is_(False),
                        Outbox.available_at <= utcnow(),
                    )
                    .order_by(Outbox.id)
                    .limit(1)
                )
                if row is None:
                    return
                if row.actor_id:
                    actor = s.get(User, row.actor_id)
                    try:
                        if row.permission and not allowed(
                            s, self.config, actor, row.permission
                        ):
                            raise DomainError("دسترسی لغو شده است.")
                        if row.ticket_id:
                            accessible(s, self.config, actor, row.ticket_id)
                    except DomainError:
                        row.failed = True
                        continue
                row_id, method, payload = row.id, row.method, dict(row.payload)
            error = None
            try:
                try:
                    await self.api.call(method, **payload)
                except BaleError as exc:
                    if method == "editMessageText" and exc.unchanged:
                        pass
                    elif method == "editMessageText" and exc.code in {400, 404}:
                        payload.pop("message_id", None)
                        await self.api.call("sendMessage", **payload)
                    else:
                        raise
            except BaleError as exc:
                error = exc
            with self.db.transaction() as s:
                row = s.get(Outbox, row_id)
                row.attempts += 1
                if error is None:
                    row.sent_at = utcnow()
                else:
                    row.failed = (
                        error.code in {400, 401, 403, 404} or row.attempts >= 12
                    )
                    row.available_at = utcnow() + timedelta(
                        seconds=max(error.retry_after, min(3600, 2**row.attempts))
                    )
                    log.warning(
                        "notification_failure outbox=%s code=%s final=%s",
                        row_id,
                        error.code,
                        row.failed,
                    )
            await asyncio.sleep(0.06)

    async def run(self):
        me = await self.api.call("getMe")
        if not isinstance(me, dict):
            raise BaleError()
        log.info("bot_connected id=%s", me.get("id"))
        webhook = await self.api.call("getWebhookInfo")
        if webhook and webhook.get("url"):
            raise ValueError(
                "وب‌هوک فعال است؛ برای تغییر به دریافت دوره‌ای با گزینه --delete-webhook اجرا کنید."
            )
        delay = 1
        while True:
            try:
                self.maintain()
                await self.deliver()
                with self.db.transaction() as s:
                    offset = cursor(s)
                updates = await self.api.call(
                    "getUpdates", offset=offset, limit=50, timeout=20
                )
                if not isinstance(updates, list):
                    raise BaleError()
                for update in sorted(updates, key=lambda u: u["update_id"]):
                    await self.process_update(update)
                await self.deliver()
                delay = 1
            except BaleError as error:
                if error.code in {401, 409}:
                    raise ValueError(
                        "توکن نامعتبر است یا نمونه دیگری از ربات در حال دریافت پیام است."
                    ) from None
                log.warning("poll_failure code=%s retry=%s", error.code, delay)
                await asyncio.sleep(max(delay, min(error.retry_after, 60)))
                delay = min(30, delay * 2)
            except Exception as error:
                # No exception values/traceback: drivers may include private SQL
                # parameters or token-bearing URLs. Do not acknowledge a failed update.
                if isinstance(error, ValueError):
                    raise
                log.error("processing_failure type=%s", type(error).__name__)
                await asyncio.sleep(5)


@contextmanager
def single_instance(db):
    path = db.engine.url.database
    if not path or path == ":memory:":
        raise ValueError("برای اجرای ربات، پایگاه داده باید فایل پایدار داشته باشد.")
    with open(str(path) + ".lock", "a+b") as lock:
        try:
            if sys.platform == "win32":
                import msvcrt

                lock.seek(0)
                if not lock.read(1):
                    lock.write(b"0")
                    lock.flush()
                lock.seek(0)
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise ValueError(
                "نمونه دیگری از ربات با این پایگاه داده در حال اجرا است."
            ) from None
        yield


async def run(config, db, delete_webhook=False):
    api = BaleClient(config.bot_token)
    try:
        if delete_webhook:
            await api.call("deleteWebhook")
        await Application(config, db, api).run()
    finally:
        await api.close()


def main():
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description="ربات سلف دانشگاه برای بله")
    parser.add_argument(
        "--init-db", action="store_true", help="ساخت پایگاه داده بدون اتصال به بله"
    )
    parser.add_argument(
        "--delete-webhook",
        action="store_true",
        help="حذف وب‌هوک قبلی و اجرای دریافت دوره‌ای",
    )
    args = parser.parse_args()
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s"
    )
    for name in ("httpx", "httpcore"):
        logging.getLogger(name).setLevel(logging.CRITICAL)
    try:
        config = Config.load()
        db = Database(config)
        if not config.super_admin_ids:
            log.warning(
                "هیچ مدیر کلی تنظیم نشده است؛ شناسه خود را با /myid دریافت و در سرور تنظیم کنید."
            )
        with single_instance(db):
            db.initialize()
            if args.init_db:
                print('پایگاه داده آماده شد؛ مهاجرت لازم با پشتیبان انجام شد.')
                return 0
            asyncio.run(run(config, db, args.delete_webhook))
    except (ValueError, BaleError) as error:
        log.error("%s", str(error))
        return 1
    except KeyboardInterrupt:
        log.info("ربات متوقف شد.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
