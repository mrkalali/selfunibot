from datetime import timedelta, datetime, time

from sqlalchemy import delete, func, literal, select

from database import enqueue, get_setting
from models import (
    Food,
    MealMenu,
    Payment,
    PaymentCard,
    PaymentStatus,
    Reservation,
    User,
    utcnow,
    ReservationGroup, FoodPrice,
)
from models import ReservationStatus as RS
from permissions import (
    DomainError,
    Permission,
    allowed,
    audit,
    require,
    require_registered,
)
from services.common import clean, number, deadline, today, TEHRAN

HELD = (RS.PENDING_PAYMENT, RS.PAYMENT_REVIEW)
ACTIVE = (*HELD, RS.CONFIRMED, RS.COLLECTED)


def save_food(session, config, actor, name, price=None, food_id=None, active=True):
    require(session, config, actor, Permission.MENU)
    name = clean(name, 120, 2)
    uniform_price = price
    price = number(price) if price is not None else 0
    food = session.get(Food, food_id) if food_id else Food()
    if food is None:
        raise DomainError("غذا پیدا نشد.")
    if food_id and not active and food_has_current_reservations(session, food_id):
        raise DomainError('این غذا رزرو جاری یا آینده دارد و فعلاً قابل بایگانی نیست.')
    duplicate = session.scalar(
        select(Food.id).where(Food.name == name, Food.id != (food_id or 0))
    )
    if duplicate:
        raise DomainError("غذایی با این نام وجود دارد.")
    food.name, food.price, food.active = name, price, active
    session.add(food)
    session.flush()
    # Compatibility for explicit callers supplying one uniform tariff. The UI
    # always supplies individual group prices, never an implicit free fallback.
    if uniform_price is not None:
        for group in session.scalars(select(ReservationGroup).where(ReservationGroup.active)):
            set_price(session, config, actor, food.id, group.id, price)
    audit(session, actor, "food_saved", food.id)
    return food


def food_has_current_reservations(session, food_id):
    return bool(session.scalar(select(Reservation.id).join(MealMenu).where(
        MealMenu.food_id == food_id, Reservation.status.in_(ACTIVE),
        (MealMenu.meal_date >= today()) | (MealMenu.collection_end >= utcnow())).limit(1)))


def food_removal_plan(session, config, actor, food_id):
    require(session, config, actor, Permission.MENU)
    from services.storage_service import fingerprint
    food = session.get(Food, food_id)
    if not food:
        raise DomainError('غذا پیدا نشد.')
    if food_has_current_reservations(session, food_id):
        raise DomainError('این غذا رزرو جاری یا آینده دارد و فعلاً قابل حذف یا بایگانی نیست.')
    menus = list(session.execute(select(MealMenu.id, MealMenu.meal_date, MealMenu.active).where(MealMenu.food_id == food_id).order_by(MealMenu.id)))
    bookings = list(session.execute(select(Reservation.id, Reservation.status).join(MealMenu)
                                   .where(MealMenu.food_id == food_id).order_by(Reservation.id)))
    payments = session.scalar(select(func.count()).select_from(Payment).join(Reservation).join(MealMenu).where(MealMenu.food_id == food_id))
    operation = 'archive' if menus else 'delete'
    stamp = fingerprint((food.id, food.name, food.active, food.price, [tuple(m) for m in menus], [tuple(r) for r in bookings], payments))
    return food, {'menus':len(menus), 'reservations':len(bookings), 'payments':payments}, operation, stamp


def remove_food(session, config, actor, food_id, expected):
    from services.storage_service import backup_before_cleanup
    food, _, operation, stamp = food_removal_plan(session, config, actor, food_id)
    if stamp != expected:
        raise DomainError('اطلاعات غذا یا سوابق آن تغییر کرده است؛ دوباره تأیید کنید.')
    backup_before_cleanup(session)
    if operation == 'archive':
        food.active = False
        for menu in session.scalars(select(MealMenu).where(MealMenu.food_id == food_id)):
            menu.active = False
    else:
        session.execute(delete(FoodPrice).where(FoodPrice.food_id == food_id))
        session.delete(food)
    audit(session, actor, 'food_archived' if operation == 'archive' else 'food_deleted', food_id)
    session.flush()
    return operation


def save_menu(
    session,
    config,
    actor,
    *,
    food_id,
    meal_date,
    meal,
    price=None,
    capacity=100,
    reserve_until=None,
    cancel_until=None,
    collection_start=None,
    collection_end=None,
    menu_id=None,
    active=True,
):
    require(session, config, actor, Permission.MENU)
    food = session.get(Food, food_id)
    if not food:
        raise DomainError("غذا پیدا نشد.")
    if meal_date < today():
        raise DomainError('ثبت یا تغییر منوی گذشته مجاز نیست.')
    reserve_until = cancel_until = deadline(meal_date)
    collection_start = datetime.combine(meal_date, time.min, TEHRAN)
    collection_end = datetime.combine(meal_date, time.max, TEHRAN)
    price = food.price if price is None else price
    if (
        reserve_until > collection_start
        or cancel_until > collection_start
        or collection_start >= collection_end
        or collection_start.astimezone(config.tz).date() != meal_date
        or collection_end.astimezone(config.tz).date() != meal_date
    ):
        raise DomainError(
            "مهلت‌ها باید پیش از تحویل باشند؛ بازه تحویل باید در روز وعده قرار بگیرد."
        )
    price, capacity = number(price), number(capacity, maximum=1_000_000)
    menu = session.get(MealMenu, menu_id) if menu_id else MealMenu(reserved_count=0)
    if menu is None:
        raise DomainError("منو پیدا نشد.")
    if (
        menu_id
        and session.scalar(select(Reservation.id).where(Reservation.menu_id == menu.id).limit(1))
        and (menu.food_id, menu.meal_date, menu.meal) != (food_id, meal_date, meal)
    ):
        raise DomainError("غذا، روز و وعده منویی که رزرو دارد قابل تغییر نیست.")
    if capacity < menu.reserved_count:
        raise DomainError("ظرفیت نمی‌تواند کمتر از تعداد رزروهای فعال باشد.")
    if menu_id and menu.active != active:
        for uid in session.scalars(select(Reservation.user_id).where(Reservation.menu_id==menu_id, Reservation.status.in_(ACTIVE)).distinct()):
            enqueue(session,session.get(User,uid).chat_id,f'وضعیت پذیرش رزرو جدید برای منوی {menu_id} تغییر کرد. رزرو موجود شما حفظ شده است؛ در صورت تغییر برنامه، سلف از تیکت اطلاع‌رسانی می‌کند.',open_action='mine:0')
    duplicate = session.scalar(
        select(MealMenu.id).where(
            MealMenu.food_id == food_id,
            MealMenu.meal_date == meal_date,
            MealMenu.meal == meal,
            MealMenu.id != (menu_id or 0),
        )
    )
    if duplicate:
        raise DomainError("این غذا برای این روز و وعده قبلاً ثبت شده است.")
    for key, value in {
        "food_id": food_id,
        "meal_date": meal_date,
        "meal": meal,
        "price": price,
        "capacity": capacity,
        "reserve_until": reserve_until,
        "cancel_until": cancel_until,
        "collection_start": collection_start,
        "collection_end": collection_end,
        "active": active,
    }.items():
        setattr(menu, key, value)
    session.add(menu)
    session.flush()
    audit(session, actor, "menu_saved", menu.id)
    return menu


def set_price(session, config, actor, food_id, group_id, amount):
    require(session, config, actor, Permission.MENU)
    if not session.get(Food, food_id) or not session.get(ReservationGroup, group_id):
        raise DomainError('غذا یا گروه پیدا نشد.')
    row = session.get(FoodPrice, (food_id, group_id))
    if row is None:
        row = FoodPrice(food_id=food_id, group_id=group_id)
        session.add(row)
    row.amount = number(amount)
    audit(session, actor, 'tariff_saved', f'{food_id}:{group_id}')


def quote(session, user, menu):
    group = session.get(ReservationGroup, user.group_id)
    if not group or not group.active or not group.can_reserve or menu.meal not in group.allowed_meals:
        raise DomainError('گروه شما اجازه رزرو این وعده را ندارد.')
    price = session.get(FoodPrice, (menu.food_id, group.id))
    if price is None:
        raise DomainError('تعرفه گروه شما برای این غذا هنوز تعیین نشده است؛ با سلف تماس بگیرید.')
    return price.amount


def copy_menus(session, config, actor, source, target, days=1):
    require(session, config, actor, Permission.MENU)
    if days not in (1, 7) or target < today():
        raise DomainError('بازه کپی معتبر نیست.')
    rows = session.scalars(select(MealMenu).where(MealMenu.meal_date >= source,
        MealMenu.meal_date < source + timedelta(days=days), MealMenu.active).order_by(MealMenu.id)).all()
    if not rows:
        raise DomainError('منوی مبدأ خالی است.')
    # Savepoint makes a conflicting day roll back the entire copy, even for direct callers.
    with session.begin_nested():
        for row in rows:
            save_menu(session, config, actor, food_id=row.food_id, meal_date=target + (row.meal_date-source),
                      meal=row.meal, capacity=row.capacity)
        audit(session, actor, 'menu_copied', f'{source}/{target}')
    return len(rows)


def duplicate_active(session, user_id, menu, exclude=0):
    return session.scalar(
        select(Reservation.id)
        .join(MealMenu)
        .where(
            Reservation.user_id == user_id,
            Reservation.id != exclude,
            Reservation.status.in_(ACTIVE),
            MealMenu.meal_date == menu.meal_date,
            MealMenu.meal == menu.meal,
        )
        .limit(1)
    )


def expire_holds(session, now=None):
    now = now or utcnow()
    rows = session.scalars(
        select(Reservation).where(
            Reservation.status.in_(HELD), Reservation.hold_expires_at <= now
        )
    ).all()
    for row in rows:
        menu = session.get(MealMenu, row.menu_id)
        menu.reserved_count -= 1
        row.status, row.active_slot, row.hold_expires_at = RS.EXPIRED, None, None
        for payment in session.scalars(
            select(Payment).where(
                Payment.reservation_id == row.id,
                Payment.status == PaymentStatus.PENDING,
            )
        ):
            payment.status = PaymentStatus.CANCELLED
        user = session.get(User, row.user_id)
        enqueue(
            session,
            user.chat_id,
            f"مهلت نگهداری ظرفیت رزرو {row.id} پایان یافت. اگر وجهی واریز کرده‌اید، تیکت مالی ثبت کنید.",
            open_action=f'rv:{row.id}', dedupe=f'expiry:{row.id}',
        )
    session.flush()
    return len(rows)


def reserve(session, config, user, menu_id, now=None, expected_amount=None):
    require_registered(user)
    now = now or utcnow()
    expire_holds(session, now)
    menu = session.get(MealMenu, menu_id)
    if not menu or not menu.active or not session.get(Food, menu.food_id).active:
        raise DomainError("این غذا در حال حاضر قابل رزرو نیست.")
    if now >= deadline(menu.meal_date) or menu.meal_date <= today(now):
        raise DomainError('❌ مهلت رزرو این غذا به پایان رسیده است. لطفاً روز دیگری را انتخاب کنید.')
    amount = quote(session, user, menu)
    if expected_amount is not None and amount != expected_amount:
        raise DomainError('تعرفه تغییر کرده است؛ منو را دوباره باز کنید و قیمت جدید را تأیید کنید.')
    group = session.get(ReservationGroup, user.group_id)
    used = session.scalar(select(func.count(Reservation.id)).join(MealMenu).where(
        Reservation.user_id == user.id, Reservation.status.in_(ACTIVE), MealMenu.meal_date == menu.meal_date))
    if used >= group.daily_quota:
        raise DomainError('سهمیه روزانه گروه شما تکمیل شده است.')
    multiple = get_setting(session, config, "allow_multiple_reservations")
    if not multiple and duplicate_active(session, user.id, menu):
        raise DomainError("برای این روز و وعده رزرو فعال دارید.")
    if menu.reserved_count >= menu.capacity:
        raise DomainError("ظرفیت این غذا تکمیل شده است.")
    card = session.scalar(
        select(PaymentCard).where(PaymentCard.active).order_by(PaymentCard.id.desc())
    )
    if amount and card is None:
        raise DomainError("اطلاعات پرداخت هنوز توسط مدیر مالی تنظیم نشده است.")
    reservation = Reservation(
        user_id=user.id,
        menu_id=menu.id,
        amount=amount,
        group_id=group.id, group_name=group.name,
        food_name=session.get(Food, menu.food_id).name,
        category=user.category,
        gender=user.gender,
        status=RS.PENDING_PAYMENT if amount else RS.CONFIRMED,
        active_slot=None if multiple else f"{user.id}:{menu.meal_date}:{menu.meal}",
        hold_expires_at=min(
            now + timedelta(minutes=get_setting(session, config, "hold_minutes")),
            deadline(menu.meal_date),
        )
        if amount
        else None,
    )
    session.add(reservation)
    menu.reserved_count += 1
    session.flush()
    if amount:
        session.add(
            Payment(
                user_id=user.id,
                reservation_id=reservation.id,
                card_id=card.id,
                card_snapshot={k: getattr(card, k) for k in ('number','holder','bank','instructions','title')},
                expected_amount=reservation.amount,
                status=PaymentStatus.PENDING,
            )
        )
    return reservation


def owned(session, user, reservation_id):
    if user.blocked:
        raise DomainError("حساب شما غیرفعال است.")
    row = session.get(Reservation, reservation_id)
    if row is None or row.user_id != user.id:
        raise DomainError("رزرو پیدا نشد یا متعلق به شما نیست.")
    return row


def cancel(session, config, actor, reservation_id, *, administrative=False, now=None, notify=True):
    now = now or utcnow()
    if administrative:
        require(session, config, actor, Permission.RESERVATIONS)
        row = session.get(Reservation, reservation_id)
    else:
        row = owned(session, actor, reservation_id)
    if row and row.status == RS.CANCELLED:
        return row
    if not row or row.status not in (*HELD, RS.CONFIRMED):
        raise DomainError("این رزرو قابل لغو نیست.")
    menu = session.get(MealMenu, row.menu_id)
    if now >= deadline(menu.meal_date):
        raise DomainError("مهلت لغو این رزرو پایان یافته است.")
    row.status, row.active_slot, row.hold_expires_at = RS.CANCELLED, None, None
    menu.reserved_count -= 1
    for payment in session.scalars(
        select(Payment).where(Payment.reservation_id == row.id)
    ):
        if payment.status == PaymentStatus.APPROVED:
            payment.needs_refund = True
        elif payment.status == PaymentStatus.PENDING:
            payment.status = PaymentStatus.CANCELLED
    if administrative:
        audit(session, actor, "reservation_cancelled", row.id)
    if notify:
        enqueue(
            session, session.get(User, row.user_id).chat_id,
            f"رزرو {row.id} لغو شد. بازپرداخت خودکار نیست؛ واریزهای انجام‌شده با واحد مالی پیگیری می‌شوند.",
            open_action=f'rv:{row.id}', dedupe=f'cancel:{row.id}',
        )
    return row


def collect(session, config, actor, reservation_id, *, staff=False, now=None):
    now = now or utcnow()
    if staff:
        require(session, config, actor, Permission.VERIFY_COLLECTION)
        row = session.get(Reservation, reservation_id)
    else:
        row = owned(session, actor, reservation_id)
    if row is None or row.status not in (
        (RS.CONFIRMED, RS.COLLECTED) if staff else (RS.CONFIRMED,)
    ):
        raise DomainError("فقط رزرو تأییدشده و دریافت‌نشده قابل ثبت تحویل است.")
    if staff and row.staff_verified_at:
        raise DomainError("تحویل این رزرو قبلاً توسط مسئول تأیید شده است.")
    menu = session.get(MealMenu, row.menu_id)
    if (
        now.astimezone(TEHRAN).date() != menu.meal_date
    ):
        raise DomainError("اکنون خارج از بازه مجاز دریافت این وعده است.")
    # BEGIN IMMEDIATE serializes the read/transition with other confirmations.
    row.status = RS.COLLECTED
    if row.collected_at is None:
        row.collected_at = now
    if staff:
        row.staff_verified_at, row.staff_verified_by = now, actor.id
        audit(session, actor, "collection_verified", row.id)
    enqueue(
        session,
        session.get(User, row.user_id).chat_id,
        f"✅ {'تأیید مسئول تحویل' if staff else 'اعلام دریافت شما'} برای رزرو {row.id} ثبت شد.",
        open_action=f'rv:{row.id}', dedupe=f'collect:{row.id}:{staff}',
    )
    return row


def kitchen_report(session, config, actor, day):
    require(session, config, actor, Permission.KITCHEN)
    gender = (
        Reservation.gender
        if (
            allowed(session, config, actor, Permission.GENDER)
            and get_setting(session, config, "gender_reports")
        )
        else literal(None)
    )
    rows = session.execute(
        select(
            MealMenu.id,
            Food.name,
            MealMenu.meal,
            Reservation.status,
            gender,
            Reservation.category,
            func.count(Reservation.id),
        )
        .select_from(MealMenu)
        .join(Food)
        .outerjoin(
            Reservation,
            (Reservation.menu_id == MealMenu.id)
            & Reservation.status.in_((RS.CONFIRMED, RS.COLLECTED)),
        )
        .where(MealMenu.meal_date == day)
        .group_by(
            MealMenu.id,
            Food.name,
            MealMenu.meal,
            Reservation.status,
            gender,
            Reservation.category,
        )
    ).all()
    return rows
