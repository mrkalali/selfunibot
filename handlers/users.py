from database import get_setting
from sqlalchemy import select
from models import ReservationGroup
from keyboards import keyboard
from permissions import Permission, allowed, DomainError
from services.common import DIGITS, identity, label, phone
from services.user_service import register, profile_name, STATUS_LABELS
from states import FORMS, Field, Form, clear, start, current, prompt, fields_for


def complete_registration(ctx, data):
    register(ctx.session, ctx.config, ctx.user, data)
    ctx.respond(
        "ثبت‌نام شما انجام شد. حساب شما در انتظار تأیید مدیر کل است.",
        keyboard(),
    )


FORMS["register"] = Form(
    "ثبت‌نام؛ پس از تکمیل فرم، درخواست برای تأیید مدیر ارسال می‌شود",
    (
        Field("first_name", "نام", lambda v, c: profile_name(v)),
        Field("last_name", "نام خانوادگی", lambda v, c: profile_name(v)),
        Field(
            "identity_number",
            "شماره دانشجویی یا پرسنلی (کد ملی وارد نکنید)",
            lambda v, c: identity(v),
        ),
        Field("phone", "شماره همراه؛ شماره را بنویسید یا مخاطب خودتان را ارسال کنید", lambda v, c: phone(v)),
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
    elif ctx.user.registration_status != 'ACTIVE':
        buttons = [('👤 وضعیت پروفایل', 'profile')]
        if ctx.user.registration_status in {'UNREGISTERED', 'REJECTED'}:
            buttons.insert(0, ('📝 تکمیل / اصلاح ثبت‌نام', 'register'))
        ctx.respond(STATUS_LABELS[ctx.user.registration_status], keyboard(buttons, home=False))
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
        if text == '/start' and ctx.user.registration_status in {'UNREGISTERED', 'REJECTED'} and not allowed(ctx.session,ctx.config,ctx.user,Permission.ADMIN):
            row = current(ctx)
            if row and row.flow == 'register':
                prompt(ctx, row)
            else:
                start(ctx,'register')
        else:
            home(ctx)
    elif text == "/myid":
        ctx.respond(f"شناسه بله شما: {ctx.user.bale_id}", keyboard())
    elif action == "profile":
        clear(ctx)
        u = ctx.user
        if u.registered:
            group = ctx.session.get(ReservationGroup, u.group_id) if u.group_id else None
            content = (
                f"{u.first_name} {u.last_name}\nشماره: {u.identity_number}\nهمراه: {u.phone}\n"
                f"گروه: {group.name if group else 'ثبت نشده'} | جنسیت: {label(u.gender)}\n"
                f"وضعیت: {STATUS_LABELS[u.registration_status]}"
            )
        else:
            content = "هنوز ثبت‌نام نکرده‌اید. اطلاعات صرفاً برای خدمات سلف و پشتیبانی ذخیره می‌شود."
        ctx.respond(content, keyboard([] if u.registered and not u.rejected else [("تکمیل / اصلاح ثبت‌نام", "register")]))
    elif action in {"register", "registerrestart"}:
        if ctx.user.registered and not ctx.user.rejected:
            raise DomainError('ثبت‌نام شما قبلاً تکمیل شده است؛ برای اصلاح مشخصات تیکت ثبت کنید.')
        if action == 'registerrestart':
            from navigation import reset
            reset(ctx)
        start(ctx, "register")
    else:
        return False
    return True


def contact_phone(ctx, contact):
    row = current(ctx)
    fields = fields_for(FORMS['register'], ctx)
    if (not row or row.flow != 'register' or row.data['step'] >= len(fields)
            or fields[row.data['step']].key != 'phone'):
        raise DomainError('مخاطب را فقط در مرحلهٔ شماره همراهِ ثبت‌نام ارسال کنید.')
    if (not isinstance(contact, dict) or type(contact.get('user_id')) is not int
            or contact['user_id'] != ctx.user.bale_id
            or not isinstance(contact.get('phone_number'), str)):
        raise DomainError('مخاطب متعلق به شما قابل تشخیص نیست؛ شماره همراه خود را دستی وارد کنید.')
    value = contact['phone_number'].translate(DIGITS)
    return phone('+' + value if value.startswith('98') and len(value) == 12 else value)
