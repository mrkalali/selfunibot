import re
from datetime import timedelta

from sqlalchemy import or_, select

from database import enqueue, get_setting
from models import MealMenu, Payment, PaymentCard, Receipt, Reservation, User, utcnow
from models import PaymentStatus as PS
from models import ReservationStatus as RS
from permissions import DomainError, Permission, audit, require, require_registered
from services.common import DIGITS, clean, deadline, number, parse_date, today
from services.reservation_service import duplicate_active, expire_holds, owned


def configure_card(
    session, config, actor, number, holder, bank, instructions='مبلغ دقیق را واریز و رسید را ارسال کنید.', active=True, *, title='کارت سلف', card_id=None
):
    require(session, config, actor, Permission.CARDS)
    number = normalize_card(number)
    if session.scalar(select(PaymentCard.id).where(PaymentCard.number == number, PaymentCard.id != (card_id or 0))):
        raise DomainError('این کارت قبلاً ثبت شده است؛ همان کارت را ویرایش کنید.')
    card = session.get(PaymentCard, card_id) if card_id else PaymentCard()
    if not card:
        raise DomainError('کارت پیدا نشد.')
    for field, value in {'number':number, 'holder':clean(holder,120), 'bank':clean(bank,80),
                         'title':clean(title,80), 'instructions':clean(instructions,800), 'active':active}.items():
        setattr(card,field,value)
    session.add(card)
    session.flush()
    audit(session, actor, "card_configured", card.id)
    return card


def normalize_card(value):
    value = value.translate(DIGITS).replace(' ', '').replace('-', '')
    if not re.fullmatch(r'[0-9]{16}', value) or len(set(value)) == 1:
        raise DomainError('شماره کارت باید ۱۶ رقم معتبر باشد.')
    total = sum((int(c)*2 // 10 + int(c)*2 % 10) if i % 2 == 0 else int(c) for i,c in enumerate(value))
    if total % 10:
        raise DomainError('شماره کارت از نظر ساختاری معتبر نیست؛ ارقام را بررسی کنید.')
    return value


def eligible_payment(session, user, payment_id, now=None):
    require_registered(user)
    now = now or utcnow()
    payment = session.get(Payment, payment_id)
    if not payment or payment.user_id != user.id:
        raise DomainError("پرداخت پیدا نشد یا متعلق به شما نیست.")
    reservation = owned(session, user, payment.reservation_id)
    menu = session.get(MealMenu, reservation.menu_id)
    if reservation.status == RS.CANCELLED:
        raise DomainError('رزرو شما لغو شده است؛ واریز احتمالی را از پشتیبانی مالی پیگیری کنید یا رزرو جدید بسازید.')
    if payment.status == PS.SUBMITTED:
        raise DomainError('⏳ رسید شما ثبت شده و در انتظار بررسی مدیر مالی است.')
    if payment.status == PS.APPROVED:
        raise DomainError('پرداخت قبلاً توسط مدیر مالی تأیید شده است؛ وضعیت رزرو را از «رزروهای من» ببینید.')
    if now >= deadline(menu.meal_date):
        raise DomainError('مهلت ارسال رسید ساعت ۲۳ روز قبل پایان یافته است؛ واریز انجام‌شده را با تیکت مالی پیگیری کنید.')
    if reservation.status == RS.EXPIRED or (reservation.hold_expires_at and reservation.hold_expires_at <= now):
        raise DomainError('مهلت نگهداری ظرفیت پایان یافته است؛ از «رزرو غذا» رزرو جدید بسازید. واریز قبلی را با پشتیبانی مالی پیگیری کنید.')
    if payment.status != PS.PENDING or reservation.status != RS.PENDING_PAYMENT or reservation.hold_expires_at is None:
        raise DomainError('این تلاش پرداخت قابل ارسال نیست؛ آخرین وضعیت را از «رزروهای من» باز کنید.')
    return payment, reservation


def submit_receipt(
    session, config, user, payment_id, file_id, digest, tracking=None, now=None,
    *, kind='photo', file_name=None, mime_type=None, file_size=None,
    paid_amount=None, paid_on=None, description=None, analysis=None,
):
    now = now or utcnow()
    payment, reservation = eligible_payment(session, user, payment_id, now)
    if kind not in {'photo', 'document', 'text'}:
        raise DomainError('نوع رسید معتبر نیست.')
    if kind != 'text' and (not re.fullmatch(r"[a-f0-9]{64}", digest or '') or not 1 <= len(file_id or '') <= 512):
        raise DomainError("اطلاعات تصویر معتبر نیست.")
    if tracking:
        tracking = tracking.translate(DIGITS).strip()
        if not re.fullmatch(r"[A-Za-z0-9-]{3,64}", tracking):
            raise DomainError("شماره پیگیری باید ۳ تا ۶۴ رقم یا حرف لاتین باشد.")
    if kind == 'text':
        if file_id or digest:
            raise DomainError('اطلاعات اعلام پرداخت بدون تصویر معتبر نیست.')
        paid_amount = number(paid_amount, 1)
        paid_on = parse_date(paid_on)
        if paid_on > today(now):
            raise DomainError('تاریخ پرداخت نمی‌تواند در آینده باشد.')
        if tracking and session.scalar(select(Payment.id).where(Payment.user_id == user.id,
                Payment.tracking_number == tracking, Payment.status.in_([PS.SUBMITTED, PS.APPROVED]))):
            raise DomainError('این شماره پیگیری قبلاً برای شما ثبت شده است؛ وضعیت پرداخت قبلی را بررسی کنید.')
    if file_size is not None and (type(file_size) is not int or not 0 <= file_size <= config.receipt_max_bytes):
        raise DomainError('حجم فایل معتبر نیست.')
    from services.receipt_ocr import assess
    card = payment.card_snapshot or {'number':session.get(PaymentCard,payment.card_id).number}
    analysis = assess(analysis,payment.expected_amount,card.get('number')) if kind!='text' else None
    if analysis is not None:
        conditions=[Payment.receipt_hash==digest]
        if tracking:
            conditions.append(Payment.tracking_number==tracking)
        if session.scalar(select(Payment.id).where(Payment.id!=payment.id,or_(*conditions)).limit(1)):
            analysis['flags'].append('duplicate_evidence')
    session.add(Receipt(payment_id=payment.id, kind=kind, analysis=analysis,
        file_name=clean(file_name, 255) if file_name else None,
        mime_type=clean(mime_type, 80) if mime_type else None, file_size=file_size,
        paid_amount=paid_amount, paid_on=paid_on,
        description=clean(description, 800) if description else None))
    payment.receipt_file_id, payment.receipt_hash = file_id, digest
    payment.tracking_number, payment.submitted_at, payment.status = (
        tracking,
        now,
        PS.SUBMITTED,
    )
    reservation.status = RS.PAYMENT_REVIEW
    menu = session.get(MealMenu, reservation.menu_id)
    reservation.hold_expires_at = min(
        menu.collection_end,
        now + timedelta(minutes=get_setting(session, config, "review_hold_minutes")),
    )
    session.flush()
    return payment


def review_queue(session, config, actor, offset=0, limit=10):
    require(session, config, actor, Permission.PAYMENTS)
    return session.scalars(
        select(Payment)
        .where(Payment.status == PS.SUBMITTED)
        .order_by(Payment.submitted_at.asc(), Payment.id.asc())
        .offset(offset)
        .limit(limit)
    ).all()


def duplicate_warning(session, config, actor, payment):
    require(session, config, actor, Permission.PAYMENTS)
    conditions = (
        [Payment.receipt_hash == payment.receipt_hash] if payment.receipt_hash else []
    )
    if payment.tracking_number:
        conditions.append(Payment.tracking_number == payment.tracking_number)
    return bool(
        conditions
        and session.scalar(
            select(Payment.id)
            .where(Payment.id != payment.id, or_(*conditions))
            .limit(1)
        )
    )


def review(
    session,
    config,
    actor,
    payment_id,
    decision,
    reason="",
    *,
    refund_only=False,
    now=None,
):
    require(session, config, actor, Permission.PAYMENTS)
    now = now or utcnow()
    expire_holds(session, now)
    payment = session.get(Payment, payment_id)
    if payment is None or payment.status != PS.SUBMITTED:
        raise DomainError("این رسید قبلاً بررسی شده یا در صف بررسی نیست.")
    if payment.user_id == actor.id:
        raise DomainError(
            "تأیید یا رد رسید شخصی توسط خودتان مجاز نیست؛ مدیر مالی دیگری باید بررسی کند."
        )
    reservation = session.get(Reservation, payment.reservation_id)
    menu = session.get(MealMenu, reservation.menu_id)
    if decision == "approve":
        if refund_only:
            if reservation.status not in {RS.EXPIRED, RS.CANCELLED}:
                raise DomainError(
                    "ثبت وجه برای بازپرداخت فقط برای رزرو لغوشده یا منقضی‌شده مجاز است."
                )
            payment.needs_refund = True
        else:
            if reservation.created_at >= deadline(menu.meal_date) or payment.submitted_at >= deadline(menu.meal_date):
                raise DomainError('این درخواست خارج از مهلت بوده است و فقط باید برای بازپرداخت پیگیری شود.')
            if (
                reservation.status == RS.EXPIRED
                and now < deadline(menu.meal_date)
                and menu.active
            ):
                multiple = get_setting(session, config, "allow_multiple_reservations")
                if menu.reserved_count >= menu.capacity or (
                    not multiple
                    and duplicate_active(
                        session, reservation.user_id, menu, reservation.id
                    )
                ):
                    raise DomainError(
                        "ظرفیت آزاد یا امکان رزرو مجدد وجود ندارد؛ پس از بررسی واریز، گزینه بازپرداخت را انتخاب کنید."
                    )
                menu.reserved_count += 1
                reservation.active_slot = (
                    None
                    if multiple
                    else f"{reservation.user_id}:{menu.meal_date}:{menu.meal}"
                )
            elif reservation.status != RS.PAYMENT_REVIEW or now >= menu.collection_end:
                raise DomainError(
                    "این رزرو قابل تأیید نیست؛ واریز احتمالی را با گزینه بازپرداخت پیگیری کنید."
                )
            reservation.status, reservation.hold_expires_at = RS.CONFIRMED, None
        payment.status = PS.APPROVED
        message = (
            "واریز تأیید شد و برای بازپرداخت ثبت گردید."
            if refund_only
            else "✅ پرداخت و رزرو غذای شما تأیید شد."
        )
    elif decision in {"reject", "correct"}:
        reason = clean(reason, 800, 3)
        payment.status = (
            PS.REJECTED if decision == "reject" else PS.CORRECTION_REQUESTED
        )
        payment.rejection_reason = reason
        if reservation.status == RS.PAYMENT_REVIEW and now < deadline(menu.meal_date):
            reservation.status = RS.PENDING_PAYMENT
            reservation.hold_expires_at = min(
                deadline(menu.meal_date),
                now + timedelta(minutes=get_setting(session, config, "hold_minutes")),
            )
            # A new attempt preserves the reviewed image, reviewer and chronology.
            session.add(
                Payment(
                    user_id=reservation.user_id,
                    reservation_id=reservation.id,
                    card_id=payment.card_id,
                    card_snapshot=payment.card_snapshot,
                    expected_amount=reservation.amount,
                    status=PS.PENDING,
                )
            )
        elif reservation.status == RS.PAYMENT_REVIEW:
            reservation.status, reservation.active_slot, reservation.hold_expires_at = (
                RS.EXPIRED,
                None,
                None,
            )
            menu.reserved_count -= 1
        message = f"رسید شما {'رد شد' if decision == 'reject' else 'نیاز به اصلاح دارد'}: {reason}\nاز «رزروهای من» وضعیت و امکان ارسال دوباره را ببینید."
    else:
        raise DomainError("تصمیم بررسی نامعتبر است.")
    payment.reviewed_by, payment.reviewed_at = actor.id, now
    audit(
        session,
        actor,
        "payment_" + decision + ("_refund" if refund_only else ""),
        payment.id,
    )
    enqueue(
        session,
        session.get(User, payment.user_id).chat_id,
        f"پرداخت {payment.id}: {message}",
        open_action=f'rv:{payment.reservation_id}',
        dedupe=f'payment:{payment.id}:{payment.status}',
    )
    return payment


def mark_refunded(session, config, actor, payment_id):
    require(session, config, actor, Permission.PAYMENTS)
    payment = session.get(Payment, payment_id)
    if not payment or not payment.needs_refund or payment.refunded_at:
        raise DomainError("این پرداخت در انتظار بازپرداخت نیست.")
    payment.refunded_at, payment.refunded_by = utcnow(), actor.id
    audit(session, actor, "refund_recorded", payment.id)
    enqueue(
        session,
        session.get(User, payment.user_id).chat_id,
        f"مدیر مالی انجام بازپرداخت پرداخت {payment.id} را ثبت کرد؛ در صورت مغایرت تیکت مالی ثبت کنید.",
        open_action=f'rv:{payment.reservation_id}', dedupe=f'refund:{payment.id}',
    )
