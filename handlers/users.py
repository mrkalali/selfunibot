from database import get_setting
from sqlalchemy import select
from models import ReservationGroup
from keyboards import keyboard
from permissions import Permission, allowed, DomainError
from services.common import clean, identity, label, phone
from services.user_service import register
from states import FORMS, Field, Form, clear, start


def complete_registration(ctx, data):
    register(ctx.session, ctx.config, ctx.user, data)
    ctx.respond(
        "ثبت‌نام شما انجام شد. حساب شما در انتظار تأیید مدیر کل است.",
        keyboard(),
    )


FORMS["register"] = Form(
    "ثبت‌نام یک‌باره؛ پس از تأیید، اصلاح مشخصات با مدیر است",
    (
        Field("first_name", "نام", lambda v, c: clean(v, 80, 2)),
        Field("last_name", "نام خانوادگی", lambda v, c: clean(v, 80, 2)),
        Field(
            "identity_number",
            "شماره دانشجویی یا پرسنلی (کد ملی وارد نکنید)",
            lambda v, c: identity(v),
        ),
        Field("phone", "شماره همراه", lambda v, c: phone(v)),
        Field(
            "gender",
            "جنسیت",
            choices=lambda c: (
                ("MALE", "FEMALE", "UNDISCLOSED")
                if get_setting(c.session, c.config, "allow_undisclosed_gender")
                else ("MALE", "FEMALE")
            ),
        ),
        Field(
            "category", "گروه رزروکننده", choices=lambda c: {g.code:g.name for g in c.session.scalars(select(ReservationGroup).where(ReservationGroup.active).order_by(ReservationGroup.id))}
        ),
    ),
    complete_registration,
)


def home(ctx):
    from navigation import reset
    clear(ctx)
    reset(ctx)
    ctx.route = 'home'
    buttons = [
        ("🍽 رزرو غذا", "menu:dates:0"),
        ("📅 منوی هفتگی", "week:0"),
        ("📋 رزروهای من", "mine:0"),
        ("💳 پرداخت‌ها", "mypayments:0"),
        ("🎫 پشتیبانی", "tickets:own:0"),
        ("👤 پروفایل من", "profile"),
    ]
    if allowed(ctx.session, ctx.config, ctx.user, Permission.ADMIN):
        buttons.append(("مدیریت", "admin"))
    elif ctx.user.registered and not ctx.user.approved:
        ctx.respond('حساب شما در انتظار تأیید مدیر کل است.', keyboard([('👤 وضعیت پروفایل', 'profile')], home=False))
        return
    welcome='👋 خوش آمدید'
    if ctx.user.registered:
        from bale_api import plain_text
        name=(ctx.user.first_name or '').strip()
        if 1 <= len(name) <= 80 and all(ord(c)>=32 for c in name):
            welcome += '، ' + plain_text(name)
    ctx.respond(
        f"🏠 سلف دانشگاه\n{welcome}\n⏰ رزرو فقط تا ساعت ۲۳ روز قبل؛ مبالغ به ریال.",
        keyboard(buttons, home=False, columns=2),
    )


def handle(ctx, action, text):
    if action in {"home", "cancel"} or text in {"/start", "/cancel"}:
        if text == '/start' and not ctx.user.registered and not allowed(ctx.session,ctx.config,ctx.user,Permission.ADMIN):
            start(ctx,'register')
        else:
            home(ctx)
    elif text == "/myid":
        ctx.respond(f"شناسه بله شما: {ctx.user.bale_id}", keyboard())
    elif action == "profile":
        clear(ctx)
        u = ctx.user
        if u.registered:
            content = (
                f"{u.first_name} {u.last_name}\nشماره: {u.identity_number}\nهمراه: {u.phone}\n"
                f"گروه: {ctx.session.get(ReservationGroup,u.group_id).name} | جنسیت: {label(u.gender)}\n"
                f"وضعیت: {'تأییدشده' if u.approved else 'منتظر تأیید'}"
            )
        else:
            content = "هنوز ثبت‌نام نکرده‌اید. اطلاعات صرفاً برای خدمات سلف و پشتیبانی ذخیره می‌شود."
        ctx.respond(content, keyboard([] if u.registered else [("ثبت‌نام", "register")]))
    elif action == "register":
        if ctx.user.registered:
            raise DomainError('ثبت‌نام شما قبلاً تکمیل شده است؛ برای اصلاح مشخصات تیکت ثبت کنید.')
        start(ctx, "register")
    else:
        return False
    return True
