"""Explicit, transactional cleanup of tracked evidence and completed reservations."""
import hashlib
import json
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path

from sqlalchemy import func, select

from migrations import backup
from models import (AuditLog, MealMenu, Outbox, Payment, Receipt, Reservation,
                    ReservationArchive, User, utcnow)
from models import PaymentStatus as PS, ReservationStatus as RS
from permissions import DomainError, Permission, audit, require
from services.common import TEHRAN, parse_date, today


def backup_before_cleanup(session):
    path = session.bind.url.database
    if not path or path == ':memory:':
        raise DomainError('برای پاک‌سازی، پایگاه دادهٔ فایل‌دار و پشتیبان سالم لازم است.')
    try:
        return backup(path)
    except (OSError, sqlite3.Error):
        raise DomainError('پشتیبان‌گیری ناموفق بود؛ هیچ رکوردی حذف نشد.') from None


def receipt_query(filters):
    q = select(Receipt, Payment, User).join(Payment, Payment.id == Receipt.payment_id).join(User, User.id == Payment.user_id)
    q = q.where(Receipt.deleted_at.is_(None))
    if filters.get('mode') == 'files':
        q = q.where(Payment.receipt_file_id.is_not(None))
    if filters.get('user'):
        q = q.where(User.bale_id == int(filters['user']))
    if filters.get('status'):
        q = q.where(Payment.status == PS(filters['status']))
    if filters.get('kind'):
        q = q.where(Receipt.kind == filters['kind'])
    first, last = filters.get('since'), filters.get('until')
    if first and last and parse_date(first) > parse_date(last):
        raise DomainError('ابتدای بازه نباید بعد از انتهای آن باشد.')
    for value, lower in ((first, True), (last, False)):
        if value:
            day = parse_date(value) + timedelta(days=0 if lower else 1)
            instant = datetime.combine(day, datetime.min.time(), TEHRAN).astimezone(UTC)
            q = q.where(Payment.submitted_at >= instant if lower else Payment.submitted_at < instant)
    return q.order_by(Payment.id.desc())


def receipts(session, config, actor, filters, offset=0, limit=None):
    require(session, config, actor, Permission.PAYMENTS)
    q = receipt_query(filters).offset(offset)
    return session.execute(q.limit(limit) if limit else q).all()


def protected_receipt(session, payment):
    reservation = session.get(Reservation, payment.reservation_id)
    menu = session.get(MealMenu, reservation.menu_id)
    return (payment.status in {PS.PENDING, PS.SUBMITTED}
            or (payment.needs_refund and not payment.refunded_at)
            or menu.meal_date >= today() or menu.collection_end >= utcnow()
            or bool(session.scalar(select(Payment.id).where(
                Payment.reservation_id == reservation.id, Payment.status.in_([PS.PENDING, PS.SUBMITTED])).limit(1))))


def fingerprint(values):
    return hashlib.sha256(json.dumps(values, sort_keys=True, default=str).encode()).hexdigest()


def receipt_plan(session, config, actor, ids):
    require(session, config, actor, Permission.PAYMENTS)
    rows, stamp, size = [], [], 0
    for pid in sorted(set(ids)):
        p, r = session.get(Payment, pid), session.get(Receipt, pid)
        if not p or not r or r.deleted_at:
            raise DomainError('انتخاب تغییر کرده است؛ فهرست را دوباره باز کنید.')
        if protected_receipt(session, p):
            raise DomainError(f'رسید {pid} برای بررسی، رزرو جاری یا بازپرداخت لازم است و حذف نمی‌شود.')
        rows.append((r, p))
        stamp.append((pid, p.user_id, p.status, p.receipt_file_id, p.receipt_hash, p.submitted_at,
                      p.refunded_at, r.kind, r.paid_amount, r.paid_on, r.description, r.file_size))
        size += r.file_size or 0
    if not rows:
        raise DomainError('هیچ رسیدی انتخاب نشده است.')
    return rows, fingerprint(stamp), size


def delete_receipts(session, config, actor, ids, expected):
    rows, actual, _ = receipt_plan(session, config, actor, ids)
    if actual != expected:
        raise DomainError('اطلاعات انتخاب تغییر کرده؛ پیش‌نمایش جدید لازم است.')
    backup_before_cleanup(session)
    for receipt, payment in rows:
        file_id = payment.receipt_file_id
        # No local blob store exists. Unlink only this receipt, never other owners.
        payment.receipt_file_id = None
        receipt.file_name = receipt.mime_type = receipt.file_size = receipt.description = None
        receipt.deleted_at, receipt.deleted_by = utcnow(), actor.id
        for row in session.scalars(select(Outbox).where(Outbox.method.in_(['sendPhoto', 'sendDocument']))):
            if row.payload.get('_receipt_payment_id') == payment.id:
                row.payload, row.failed = {'chat_id':row.payload['chat_id']}, True
            elif file_id and row.payload.get('photo', row.payload.get('document')) == file_id:
                # Legacy payloads have no owner tag: retire only unshared references.
                shared = session.scalar(select(Payment.id).where(Payment.id != payment.id, Payment.receipt_file_id == file_id).limit(1))
                if not shared:
                    row.payload, row.failed = {'chat_id':row.payload['chat_id']}, True
        audit(session, actor, 'receipt_deleted', payment.id)
    session.flush()
    return len(rows)


def cleanup_plan(session, config, actor, before, since=None):
    require(session, config, actor, Permission.SETTINGS)  # Existing super-admin-only permission.
    before = parse_date(before)
    since = parse_date(since) if since else None
    if since and since >= before:
        raise DomainError('بازه تاریخ نامعتبر است.')
    q = select(Reservation).join(MealMenu).where(
        MealMenu.meal_date < min(before, today()), MealMenu.collection_end < utcnow(),
        Reservation.status.in_([RS.CANCELLED, RS.EXPIRED, RS.COLLECTED]),
        ~select(ReservationArchive.reservation_id).where(ReservationArchive.reservation_id == Reservation.id).exists(),
        ~select(Payment.id).where(Payment.reservation_id == Reservation.id,
            (Payment.status.in_([PS.PENDING, PS.SUBMITTED])) | (Payment.needs_refund & Payment.refunded_at.is_(None))).exists())
    if since:
        q = q.where(MealMenu.meal_date >= since)
    result = []
    for r in session.scalars(q.order_by(Reservation.id)):
        payments = session.scalar(select(Payment.id).where(Payment.reservation_id == r.id).limit(1))
        history = session.scalar(select(AuditLog.id).where(
            (AuditLog.target == str(r.id)) | AuditLog.target.startswith(f'{r.id}:')).limit(1))
        result.append((r.id, 'archive' if payments or history or r.status == RS.COLLECTED else 'delete'))
    return result, fingerprint(result)


def cleanup_reservations(session, config, actor, before, since, expected):
    plan, actual = cleanup_plan(session, config, actor, before, since)
    if actual != expected or not plan:
        raise DomainError('رکوردهای قابل پاک‌سازی تغییر کرده یا خالی است؛ دوباره پیش‌نمایش بگیرید.')
    backup_before_cleanup(session)
    deleted = archived = 0
    for rid, operation in plan:
        if operation == 'archive':
            session.add(ReservationArchive(reservation_id=rid, archived_by=actor.id))
            archived += 1
        else:
            session.delete(session.get(Reservation, rid))
            deleted += 1
    session.flush()
    audit(session, actor, 'reservations_cleaned', f'{deleted}:{archived}')
    return deleted, archived


def storage_info(session, config, actor):
    require(session, config, actor, Permission.SETTINGS)
    path = session.bind.url.database
    size = sum(p.stat().st_size for p in (Path(path), Path(path + '-wal')) if p.exists()) if path and path != ':memory:' else None
    return {'bytes':size, 'reservations':session.scalar(select(func.count()).select_from(Reservation)),
            'archived':session.scalar(select(func.count()).select_from(ReservationArchive)),
            'receipts':session.scalar(select(func.count()).select_from(Receipt).where(Receipt.deleted_at.is_(None))),
            'files':session.scalar(select(func.count()).select_from(Payment).where(Payment.receipt_file_id.is_not(None)))}
