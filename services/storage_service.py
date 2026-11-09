"""Explicit, transactional cleanup of tracked evidence and completed reservations."""
import hashlib
import json
import logging
import shutil
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path

import jdatetime
from sqlalchemy import func, select, text

from migrations import backup
from models import (AuditLog, MealMenu, Outbox, Payment, Receipt, Reservation,
                    ReservationArchive, RoleName, Setting, User, utcnow)
from models import PaymentStatus as PS, ReservationStatus as RS
from permissions import DomainError, Permission, audit, effective_roles, require
from services.common import TEHRAN, parse_date, today, week_start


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
            or reservation.status in {RS.PENDING_PAYMENT, RS.PAYMENT_REVIEW, RS.CONFIRMED}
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
    require(session, config, actor, Permission.SETTINGS)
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
    return _apply_cleanup(session, actor, plan, actual, expected)


def _apply_cleanup(session, actor, plan, actual, expected):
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


def period_bounds(day, unit):
    if unit == 'day':
        return day, day + timedelta(days=1)
    if unit == 'week':
        first = week_start(day)
        return first, first + timedelta(days=7)
    if unit == 'month':
        jalali = jdatetime.date.fromgregorian(date=day)
        return (jdatetime.date(jalali.year, jalali.month, 1).togregorian(),
                jdatetime.date(jalali.year + (jalali.month == 12), jalali.month % 12 + 1, 1).togregorian())
    raise DomainError('بازهٔ انتخابی معتبر نیست.')


def periods(session, config, actor, unit, filters=None):
    """Only periods with real records; stored boundaries remain Gregorian ISO."""
    if filters is not None:
        days = [p.submitted_at.astimezone(TEHRAN).date()
                for _, p, _ in receipts(session, config, actor, filters) if p.submitted_at]
    else:
        plan, _ = cleanup_plan(session, config, actor, today().isoformat())
        ids = [rid for rid, _ in plan]
        days = session.scalars(select(MealMenu.meal_date).join(Reservation).where(Reservation.id.in_(ids))).all() if ids else []
    grouped = {}
    for day in days:
        first, before = period_bounds(day, unit)
        key = first.isoformat()
        item = grouped.setdefault(key, {'since':key, 'before':before.isoformat(), 'count':0})
        item['count'] += 1
    return sorted(grouped.values(), key=lambda p:p['since'], reverse=True)


def selected_cleanup_plan(session, config, actor, ranges):
    require(session, config, actor, Permission.SETTINGS)
    if not ranges or len(ranges) > 500:
        raise DomainError('یک تا ۵۰۰ بازه را انتخاب کنید.')
    items = {}
    for period in ranges:
        plan, _ = cleanup_plan(session, config, actor, period['before'], period['since'])
        items.update(plan)
    plan = sorted(items.items())
    return plan, fingerprint(plan)


def cleanup_periods(session, config, actor, ranges, expected):
    plan, actual = selected_cleanup_plan(session, config, actor, ranges)
    return _apply_cleanup(session, actor, plan, actual, expected)


def disk_info(session):
    path = session.bind.url.database
    try:
        folder = Path(path).resolve().parent if path and path != ':memory:' else Path.cwd()
        usage = shutil.disk_usage(folder)
        return {'total':usage.total, 'used':usage.used, 'free':usage.free,
                'percent':100 * usage.used / usage.total}
    except (OSError, ZeroDivisionError):
        logging.getLogger(__name__).warning('storage_measurement_unavailable')
        return None


def storage_level(percent):
    return sum(percent >= threshold for threshold in (80, 90, 95))


def monitor_storage(session, config):
    """Called by the existing maintenance loop; no automatic deletion."""
    from database import enqueue, put_setting
    row = session.get(Setting, 'storage_monitor')
    state = dict(row.value) if row else {}
    now = utcnow().timestamp()
    if now - state.get('checked', 0) < 300:
        return
    info = disk_info(session)
    state['checked'] = now
    if info is not None:
        level = storage_level(info['percent'])
        if not level:
            state.update(level=0, notified=[])
        elif level != state.get('level'):
            # Falling usage is not another alarm. Recovery below 80% rearms it.
            if level > state.get('level', 0):
                state['notified'] = []
            state['level'] = max(level, state.get('level', 0))
        notified = set(state.get('notified', []))
        if level:
            for user in session.scalars(select(User).where(User.blocked.is_(False))):
                if user.id in notified or user.chat_id is None or not effective_roles(session, config, user) & {RoleName.SUPER_ADMIN, RoleName.GENERAL_MANAGER}:
                    continue
                enqueue(session, user.chat_id,
                        f'⚠️ هشدار حافظه ربات\nفضای ذخیره‌سازی سرور در حال پر شدن است.\n'
                        f'میزان استفاده: {info["percent"]:.1f}٪\nلطفاً اطلاعات قدیمی و فایل‌های غیرضروری را بررسی کنید.',
                        actor_id=user.id, permission=Permission.SETTINGS, open_action='storage', open_label='💾 مدیریت حافظه')
                notified.add(user.id)
            state['notified'] = sorted(notified)
    put_setting(session, 'storage_monitor', state)


def storage_info(session, config, actor):
    require(session, config, actor, Permission.SETTINGS)
    path = session.bind.url.database
    try:
        size = sum(p.stat().st_size for p in (Path(path), Path(path + '-wal')) if p.exists()) if path and path != ':memory:' else None
    except OSError:
        size = None
    return {'bytes':size, 'disk':disk_info(session), 'user_bytes':0, 'receipt_bytes':0,
            'reusable_bytes':session.scalar(text('PRAGMA freelist_count')) * session.scalar(text('PRAGMA page_size')),
            'reservations':session.scalar(select(func.count()).select_from(Reservation)),
            'archived':session.scalar(select(func.count()).select_from(ReservationArchive)),
            'receipts':session.scalar(select(func.count()).select_from(Receipt).where(Receipt.deleted_at.is_(None))),
            'files':session.scalar(select(func.count()).select_from(Payment).where(Payment.receipt_file_id.is_not(None)))}
