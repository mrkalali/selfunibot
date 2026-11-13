"""Small dispatcher; handlers enqueue outputs inside the domain transaction."""

from dataclasses import dataclass

import states
import navigation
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
    remember: bool = True
    error_text: str | None = None
    route: str | None = None
    command_id: int | None = None
    start_command: bool = False
    media_job_id: int | None = None

    def respond(self, text, markup=None):
        if self.error_text:
            text = self.error_text + '\n\n────────\n\n' + text
            self.error_text = None
        navigation.show(self, text, markup, remember=self.remember)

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


def dispatch(ctx, *, action=None, text=None, image=None, contact=None):
    from handlers import admin, food, payments, reports, storage, tickets, users

    if text and text.strip() == 'شروع':
        text = '/start'
    if text and text.startswith("/"):
        command = text.split()[0].split("@")[0]
        if command in navigation.COMMANDS:
            text = command
    ctx.start_command = text == '/start'
    if ctx.user.blocked:
        raise DomainError("حساب شما غیرفعال است. با پشتیبانی دانشگاه تماس بگیرید.")
    if ctx.start_command:
        users.handle(ctx, None, text)
        return
    if navigation.handle(ctx, 'cancel' if text == '/cancel' else action):
        return
    ctx.route = action if action and action.split(':')[0] in navigation.READ_ROUTES else None
    if users.handle(ctx, action, text):
        return
    if contact is not None:
        text = users.contact_phone(ctx, contact)
    registration = states.current(ctx)
    if ctx.user.registered and not ctx.user.approved and not (registration and registration.flow == 'register'):
        from permissions import allowed, Permission, require_registered
        if not allowed(ctx.session, ctx.config, ctx.user, Permission.ADMIN):
            require_registered(ctx.user)
    if text == "/admin":
        states.clear(ctx)
        admin.dashboard(ctx)
        return
    if image:
        payments.receive_image(ctx, image)
        return
    if text is not None and action is None and states.current(ctx) is None:
        users.home(ctx)
        return
    if action and not action.startswith(("fv:", "fo:", "fb:", "fp:")):
        # Selecting navigation leaves the previous form; stale form buttons fail.
        states.clear(ctx)
    elif states.handle(ctx, text, action):
        return
    for handler in (food, payments, tickets, storage, reports, admin):
        if handler.handle(ctx, action, text):
            return
    raise DomainError('ورودی معتبر نیست؛ از دکمه‌ها استفاده کنید یا ورودی همین مرحله را دوباره بفرستید.')


def audit_label(action):
    labels = {
        "role_granted": "اعطای نقش",
        "role_revoked": "لغو نقش",
        "role_deleted": "حذف نقش",
        "role_archived": "بایگانی نقش",
        "user_deactivated": "غیرفعال‌سازی دسترسی حساب",
        "user_deleted": "حذف واقعی کاربر",
        "registration_reset": "حذف ثبت‌نام با حفظ سوابق",
        "legacy_registration_reset": "بازنشانی ثبت‌نام کاربران قبلی",
        "food_deleted": "حذف غذا",
        "food_archived": "بایگانی غذا",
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
        "user_reject": "رد ثبت‌نام",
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
