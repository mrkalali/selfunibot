from types import SimpleNamespace
import re
from sqlalchemy import and_, func, or_, select

from database import get_setting
from handlers.food import page_buttons
from keyboards import keyboard
from models import Conversation, Food, MealMenu, Outbox, Payment, PaymentCard, Receipt, Reservation, User
from models import PaymentStatus as PS
from permissions import DomainError, Permission, require
from services import payment_service as service
from services.common import DIGITS, clean, fmt, label, money, number, parse_date, today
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
    caption = image.get('description') or image.get('tracking') or ''
    tracking = caption.translate(DIGITS).strip()
    p = service.submit_receipt(
        ctx.session,
        ctx.config,
        ctx.user,
        row.data["payment_id"],
        image["file_id"],
        image["hash"],
        tracking if re.fullmatch(r'[A-Za-z0-9-]{3,64}', tracking) else None,
        **{k: image.get(k) for k in ('file_name', 'mime_type', 'file_size')},
        kind=image.get('kind', 'photo'),
        description=caption[:800] or None,
        analysis=image.get('analysis'),
    )
    clear(ctx)
    from services.receipt_ocr import message
    ctx.respond(
        f"⏳ رسید پرداخت {p.id} در صف بررسی ثبت شد.\n" + message(ctx.session.get(Receipt,p.id).analysis),
        keyboard(back=f"rv:{p.reservation_id}"),
    )


def receive_text(ctx, data):
    pending, _ = service.eligible_payment(ctx.session, ctx.user, data['payment_id'])
    p = service.submit_receipt(ctx.session, ctx.config, ctx.user, data['payment_id'],
        None, None, kind='text', paid_amount=pending.expected_amount,
        paid_on=data['paid_on'], description='اعلام پرداخت توسط کاربر؛ تأیید بانکی نشده است.')
    ctx.respond(f'✅ اعلام پرداخت {p.id} ثبت شد؛ تا بررسی حساب بانکی توسط مدیر مالی تأیید نمی‌شود.', keyboard(back=f'rv:{p.reservation_id}'))


def declaration_preview(ctx, data):
    p, _ = service.eligible_payment(ctx.session, ctx.user, data['payment_id'])
    card = SimpleNamespace(**p.card_snapshot) if p.card_snapshot else ctx.session.get(PaymentCard,p.card_id)
    return f'مبلغ: {money(p.expected_amount)}\nکارت: {card.number}\n{card.holder} — {card.bank}\nاین اعلام شماست؛ رسید تأییدشدهٔ بانک نیست.'


FORMS['text_receipt'] = Form('📝 اعلام پرداخت بدون تصویر', (
    Field('paid_on', '📅 تاریخ پرداخت را انتخاب کنید', lambda v,c: parse_date(v).isoformat(), kind='date', past_only=True),
), receive_text, preview=declaration_preview)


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
        f"رسید {p.id} | رزرو {r.id} | جایگاه صف: {position if p.status == PS.SUBMITTED else 'بررسی‌شده'}\n"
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
    next_id = ctx.session.scalar(select(Payment.id).where(Payment.status == PS.SUBMITTED, Payment.id != p.id)
                                 .order_by(Payment.submitted_at, Payment.id).limit(1))
    if next_id:
        buttons.append(('🧾 رسید بعدی', f'review:{next_id}'))
    if receipt and receipt.kind == 'text':
        content += f'\nرسید متنی | مبلغ اظهارشده: {money(receipt.paid_amount)}\nتاریخ پرداخت: {fmt(receipt.paid_on, ctx.config.tz)}\n{receipt.description or ""}'
        content += '\n⚠️ اعلام کاربر است، نه تأیید بانک. فقط پس از تطبیق مستقل تأیید کنید؛ در صورت نامشخص بودن، در صف بررسی بماند.'
    elif receipt:
        analysis=receipt.analysis or {}
        labels={'match':'مبلغ مطابق؛ انتقال تأیید نشده','mismatch':'مغایرت مبلغ؛ بررسی/اصلاح لازم',
                'ambiguous':'چند مبلغ یا واحد مبهم','low_confidence':'اطمینان OCR ناکافی',
                'unreadable':'مبلغ ناخوانا','unavailable':'OCR در دسترس نیست'}
        amount=analysis.get('amount')
        content += f'\nمبلغ OCR: {money(amount) if type(amount) is int else "نامشخص"}\nوضعیت OCR: {labels.get(analysis.get("status"),"بررسی دستی لازم")}\nاطمینان OCR: {analysis.get("confidence") if analysis.get("confidence") is not None else "نامشخص"}'
        if 'destination_mismatch' in analysis.get('flags',[]):
            content += '\n⚠️ شماره کارت مقصد تشخیص‌داده‌شده با کارت نمایش‌داده‌شدهٔ پرداخت متفاوت است.'
        content += '\nتصویر و OCR اثبات واریز یا اصالت تصویر نیست؛ حساب بانکی را مستقل بررسی کنید.'
    if receipt and receipt.deleted_at:
        content += f'\nپیوست/توضیحات رسید در {fmt(receipt.deleted_at, ctx.config.tz)} حذف شده؛ سابقه مالی محفوظ است.'
    elif p.receipt_file_id:
        document = receipt and receipt.kind == 'document'
        media = Outbox(method='sendDocument' if document else 'sendPhoto',
            payload={'chat_id':ctx.user.chat_id, 'document' if document else 'photo':p.receipt_file_id,
                     'caption':f'رسید {p.id}؛ وصول وجه را مستقل بررسی کنید.', '_receipt_payment_id':p.id},
            actor_id=ctx.user.id, permission=Permission.PAYMENTS)
        ctx.session.add(media)
        ctx.session.flush()
        ctx.media_job_id = media.id
    elif not receipt or receipt.kind != 'text':
        content += '\n⚠️ تصویر رسید در دسترس نیست؛ از اطلاعات پرداخت برای پیگیری استفاده کنید.'
    ctx.respond(content, keyboard(buttons, "queue:0"))


def handle(ctx, action, text):
    parts = action.split(":") if action else []
    if not parts:
        return False
    if parts[0] in {'pay','upload','textreceipt'}:
        try:
            p, r = service.eligible_payment(ctx.session,ctx.user,number(parts[1],1))
        except DomainError as error:
            clear(ctx)
            ctx.respond(str(error),keyboard([('📋 رزروهای من','mine:0'),('🍽 رزرو غذا','menu:dates:0'),('🎫 پشتیبانی مالی','tickets:own:0')]))
            return True
    if parts[0] == "pay":
        card = SimpleNamespace(**p.card_snapshot) if p.card_snapshot else ctx.session.get(PaymentCard, p.card_id)
        ctx.respond(
            card_text(card, p.expected_amount)
            + f"\nمهلت ارسال: {fmt(r.hold_expires_at, ctx.config.tz)}",
            keyboard([("📷 ارسال تصویر رسید", f"upload:{p.id}"), ('📝 ثبت پرداخت بدون تصویر', f'textreceipt:{p.id}')], f"rv:{r.id}"),
        )
    elif parts[0] == "upload":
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
            + "\n\nتصویر رسید را از گالری یا به صورت فایل بفرستید (حداکثر ۵ مگابایت). JPG، PNG و WEBP پذیرفته می‌شود؛ سایر فرمت‌ها در صورت پشتیبانی بررسی می‌شوند. توضیح و شماره پیگیری اختیاری است.",
            keyboard([("❌ انصراف", "cancel")], f"rv:{r.id}"),
        )
    elif parts[0] == 'textreceipt':
        start(ctx, 'text_receipt', {'payment_id':p.id, 'paid_on':today().isoformat()}, ready=True)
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
