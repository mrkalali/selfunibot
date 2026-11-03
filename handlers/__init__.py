"""Small dispatcher; handlers enqueue outputs inside the domain transaction."""

from dataclasses import dataclass

import states
from keyboards import keyboard
from models import Outbox
from permissions import DomainError
from services.common import label


@dataclass
class Context:
    session: object
    config: object
    user: object
    message_id: int | None = None
    can_edit: bool = False
    guard: object = None
    ticket_guard: int | None = None

    def respond(self, text, markup=None):
        # Keep every API message below the documented 4096-character limit.
        chunks = [text[i : i + 3500] for i in range(0, len(text), 3500)] or ["خانه"]
        for i, chunk in enumerate(chunks):
            payload = {"chat_id": self.user.chat_id, "text": chunk}
            if i == len(chunks) - 1 and markup:
                payload["reply_markup"] = markup
            method = "sendMessage"
            if self.can_edit and len(chunks) == 1:
                method = "editMessageText"
                payload["message_id"] = self.message_id
                # Explicit empty keyboard clears buttons from the previous view.
                payload.setdefault("reply_markup", {"inline_keyboard": []})
            self.can_edit = False
            self.session.add(
                Outbox(
                    method=method,
                    payload=payload,
                    actor_id=self.user.id,
                    permission=self.guard,
                    ticket_id=self.ticket_guard,
                )
            )

    def photo(self, file_id, caption):
        self.session.add(
            Outbox(
                method="sendPhoto",
                payload={
                    "chat_id": self.user.chat_id,
                    "photo": file_id,
                    "caption": caption,
                },
                actor_id=self.user.id,
                permission=self.guard,
                ticket_id=self.ticket_guard,
            )
        )


def dispatch(ctx, *, action=None, text=None, image=None):
    from handlers import admin, food, payments, tickets, users

    if ctx.user.blocked:
        raise DomainError("حساب شما غیرفعال است. با پشتیبانی دانشگاه تماس بگیرید.")
    if text and text.startswith("/"):
        text = text.split()[0].split("@")[0]
    if users.handle(ctx, action, text):
        return
    if text == "/admin":
        states.clear(ctx)
        admin.dashboard(ctx)
        return
    if image:
        payments.receive_image(ctx, image)
        return
    if action and not action.startswith(("fv:", "fo:", "fb:", "fp:")):
        # Selecting navigation leaves the previous form; stale form buttons fail.
        states.clear(ctx)
    elif states.handle(ctx, text, action):
        return
    for handler in (food, payments, tickets, admin):
        if handler.handle(ctx, action, text):
            return
    ctx.respond(
        "این گزینه منقضی شده یا پیام قابل پردازش نیست. از منو انتخاب کنید؛ /cancel برای خروج از فرم.",
        keyboard(),
    )


def audit_label(action):
    labels = {
        "role_granted": "اعطای نقش",
        "role_revoked": "لغو نقش",
        "food_saved": "ذخیره غذا",
        "menu_saved": "ذخیره منو",
        "card_configured": "تنظیم کارت",
        "setting_changed": "تغییر تنظیم",
        "broadcast_queued": "ثبت اطلاعیه",
        "collection_verified": "تأیید تحویل مسئول",
        "reservation_cancelled": "لغو رزرو",
        "refund_recorded": "ثبت بازپرداخت",
        "payment_approve": "تأیید واریز",
        "payment_approve_refund": "تأیید واریز برای بازپرداخت",
        "payment_reject": "رد رسید",
        "payment_correct": "درخواست اصلاح رسید",
        "user_approve": "تأیید ثبت‌نام",
        "user_block": "غیرفعال‌سازی کاربر",
        "user_unblock": "فعال‌سازی کاربر",
        "ticket_closed": "بستن تیکت",
        "ticket_open": "بازگشایی تیکت",
        "ticket_in_progress": "پیگیری تیکت",
        "ticket_created_for_user": "شروع مکاتبه با کاربر",
    }
    return labels.get(action, "رویداد مدیریتی")


def audit_target(value):
    from services.admin_service import EDITABLE_SETTINGS

    if value in EDITABLE_SETTINGS:
        return EDITABLE_SETTINGS[value]
    return " / ".join(label(part) for part in value.split(":"))
