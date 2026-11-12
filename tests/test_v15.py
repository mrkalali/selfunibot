"""V15 rules, SQL safeguards, approval workflow and existing signed navigation."""
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from pathlib import Path

import pytest
from sqlalchemy import func, select, text
from sqlalchemy.exc import IntegrityError

from conftest import actor
from database import put_setting
from handlers import Context, dispatch
from models import (AuditLog, MealMenu, Outbox, Payment, Reservation,
                    ReservationStatus as RS, Setting, User, utcnow)
from permissions import DomainError, Permission, allowed
from services import admin_service as reports, reservation_service as reservations, user_service as users
from services.common import parse_date, deadline
from test_handlers import callback
from test_v14 import HandlerUI, choice, start_admin, check_integrity
from test_v13 import grant_manager
from test_payments import submitted


def menu(env, s, days=0, meal='DINNER'):
    old = s.get(MealMenu, env.menu_id)
    return reservations.save_menu(s, env.cfg, actor(s, env, 'super'), food_id=env.food_id,
        meal_date=old.meal_date+timedelta(days=days), meal=meal, capacity=20)


def new_user(env, s, uid=777):
    u = users.identify(s, uid, uid)
    users.register(s, env.cfg, u, {'first_name':'کاربر', 'last_name':'آزمایشی', 'identity_number':str(uid),
        'phone':f'09120000{uid:03d}', 'category':'STUDENT', 'gender':'MALE'})
    return u


def test_report_inclusive_jalali_dates_unique_users_and_invalid_statuses(env):
    with env.db.transaction() as s:
        first = s.get(MealMenu, env.menu_id).meal_date
        last_menu = menu(env, s, 1)
        outside = menu(env, s, 2)
        reservations.reserve(s, env.cfg, actor(s, env), env.menu_id)
        reservations.reserve(s, env.cfg, actor(s, env), last_menu.id)
        reservations.reserve(s, env.cfg, actor(s, env, 'other'), last_menu.id)
        cancelled = reservations.reserve(s, env.cfg, actor(s, env, 'chef'), env.menu_id)
        reservations.cancel(s, env.cfg, actor(s, env, 'chef'), cancelled.id)
        expired = reservations.reserve(s, env.cfg, actor(s, env, 'cafe'), env.menu_id)
        expired.status, expired.active_slot = RS.EXPIRED, None
        reservations.reserve(s, env.cfg, actor(s, env), outside.id)
        assert first == parse_date('۱۴۰۵/۰۸/۱۴')
        assert reports.reservation_range(s, env.cfg, actor(s, env, 'super'), '۱۴۰۵/۰۸/۱۴', '۱۴۰۵/۰۸/۱۵') == (2, 3)
        assert reports.reservation_range(s, env.cfg, actor(s, env, 'cafe'), first, first) == (1, 1)
        assert reports.reservation_range(s, env.cfg, actor(s, env, 'super'), '1405/01/01', '1405/01/02') == (0, 0)
        for start, end in [('1405/08/15','1405/08/14'), ('1405/13/01','1405/13/02')]:
            with pytest.raises(DomainError): reports.reservation_range(s, env.cfg, actor(s, env, 'super'), start, end)
        with pytest.raises(DomainError): reports.reservation_range(s, env.cfg, actor(s, env), first, first)


@pytest.mark.parametrize('sender', [101,104,106])
def test_report_real_buttons_and_exit_controls(env, sender):
    grant_manager(env)
    ui = start_admin(env, sender); ui.send(action='reservationrange')
    with env.db.transaction() as s: day = s.get(MealMenu, env.menu_id).meal_date.isoformat()
    choice(ui, day); choice(ui, day); ui.confirm()
    assert 'کاربران یکتا: 0' in ui.text() and 'رزرو معتبری وجود ندارد' in ui.text()
    assert {'back', 'home'} <= set(ui.view().view['actions'].values())
    ui.send(action='home'); assert 'خوش آمدید' in ui.text()


def test_daily_limit_across_meals_cancellation_and_deadline(env):
    with env.db.transaction() as s:
        other = menu(env, s)
        put_setting(s, 'allow_multiple_reservations', True)
        user = actor(s, env)
        row = reservations.reserve(s, env.cfg, user, env.menu_id)
        with pytest.raises(DomainError, match='شما برای این روز قبلاً غذا رزرو کرده‌اید.'):
            reservations.reserve(s, env.cfg, user, other.id)
        assert s.get(MealMenu, env.menu_id).reserved_count == 1 and other.reserved_count == 0
        reservations.cancel(s, env.cfg, user, row.id)
        fresh = reservations.reserve(s, env.cfg, user, other.id)
        assert fresh.id != row.id and row.status == RS.CANCELLED
        for when in (deadline(other.meal_date), deadline(other.meal_date)+timedelta(hours=2)):
            with pytest.raises(DomainError): reservations.reserve(s, env.cfg, actor(s, env, 'other'), env.menu_id, now=when)


def test_concurrent_booking_different_meals(env):
    with env.db.transaction() as s: second = menu(env, s).id
    def book(mid):
        try:
            with env.db.transaction() as s: reservations.reserve(s, env.cfg, actor(s, env), mid)
            return True
        except DomainError: return False
    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(book, [env.menu_id, second])) == [False, True]
    with env.db.transaction() as s:
        assert s.scalar(select(func.count()).select_from(Reservation)) == 1
        assert s.scalar(select(func.sum(MealMenu.reserved_count))) == 1
        check_integrity(s)


def test_different_food_same_day_and_financial_reactivation_cannot_duplicate(env):
    from services import payment_service as payments
    with env.db.transaction() as s:
        old, payment = submitted(s, env)
        old.hold_expires_at = utcnow() - timedelta(seconds=1)
        reservations.expire_holds(s)
        food = reservations.save_food(s, env.cfg, actor(s, env, 'super'), 'غذای دوم', 100000)
        second = reservations.save_menu(s, env.cfg, actor(s, env, 'super'), food_id=food.id,
            meal_date=s.get(MealMenu, env.menu_id).meal_date, meal='LUNCH', capacity=20)
        fresh = reservations.reserve(s, env.cfg, actor(s, env), second.id)
        with pytest.raises(DomainError): reservations.reserve(s, env.cfg, actor(s, env), env.menu_id)
        with pytest.raises(DomainError): payments.review(s, env.cfg, actor(s, env, 'finance'), payment.id, 'approve')
        assert old.status == RS.EXPIRED and fresh.status == RS.PENDING_PAYMENT
        assert second.reserved_count == 1 and s.get(MealMenu, env.menu_id).reserved_count == 0
        check_integrity(s)


def test_sql_guard_insert_reactivation_and_menu_date_move(env):
    with env.db.transaction() as s:
        row = reservations.reserve(s, env.cfg, actor(s, env), env.menu_id)
        second = menu(env, s)
        next_day = menu(env, s, 1)
        future = reservations.reserve(s, env.cfg, actor(s, env), next_day.id)
        with pytest.raises(IntegrityError), s.begin_nested():
            s.execute(text('INSERT INTO reservations(user_id,menu_id,status,amount,category,gender,created_at,group_name,food_name) '
                           "VALUES (:u,:m,'CONFIRMED',0,'STUDENT','MALE',:t,'','')"), {'u':row.user_id,'m':second.id,'t':utcnow().isoformat()})
        reservations.cancel(s, env.cfg, actor(s, env), row.id)
        reservations.reserve(s, env.cfg, actor(s, env), second.id)
        with pytest.raises(IntegrityError), s.begin_nested():
            s.execute(text("UPDATE reservations SET status='CONFIRMED' WHERE id=:id"), {'id':row.id})
        with pytest.raises(IntegrityError), s.begin_nested():
            s.execute(text('UPDATE meal_menus SET meal_date=:d WHERE id=:id'), {'d':second.meal_date.isoformat(),'id':next_day.id})
        assert future.status == RS.PENDING_PAYMENT
        check_integrity(s)


@pytest.mark.parametrize('sender', [101,104])
@pytest.mark.parametrize('decision', ['approve','reject'])
def test_pending_registration_decision_buttons_notifications_restart_and_stale(env, sender, decision):
    grant_manager(env)
    with env.db.transaction() as s:
        put_setting(s, 'registration_approval', False)  # Legacy setting cannot bypass the rule.
        user = new_user(env, s); uid = user.id
        assert user.registered and not user.approved and not user.blocked
        assert not allowed(s, env.cfg, user, Permission.SELF_SERVICE)
        with pytest.raises(DomainError): reservations.reserve(s, env.cfg, user, env.menu_id)
        with pytest.raises(DomainError): dispatch(Context(s, env.cfg, user), action='menu:dates:0')
        assert {o.actor_id for o in s.scalars(select(Outbox).where(Outbox.payload['_open'].as_string()=='pendingusers:0'))} == {env.ids['super'], env.ids['other']}
    pending = HandlerUI(env, 777); pending.send('/start'); pending.send(action='profile')
    assert 'منتظر تأیید' in pending.text()
    ui = start_admin(env, sender); ui.send(action='pendingusers:0'); ui.send(action=f'user:{uid}')
    assert 'در انتظار تأیید' in ui.text()
    ui.send(action=f'ua:{uid}:{decision}')
    view = ui.view(); code = next(k for k,v in view.view['actions'].items() if v.startswith('fo:'))
    ui.confirm()
    stale = callback(999, sender, code); stale['callback_query']['message']['message_id'] = view.message_id
    ui.process(stale)
    env.db.initialize()
    with env.db.transaction() as s:
        user = s.get(User, uid)
        assert user.approved == (decision=='approve') and user.blocked == (decision=='reject')
        notices = s.scalars(select(Outbox).where(Outbox.payload['chat_id'].as_integer()==777, Outbox.method=='sendMessage')).all()
        assert len(notices)==1
        assert ('✅ پروفایل شما تأیید و فعال شد.' if decision=='approve' else 'رد شد') in notices[0].payload['text']
        with pytest.raises(DomainError): users.manage_user(s, env.cfg, actor(s, env, 'super'), user, decision)
        if decision=='approve': reservations.reserve(s, env.cfg, user, env.menu_id)
        assert s.scalar(select(func.count()).select_from(AuditLog).where(AuditLog.action==f'user_{decision}', AuditLog.target==str(uid))) == 1
        check_integrity(s)


def test_unauthorized_approval_and_banned_user_not_reactivated(env):
    with env.db.transaction() as s:
        user = new_user(env, s)
        for name in ('student','chef'):
            with pytest.raises(DomainError): users.manage_user(s, env.cfg, actor(s, env, name), user, 'approve')
        user.blocked = True
        with pytest.raises(DomainError): users.manage_user(s, env.cfg, actor(s, env, 'super'), user, 'approve')
        assert user.blocked and not user.approved


def test_registration_notice_routes_through_application_and_approval_delivery(env):
    from test_navigation import UI
    with env.db.transaction() as s: uid = new_user(env, s).id
    ui = UI(env, 777); ui.send('/start')
    assert 'در انتظار تأیید' in ui.text()
    with env.db.transaction() as s:
        notice = s.scalar(select(Outbox).where(Outbox.payload['_open'].as_string()=='pendingusers:0'))
        assert notice.sent_at and not notice.failed
    ui.sender = 101; ui.seq += 1
    event = callback(ui.seq, 101, f'notice:{notice.id}')
    event['callback_query']['message']['message_id'] = notice.payload['_delivered_message_id']
    ui.process(event)
    assert 'کاربران در انتظار تأیید' in ui.text()
    ui.send(action=f'user:{uid}'); ui.send(action=f'ua:{uid}:approve'); ui.confirm()
    assert any(method=='sendMessage' and payload.get('chat_id')==777 and 'پروفایل شما تأیید و فعال شد' in payload.get('text','')
               for method,payload in ui.api.calls)
    ui.sender = 777; ui.send('/start')
    assert 'menu:dates:0' in ui.view().view['actions'].values()


def test_v5_upgrade_preserves_legacy_duplicates_finances_and_existing_user_status(env):
    with env.db.transaction() as s:
        original = reservations.reserve(s, env.cfg, actor(s, env), env.menu_id)
        pid = s.scalar(select(Payment.id)); rid = original.id
        actor(s, env, 'other').blocked = True
    with env.db.engine.begin() as c:
        c.exec_driver_sql('DROP TRIGGER reservation_daily_insert')
        c.exec_driver_sql('DROP TRIGGER reservation_daily_update')
        c.exec_driver_sql('DROP TRIGGER reservation_daily_menu_move')
        c.exec_driver_sql("UPDATE settings SET value='5' WHERE key='schema_version'")
        c.exec_driver_sql("INSERT INTO reservations(user_id,menu_id,status,amount,category,gender,created_at,group_name,food_name) SELECT user_id,menu_id,status,amount,category,gender,created_at,group_name,food_name FROM reservations WHERE id=?", (rid,))
    env.db.initialize(); env.db.initialize()
    with env.db.transaction() as s:
        assert s.get(Setting, 'schema_version').value == 6
        assert s.scalar(select(func.count()).select_from(Reservation)) == 2
        assert s.get(Payment, pid).reservation_id == rid
        assert actor(s, env).approved and actor(s, env, 'other').blocked
        with pytest.raises(DomainError): reservations.reserve(s, env.cfg, actor(s, env), env.menu_id)
        check_integrity(s)
    assert len(list((Path(env.db.engine.url.database).parent/'backups').glob('*.db'))) == 1
