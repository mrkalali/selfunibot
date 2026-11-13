"""Run with python main.py; initialize offline with --init-db."""

import argparse
import asyncio
import logging
import sys
import navigation
from contextlib import contextmanager
from datetime import timedelta

from sqlalchemy import delete, select
from sqlalchemy.exc import IntegrityError

from bale_api import BaleClient, BaleError, receipt_attachment
from config import Config
from database import Database, put_setting
from handlers import Context, dispatch
from models import Conversation, Navigation, ProcessedCallback, Outbox, Payment, Setting, User, utcnow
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
    if callback and (not isinstance(callback.get('id'), str)
                     or not 1 <= len(callback['id']) <= 256
                     or type(message.get('message_id')) is not int
                     or not isinstance(message.get('from'), dict)
                     or message['from'].get('is_bot') is not True):
        return None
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
        self._lock = asyncio.Lock()

    async def process_update(self, update):
        async with self._lock:
            await self._process_update(update)

    async def _process_update(self, update):
        update_id = update.get("update_id")
        if type(update_id) is not int or update_id < 0:
            raise BaleError()
        with self.db.transaction() as s:
            if update_id < cursor(s):
                return
        event = event_from(update)
        image = None
        input_error = None
        callback_feedback = None
        if event and not event["callback_id"] and any(event["message"].get(k) for k in ('photo', 'document')):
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
                attachment = receipt_attachment(event['message'], self.config.receipt_max_bytes)
                digest = await self.api.receipt(attachment['file_id'], self.config.receipt_max_bytes)
                image = {
                    **attachment,
                    "hash": digest,
                    "analysis": getattr(digest,'analysis',{'status':'unavailable','amount':None,'confidence':None,'cards':[]}),
                    "description": event["message"].get("caption"),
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
                if not event['callback_id']:
                    if navigation.cleanup_candidate(event):
                        ctx.command_id = event['message']['message_id']
                    else:
                        navigation.set_tail(s, user.id, False)
                callback_id = event['callback_id']
                if callback_id and s.get(ProcessedCallback, callback_id):
                    put_setting(s, 'poll_offset', update_id + 1)
                    return
                if callback_id:
                    s.add(ProcessedCallback(callback_id=callback_id))
                try:
                    with s.begin_nested():
                        if input_error:
                            raise DomainError(input_error)
                        action = navigation.resolve(ctx, event['action']) if callback_id else None
                        dispatch(
                            ctx, action=action, text=event["text"], image=image,
                            contact=event['message'].get('contact') if not callback_id else None,
                        )
                except (DomainError, IntegrityError, ValueError, IndexError) as error:
                    # A savepoint rolls back ALL business mutations and messages;
                    # an error reply and the update offset are committed together.
                    ctx.guard, ctx.ticket_guard = None, None
                    text = (
                        str(error)
                        if isinstance(error, DomainError)
                        else "اطلاعات نامعتبر یا تکراری است. لطفاً ورودی را بررسی کنید."
                    )
                    callback_feedback = text
                    # A stale click must not invalidate the new menu's buttons.
                    if text != navigation.STALE or not callback_id or callback_id.startswith('1'):
                        navigation.error(ctx, text)
                    elif not navigation.get(ctx).view or navigation.get(ctx).updated_at + navigation.TTL <= utcnow():
                        navigation.reset(ctx)
                        navigation.error(ctx, text)
            put_setting(s, "poll_offset", update_id + 1)
        if event and event['callback_id']:
            try:
                await self.api.call('answerCallbackQuery', callback_query_id=event['callback_id'],
                                    **({'text': callback_feedback[:200]} if callback_feedback else {}))
            except BaleError:
                pass

    def maintain(self):
        with self.db.transaction() as s:
            from services.storage_service import monitor_storage
            monitor_storage(s, self.config)
            expire_holds(s)
            s.execute(delete(Conversation).where(Conversation.expires_at <= utcnow()))
            s.execute(delete(ProcessedCallback).where(ProcessedCallback.created_at < utcnow()-timedelta(days=7)))
            for nav in s.scalars(select(Navigation).where(Navigation.updated_at < utcnow()-navigation.TTL)):
                nav.view, nav.history = {}, []
            # Remove successfully delivered private payloads after seven days.
            s.execute(
                delete(Outbox).where(Outbox.sent_at < utcnow() - timedelta(days=7))
            )

    async def deliver(self, limit=20):
        async with self._lock:
            await self._deliver(limit)

    async def _deliver(self, limit):
        for _ in range(limit):
            with self.db.transaction() as s:
                cooldown = s.get(Setting,'bale_delivery_after')
                if cooldown and cooldown.value > utcnow().timestamp():
                    return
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
                if row.method == 'navigation':
                    nav = s.get(Navigation, row.actor_id)
                    if not nav or row.payload['token'] != nav.view.get('token'):
                        if row.payload.get('_command_id') and not row.payload.get('_command_done') and not row.payload.get('_start'):
                            # Rapid commands can supersede a menu before delivery,
                            # but each disposable input still needs one cleanup.
                            row.method = 'cleanupCommand'
                            row.payload = {'chat_id': row.payload['chat_id'],
                                           'message_id': row.payload['_command_id']}
                            row.permission, row.ticket_id = None, None
                        else:
                            row.failed = True  # Superseded UI, never deliver it.
                            continue
                    if row.method == 'navigation' and row.payload.get('_after_media'):
                        media = s.get(Outbox, row.payload['_after_media'])
                        if media and not media.sent_at and not media.failed:
                            row.available_at = max(media.available_at, utcnow() + timedelta(seconds=1))
                            continue
                        if (not media or media.failed) and not row.payload.get('_media_error'):
                            warning = '⚠️ نمایش تصویر رسید انجام نشد یا نتیجهٔ ارسال نامشخص است. برای تلاش دوباره، رسید را از فهرست باز کنید.\n\n'
                            row.payload = {**row.payload, 'text':warning + row.payload['text'], '_media_error':True}
                            nav.view = {**nav.view, 'text':warning + nav.view['text']}
                if row.actor_id:
                    actor = s.get(User, row.actor_id)
                    try:
                        if not actor or actor.blocked:
                            raise DomainError('حساب غیرفعال است.')
                        if row.permission and not allowed(
                            s, self.config, actor, row.permission
                        ):
                            raise DomainError("دسترسی لغو شده است.")
                        if row.ticket_id:
                            accessible(s, self.config, actor, row.ticket_id)
                    except DomainError:
                        if row.method == 'navigation' and row.payload.get('_command_id') and not row.payload.get('_command_done') and not row.payload.get('_start'):
                            row.method = 'cleanupCommand'
                            row.payload = {'chat_id': row.payload['chat_id'],
                                           'message_id': row.payload['_command_id']}
                            row.permission, row.ticket_id = None, None
                        elif row.method != 'cleanupCommand':
                            row.failed = True
                            continue
                row_id, method, payload, actor_id = row.id, row.method, dict(row.payload), row.actor_id
                notification = method=='sendMessage' and bool(payload.get('_open'))
                if notification:
                    recipient = s.scalar(select(User).where(User.chat_id==payload['chat_id']))
                    from services.admin_service import announcement_recipient
                    if (not recipient or recipient.blocked or
                        (payload.get('_group') and not announcement_recipient(s,self.config,recipient,payload['_group']))):
                        row.failed=True
                        continue
                    if payload.get('_sending_notice'):
                        row.failed=True
                        log.warning('notification_delivery_unknown outbox=%s',row.id)
                        continue
                    row.payload = {**row.payload,'_sending_notice':True}
                    payload = {k:v for k,v in payload.items() if not k.startswith('_')}
                receipt_id = payload.pop('_receipt_payment_id', None)
                receipt_media = receipt_id is not None and bool(payload.get('_navigation_token'))
                if receipt_media:
                    token = payload.pop('_navigation_token')
                    nav = s.get(Navigation, actor_id)
                    if not nav or nav.view.get('token') != token or payload.pop('_sending_media', False):
                        row.failed = True
                        continue
                    row.payload = {**row.payload, '_sending_media':True}
                if receipt_id:
                    payment = s.get(Payment, receipt_id)
                    if not payment or not payment.receipt_file_id or payment.receipt_file_id != payload.get('photo', payload.get('document')):
                        row.failed = True
                        continue
                if method in {'sendMessage', 'sendPhoto', 'sendDocument'}:
                    # Even a timed-out send may have reached Bale below the UI.
                    recipient = s.scalar(select(User).where(User.chat_id == payload.get('chat_id')))
                    if recipient:
                        navigation.set_tail(s, recipient.id, False)
            error = None
            message_id = None
            try:
                if method == 'navigation':
                    message_id = await navigation.deliver(self.api, self.db, row_id, actor_id, payload)
                elif method == 'cleanupCommand':
                    removed = await navigation.cleanup_user_message(self.api, self.db, **payload)
                    if not removed:
                        with self.db.transaction() as s:
                            navigation.set_tail(s, actor_id, False)
                else:
                    result = await self.api.call(method, **payload)
                    if notification or receipt_media:
                        if not isinstance(result,dict) or type(result.get('message_id')) is not int:
                            raise BaleError(ambiguous=True)
                        message_id=result['message_id']
            except BaleError as exc:
                error = exc
            with self.db.transaction() as s:
                row = s.get(Outbox, row_id)
                row.attempts += 1
                if error is None:
                    row.sent_at = utcnow()
                    if notification or receipt_media:
                        row.payload={**row.payload,'_delivered_message_id':message_id,
                                     '_sending_notice' if notification else '_sending_media':False}
                    if method == 'navigation':
                        s.get(Navigation, actor_id).message_id = message_id
                else:
                    if notification or receipt_media:
                        unknown = error.ambiguous or error.code==0 or error.code>=500
                        row.payload={**row.payload,'_sending_notice' if notification else '_sending_media':unknown}
                        error.ambiguous = unknown
                    row.failed = (
                        error.ambiguous or error.unsupported
                        or error.code in {400, 401, 403, 404, 405, 501} or row.attempts >= 12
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
                    if error.code==429:
                        put_setting(s,'bale_delivery_after',row.available_at.timestamp())
            if error is None and method == 'navigation' and (payload.get('_start_ids') or payload.get('_after_media')):
                await navigation.finish_start(self.api, self.db, row_id, actor_id, message_id)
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
