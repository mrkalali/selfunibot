from datetime import UTC, datetime, timedelta

import jdatetime
from sqlalchemy import func, select

from database import enqueue, put_setting
from models import Payment, PaymentStatus, RoleName, User, ReservationGroup
from permissions import DomainError, Permission, audit, effective_roles, require
from services.common import clean, number


def save_group(session, config, actor, name, active=True, can_reserve=True, daily_quota=3, allowed_meals=None, group_id=None):
    require(session, config, actor, Permission.GROUPS)
    import secrets
    from models import Meal
    meals = list(Meal) if allowed_meals is None else allowed_meals
    if not set(meals) <= set(Meal):
        raise DomainError('وعده مجاز نیست.')
    name = clean(name, 80, 2)
    if session.scalar(select(ReservationGroup.id).where(ReservationGroup.name == name, ReservationGroup.id != (group_id or 0))):
        raise DomainError('نام گروه تکراری است.')
    group = session.get(ReservationGroup, group_id) if group_id else ReservationGroup(code='G'+secrets.token_hex(6))
    if not group:
        raise DomainError('گروه پیدا نشد.')
    group.name, group.active, group.can_reserve = name, active, can_reserve
    group.daily_quota, group.allowed_meals = number(daily_quota, 0, 100), meals
    session.add(group)
    session.flush()
    audit(session, actor, 'group_saved', group.id)
    return group

EDITABLE_SETTINGS = {
    "allow_undisclosed_gender": "اجازه عدم اعلام جنسیت",
    "gender_reports": "گزارش تفکیک جنسیت",
    "hold_minutes": "مهلت ارسال رسید به دقیقه",
    "review_hold_minutes": "مدت نگهداری ظرفیت هنگام بررسی به دقیقه",
}


def configure(session, config, actor, key, value):
    require(session, config, actor, Permission.SETTINGS)
    if key not in EDITABLE_SETTINGS:
        raise DomainError("تنظیم قابل تغییر نیست.")
    if key.endswith("minutes"):
        value = number(value, 1, 10080)
    elif value not in {"true", "false", True, False}:
        raise DomainError("مقدار تنظیم باید بله یا خیر باشد.")
    else:
        value = value is True or value == "true"
    put_setting(session, key, value)
    audit(session, actor, "setting_changed", key)


def broadcast(session, config, actor, group, message):
    require(session, config, actor, Permission.BROADCAST)
    groups = announcement_groups(session)
    if group not in groups:
        raise DomainError("گروه مخاطب مجاز نیست.")
    message = clean(message, 2000)
    count = 0
    for user in session.scalars(
        select(User).where(User.chat_id.is_not(None), User.blocked.is_(False))
    ):
        matches = announcement_recipient(session, config, user, group)
        if matches:
            enqueue(
                session,
                user.chat_id,
                "📢 اطلاعیه دانشگاه\n\n" + message,
                actor_id=actor.id,
                permission=Permission.BROADCAST,
                group=group, open_action='home',
            )
            count += 1
    audit(session, actor, "broadcast_queued", f"{group}:{count}")
    return count


def announcement_recipient(session, config, user, group):
    if group.startswith('group:'):
        defined = session.get(ReservationGroup,int(group.split(':')[1]))
        return not user.blocked and defined is not None and defined.active and user.group_id==defined.id
    return not user.blocked and (group=='all' or str(user.category)==group
        or str(user.gender)==group or group in effective_roles(session,config,user))


def announcement_groups(session):
    from models import Role
    from services.common import label
    groups = {key:label(key) for key in ['all', *RoleName, 'MALE','FEMALE']}
    groups.update({r.name:r.title for r in session.scalars(select(Role).where(Role.active))})
    groups.update({f'group:{g.id}':f'گروه رزرو: {g.name}' for g in session.scalars(select(ReservationGroup).where(ReservationGroup.active))})
    return groups


def financial_report(session, config, actor, day, period):
    require(session, config, actor, Permission.FINANCE)
    # Persian calendar periods, converted to UTC using the configured timezone.
    jalali = jdatetime.date.fromgregorian(date=day)
    if period == "day":
        first, end = day, day + timedelta(days=1)
    elif period == "month":
        first = jdatetime.date(jalali.year, jalali.month, 1).togregorian()
        end = jdatetime.date(
            jalali.year + (jalali.month == 12), jalali.month % 12 + 1, 1
        ).togregorian()
    elif period == "year":
        first = jdatetime.date(jalali.year, 1, 1).togregorian()
        end = jdatetime.date(jalali.year + 1, 1, 1).togregorian()
    else:
        raise DomainError("دوره گزارش نامعتبر است.")
    begin = datetime.combine(first, datetime.min.time(), config.tz).astimezone(UTC)
    finish = datetime.combine(end, datetime.min.time(), config.tz).astimezone(UTC)
    count, total = session.execute(
        select(
            func.count(Payment.id), func.coalesce(func.sum(Payment.expected_amount), 0)
        ).where(
            Payment.status == PaymentStatus.APPROVED,
            Payment.reviewed_at >= begin,
            Payment.reviewed_at < finish,
        )
    ).one()
    refunded = session.scalar(
        select(func.coalesce(func.sum(Payment.expected_amount), 0)).where(
            Payment.refunded_at >= begin, Payment.refunded_at < finish
        )
    )
    liability = session.scalar(
        select(func.coalesce(func.sum(Payment.expected_amount), 0)).where(
            Payment.needs_refund.is_(True), Payment.refunded_at.is_(None)
        )
    )
    return {
        "count": count,
        "received": total,
        "refunded": refunded,
        "net": total - refunded,
        "refund_liability": liability,
        "start": first,
        "end": end,
    }


def reservation_counts(session, day):
    from models import Reservation, MealMenu, ReservationStatus as RS
    counts = dict(session.execute(select(Reservation.status, func.count(Reservation.id))
        .join(MealMenu).where(MealMenu.meal_date == day).group_by(Reservation.status)).all())
    return {'total':sum(counts.values()), 'confirmed':counts.get(RS.CONFIRMED,0)+counts.get(RS.COLLECTED,0),
            'pending':counts.get(RS.PENDING_PAYMENT,0)+counts.get(RS.PAYMENT_REVIEW,0),
            'cancelled':counts.get(RS.CANCELLED,0), 'expired':counts.get(RS.EXPIRED,0),
            'collected':counts.get(RS.COLLECTED,0), 'uncollected':counts.get(RS.CONFIRMED,0)}


def reservation_range(session, config, actor, first, last):
    from models import Reservation, MealMenu
    from services.common import parse_date
    from services.reservation_service import ACTIVE
    require(session, config, actor, Permission.RESERVATIONS)
    first, last = parse_date(str(first)), parse_date(str(last))
    if first > last:
        raise DomainError('تاریخ شروع نباید پس از تاریخ پایان باشد.')
    # Service dates are Date columns, not UTC instants: BETWEEN includes both days.
    users, count = session.execute(select(func.count(func.distinct(Reservation.user_id)), func.count(Reservation.id))
        .join(MealMenu).where(MealMenu.meal_date.between(first, last), Reservation.status.in_(ACTIVE))).one()
    return users, count


def food_statistics(session, config, actor, day):
    from models import Food, MealMenu, Reservation
    from sqlalchemy import literal
    from permissions import allowed
    from database import get_setting
    require(session, config, actor, Permission.KITCHEN)
    gender = Reservation.gender if allowed(session, config, actor, Permission.GENDER) and get_setting(session,config,'gender_reports') else literal(None)
    return session.execute(select(MealMenu.id, Food.name, MealMenu.meal, Reservation.status,
            Reservation.group_name, Reservation.category, gender, func.count(Reservation.id))
        .select_from(MealMenu).join(Food).outerjoin(Reservation, Reservation.menu_id == MealMenu.id)
        .where(MealMenu.meal_date == day).group_by(MealMenu.id, Food.name, MealMenu.meal,
            Reservation.status, Reservation.group_name, Reservation.category, gender)
        .order_by(MealMenu.id)).all()


def reservation_report(session, config, actor, day, offset=0, limit=11):
    from models import Food, MealMenu, Reservation
    require(session, config, actor, Permission.RESERVATIONS)
    latest = select(func.max(Payment.id)).where(Payment.reservation_id == Reservation.id).correlate(Reservation).scalar_subquery()
    return session.execute(select(Reservation, User, MealMenu, Payment, Food.name)
        .join(User, User.id == Reservation.user_id).join(MealMenu, MealMenu.id == Reservation.menu_id)
        .join(Food, Food.id == MealMenu.food_id).outerjoin(Payment, Payment.id == latest)
        .where(MealMenu.meal_date == day).order_by(Reservation.id).offset(offset).limit(limit)).all()
