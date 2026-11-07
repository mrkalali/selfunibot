from types import SimpleNamespace
from sqlalchemy import and_, func, or_, select

from database import get_setting
from handlers.food import page_buttons
from keyboards import keyboard
from models import Conversation, Food, MealMenu, Outbox, Payment, PaymentCard, Receipt, Reservation, User
from models import PaymentStatus as PS
from permissions import DomainError, Permission, require
from services import payment_service as service
from services.common import clean, fmt, label, money, number, parse_date
from states import FORMS, Field, Form, clear, current, start


def card_text(card, amount):
    return (
        f"مبلغ دقیق: {money(amount)}\nکارت مقصد: {card.number}\nبه نام: {card.holder}\n"
        f"بانک: {card.bank}\n{card.instructions}\n"
        "پس از واریز، رسید تصویری یا متنی را ارسال کنید. رسید به‌تنهایی اثبات وصول وجه نیست؛ مدیر مالی واریز را بررسی می‌کند."
    )


def complete_review(ctx, data):
    service.review(
        ctx.session,
        ctx.config,
        ctx.user,
        data["payment_id"],
        data["decision"],
        data.get("reason", ""),
        refund_only=data.get("refund_only", False),
    )
    ctx.respond(
        "نتیجه بررسی ثبت و اعلان کاربر در صف ارسال قرار گرفت.", keyboard(back="queue:0")
    )


def complete_card(ctx, data):
    card = service.configure_card(
        ctx.session,
        ctx.config,
        ctx.user,
        data["number"],
        data["holder"],
        data["bank"],
        active=data["active"] == "true",
        title=data["title"], card_id=data.get("card_id"),
    )
    ctx.respond(
        f"اطلاعات کارت مقصد ذخیره شد. شماره رکورد: {card.id}", keyboard(back="admin")
    )


def complete_refund(ctx, data):
    service.mark_refunded(ctx.session, ctx.config, ctx.user, data["payment_id"])
    ctx.respond("انجام بازپرداخت ثبت شد.", keyboard(back="refunds:0"))


FORMS["review_approve"] = Form(
    "تأیید وصول وجه پس از بررسی مستقل حساب بانکی",
    (),
    complete_review,
    Permission.PAYMENTS,
)
FORMS["review_reject"] = Form(
    "رد رسید / درخواست اصلاح",
    (Field("reason", "دلیل رد یا دستور اصلاح", lambda v, c: clean(v, 800, 3)),),
    complete_review,
    Permission.PAYMENTS,
)
FORMS["refund"] = Form(
    "تأیید انجام بازپرداخت؛ انتقال باید قبلاً خارج از ربات انجام شده باشد",
    (),
    complete_refund,
    Permission.PAYMENTS,
)
FORMS["card"] = Form(
    "تنظیم کارت مقصد؛ برای رزروهای جدید",
    (
        Field("number", "شماره کارت ۱۶ رقمی؛ بدون رمز یا کد امنیتی", lambda v,c:service.normalize_card(v)),
        Field("holder", "نام صاحب کارت", lambda v, c: clean(v, 120)),
        Field("bank", "نام بانک؛ استعلام خودکار بانک و مالک فعال نیست", lambda v, c: clean(v, 80)),
        Field("title", "عنوان کارت", lambda v, c: clean(v, 80)),
        Field("active", "کارت برای رزروهای جدید فعال باشد؟", choices=("true", "false")),
    ),
    complete_card,
    Permission.CARDS,
)


def receive_image(ctx, image):
    row = current(ctx)
    if not row or row.flow != "receipt":
        raise DomainError(
            "ابتدا از «رزروهای من»، پرداخت و سپس ارسال رسید را انتخاب کنید."
        )
    p = service.submit_receipt(
        ctx.session,
        ctx.config,
        ctx.user,
        row.data["payment_id"],
        image["file_id"],
        image["hash"],
        image.get("tracking"),
        **{k: image.get(k) for k in ('file_name', 'mime_type', 'file_size')},
        kind=image.get('kind', 'photo'),
    )
    clear(ctx)
    ctx.respond(
        f"✅ رسید پرداخت {p.id} در صف بررسی ثبت شد.\nترتیب ارسال رسید، تأیید پرداخت یا ظرفیت نهایی را تضمین نمی‌کند.",
        keyboard(back=f"rv:{p.reservation_id}"),
    )


def receive_text(ctx, data):
    p = service.submit_receipt(ctx.session, ctx.config, ctx.user, data['payment_id'],
        None, None, data['tracking'], kind='text', paid_amount=data['amount'],
        paid_on=data['paid_on'], description=None if data['description'] == '-' else data['description'])
    ctx.respond(f'✅ رسید متنی پرداخت {p.id} در صف بررسی مدیر مالی ثبت شد.', keyboard(back=f'rv:{p.reservation_id}'))


FORMS['text_receipt'] = Form('📝 رسید متنی؛ تأیید نهایی با مدیر مالی است', (
    Field('tracking', 'شماره پیگیری / مرجع پرداخت (۳ تا ۶۴ رقم یا حرف لاتین)', lambda v,c: clean(v,64,3)),
    Field('amount', 'مبلغ پرداخت به ریال', lambda v,c: number(v,1)),
    Field('paid_on', 'تاریخ پرداخت؛ شمسی مانند ۱۴۰۵/۰۸/۱۲', lambda v,c: parse_date(v).isoformat()),
    Field('description', 'توضیح اختیاری؛ برای رد کردن «-» بفرستید', lambda v,c: clean(v,800)),
), receive_text)


def show_review(ctx, payment_id):
    require(ctx.session, ctx.config, ctx.user, Permission.PAYMENTS)
    ctx.guard = Permission.PAYMENTS
    p = ctx.session.get(Payment, payment_id)
    receipt = ctx.session.get(Receipt, payment_id)
    if not p or not p.submitted_at:
        raise DomainError("رسید پیدا نشد.")
    u, r = (
        ctx.session.get(User, p.user_id),
        ctx.session.get(Reservation, p.reservation_id),
    )
    m = ctx.session.get(MealMenu, r.menu_id)
    position = ctx.session.scalar(
        select(func.count(Payment.id)).where(
            Payment.status == PS.SUBMITTED,
            or_(
                Payment.submitted_at < p.submitted_at,
                and_(Payment.submitted_at == p.submitted_at, Payment.id <= p.id),
            ),
        )
    )
    gender = (
        label(r.gender)
        if get_setting(ctx.session, ctx.config, "gender_reports")
        else "نمایش غیرفعال است"
    )
    content = (
        f"رسید {p.id} | جایگاه صف: {position if p.status == PS.SUBMITTED else 'بررسی‌شده'}\n"
        f"{u.first_name} {u.last_name}\nگروه: {r.group_name or label(r.category)} | جنسیت: {gender}\n"
        f"شماره دانشجویی/پرسنلی: {u.identity_number}\nغذا: {r.food_name or ctx.session.get(Food, m.food_id).name}\n"
        f"{fmt(m.meal_date, ctx.config.tz)} — {label(m.meal)}\n{money(p.expected_amount)}\n"
        f"ثبت رسید: {fmt(p.submitted_at, ctx.config.tz)}\nوضعیت: {label(p.status)}\nوضعیت رزرو: {label(r.status)}\n"
        f"شماره پیگیری: {p.tracking_number or 'ثبت نشده'}"
    )
    if service.duplicate_warning(ctx.session, ctx.config, ctx.user, p):
        content += "\n⚠️ تصویر یا شماره پیگیری مشابه وجود دارد؛ این هشدار به معنی اثبات تقلب نیست."
    if p.reviewed_by:
        content += f"\nشماره مدیر بررسی‌کننده: {p.reviewed_by}\nزمان بررسی: {fmt(p.reviewed_at, ctx.config.tz)}"
    if p.rejection_reason:
        content += "\nدلیل: " + p.rejection_reason
    buttons = []
    if p.status == PS.SUBMITTED:
        buttons = [
            ("واریز را در حساب بررسی کردم؛ تأیید", f"pa:{p.id}"),
            ("رد رسید", f"pr:{p.id}"),
            ("درخواست اصلاح", f"pc:{p.id}"),
            ("واریز وصول شده؛ فقط برای بازپرداخت", f"pf:{p.id}"),
        ]
    if p.needs_refund and not p.refunded_at:
        buttons.append(("بازپرداخت انجام شد", f"refund:{p.id}"))
    if receipt and receipt.kind == 'text':
        content += f'\nرسید متنی | مبلغ اظهارشده: {money(receipt.paid_amount)}\nتاریخ پرداخت: {fmt(receipt.paid_on, ctx.config.tz)}\n{receipt.description or ""}'
    if receipt and receipt.deleted_at:
        content += f'\nپیوست/توضیحات رسید در {fmt(receipt.deleted_at, ctx.config.tz)} حذف شده؛ سابقه مالی محفوظ است.'
    elif p.receipt_file_id:
        document = receipt and receipt.kind == 'document'
        ctx.session.add(Outbox(method='sendDocument' if document else 'sendPhoto',
            payload={'chat_id':ctx.user.chat_id, 'document' if document else 'photo':p.receipt_file_id,
                     'caption':f'رسید {p.id}؛ وصول وجه را مستقل بررسی کنید.', '_receipt_payment_id':p.id},
            actor_id=ctx.user.id, permission=Permission.PAYMENTS))
    ctx.respond(content, keyboard(buttons, "queue:0"))


def handle(ctx, action, text):
    parts = action.split(":") if action else []
    if not parts:
        return False
    if parts[0] == "pay":
        p, r = service.eligible_payment(ctx.session, ctx.user, number(parts[1], 1))
        card = SimpleNamespace(**p.card_snapshot) if p.card_snapshot else ctx.session.get(PaymentCard, p.card_id)
        ctx.respond(
            card_text(card, p.expected_amount)
            + f"\nمهلت ارسال: {fmt(r.hold_expires_at, ctx.config.tz)}",
            keyboard([("📷 رسید تصویری", f"upload:{p.id}"), ('📝 رسید متنی', f'textreceipt:{p.id}')], f"rv:{r.id}"),
        )
    elif parts[0] == "upload":
        p, r = service.eligible_payment(ctx.session, ctx.user, number(parts[1], 1))
        clear(ctx)
        ctx.session.add(
            Conversation(
                user_id=ctx.user.id,
                flow="receipt",
                data={"payment_id": p.id},
                expires_at=r.hold_expires_at,
            )
        )
        ctx.respond(
            card_text(SimpleNamespace(**p.card_snapshot) if p.card_snapshot else ctx.session.get(PaymentCard, p.card_id), p.expected_amount)
            + "\n\nاکنون رسید را به صورت عکس یا فایل تصویری JPG یا PNG (حداکثر ۵ مگابایت) بفرستید. شماره پیگیری اختیاری را در توضیح عکس بنویسید.",
            keyboard([("❌ انصراف", "cancel")], f"rv:{r.id}"),
        )
    elif parts[0] == 'textreceipt':
        p, r = service.eligible_payment(ctx.session, ctx.user, number(parts[1], 1))
        start(ctx, 'text_receipt', {'payment_id':p.id})
    elif parts[0] == "queue":
        offset = number(parts[1])
        rows = service.review_queue(ctx.session, ctx.config, ctx.user, offset, 11)
        ctx.guard = Permission.PAYMENTS
        buttons = [
            (
                f"{offset + i + 1}. رسید {p.id} — {fmt(p.submitted_at, ctx.config.tz)}",
                f"review:{p.id}",
            )
            for i, p in enumerate(rows[:10])
        ]
        ctx.respond(
            "صف رسیدها؛ قدیمی‌ترین ارسال در ابتدا" if rows else "رسیدی در صف نیست.",
            keyboard(buttons + page_buttons(rows, "queue", offset), "admin"),
        )
    elif parts[0] == "review":
        show_review(ctx, number(parts[1], 1))
    elif parts[0] in {"pa", "pr", "pc", "pf"}:
        require(ctx.session, ctx.config, ctx.user, Permission.PAYMENTS)
        p = ctx.session.get(Payment, number(parts[1], 1))
        if not p or p.status != PS.SUBMITTED:
            raise DomainError("رسید در صف بررسی نیست.")
        decision = {"pa": "approve", "pr": "reject", "pc": "correct", "pf": "approve"}[
            parts[0]
        ]
        start(
            ctx,
            "review_approve" if decision == "approve" else "review_reject",
            {
                "payment_id": p.id,
                "decision": decision,
                "refund_only": parts[0] == "pf",
                "summary": f"رسید {p.id} — {money(p.expected_amount)}\nتصویر به‌تنهایی اثبات واریز نیست.",
            },
        )
    elif parts[0] == 'cards':
        require(ctx.session,ctx.config,ctx.user,Permission.CARDS)
        ctx.guard=Permission.CARDS
        offset=number(parts[1])
        cards=ctx.session.scalars(select(PaymentCard).order_by(PaymentCard.id).offset(offset).limit(11)).all()
        ctx.respond('💳 کارت‌های مقصد؛ مشخصات مالک، اظهار مدیر است.',keyboard([('➕ افزودن کارت','card')]+[
            (f'{c.title} — ****{c.number[-4:]} — {"فعال" if c.active else "غیرفعال"}',f'card:{c.id}') for c in cards[:10]]+page_buttons(cards,'cards',offset),'financial'))
    elif parts[0] == 'card':
        start(ctx,'card',{'card_id':number(parts[1],1)} if len(parts)>1 else {})
    elif parts[0] == 'mypayments':
        offset=number(parts[1])
        rows=ctx.session.scalars(select(Payment).where(Payment.user_id==ctx.user.id).order_by(Payment.id.desc()).offset(offset).limit(11)).all()
        ctx.respond('💳 پرداخت‌های من',keyboard([(f'{p.id}: {money(p.expected_amount)} — {label(p.status)}',f'rv:{p.reservation_id}') for p in rows[:10]]+page_buttons(rows,'mypayments',offset)))
    elif parts[0] in {"history", "refunds"}:
        require(ctx.session, ctx.config, ctx.user, Permission.FINANCE)
        ctx.guard = Permission.FINANCE
        offset = number(parts[1])
        query = select(Payment).order_by(Payment.id.desc())
        if parts[0] == "refunds":
            query = query.where(Payment.needs_refund, Payment.refunded_at.is_(None))
        rows = ctx.session.scalars(query.offset(offset).limit(11)).all()
        lines = [
            f"{p.id}: {money(p.expected_amount)} — {label(p.status)}" for p in rows[:10]
        ]
        buttons = [
            (f"مشاهده رسید {p.id}", f"review:{p.id}")
            for p in rows[:10]
            if p.submitted_at
        ]
        ctx.respond(
            "\n".join(lines) or "تراکنشی وجود ندارد.",
            keyboard(buttons + page_buttons(rows, parts[0], offset), "admin"),
        )
    elif parts[0] == "refund":
        start(
            ctx,
            "refund",
            {
                "payment_id": number(parts[1], 1),
                "summary": f"ثبت بازپرداخت پرداخت {number(parts[1], 1)}",
            },
        )
    else:
        return False
    return True
