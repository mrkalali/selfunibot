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
from services.common import DIGITS, parse_date, deadline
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
    users.register(s, env.cfg, u, {'first_name':'مریم', 'last_name':'رضایی', 'identity_number':str(uid),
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
    assert 'در انتظار تأیید' in pending.text()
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
        assert user.approved == (decision=='approve') and user.rejected == (decision=='reject') and not user.blocked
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
        assert s.get(Setting, 'schema_version').value == 7
        assert s.scalar(select(func.count()).select_from(Reservation)) == 2
        assert s.get(Payment, pid).reservation_id == rid
        assert actor(s, env).approved and actor(s, env, 'other').blocked
        with pytest.raises(DomainError): reservations.reserve(s, env.cfg, actor(s, env), env.menu_id)
        check_integrity(s)
    assert len(list((Path(env.db.engine.url.database).parent/'backups').glob('*.db'))) == 1


# V15.1: registration uses the real existing forms, callbacks, and isolated DB.
def registration_data(**changes):
    return dict(first_name='مریم', last_name='رضایی', identity_number='۷۷۷۰۰۱',
                phone='۰۹۱۲۳۴۵۶۷۸۹', gender='FEMALE', category='STUDENT') | changes


def fill_registration(ui, **changes):
    data = registration_data(**changes)
    for key in ('first_name', 'last_name', 'identity_number', 'phone'):
        ui.send(data[key])
    choice(ui, data['gender']); choice(ui, data['category'])


@pytest.mark.parametrize('command', ['/start', 'شروع'])
def test_v151_application_start_resume_restart_keeps_draft_separate(env, command):
    from test_navigation import UI
    from models import Conversation
    ui = UI(env, 777); ui.send(command)
    assert 'ثبت‌نام' in ui.text()
    assert any(m == 'sendMessage' and 'ثبت‌نام' in p.get('text', '') and p['chat_id'] == 777 for m,p in ui.api.calls)
    ui.send('مریم'); ui.send(command)
    assert ui.state().data['values'] == {'first_name':'مریم'}
    with env.db.transaction() as s:
        user = s.scalar(select(User).where(User.bale_id == 777)); uid = user.id
        assert user.registration_status == 'UNREGISTERED'
        assert user.first_name == '' and user.phone is None and not user.registered
        assert s.get(Conversation, uid).data['values']['first_name'] == 'مریم'
    admin = start_admin(env, 101); admin.send(action='pendingusers:0')
    assert f'user:{uid}' not in admin.view().view['actions'].values()
    admin.send(action='home'); admin.send(action='admin'); admin.send(action='users:0')
    assert f'user:{uid}' not in admin.view().view['actions'].values()
    ui.send(action='registerrestart'); assert ui.state().data['values'] == {}
    with env.db.transaction() as s:
        assert s.scalar(select(func.count()).select_from(User).where(User.bale_id == 777)) == 1


@pytest.mark.parametrize('field,value', [
    ('first_name',''), ('first_name','نام'), ('first_name','123'), ('first_name','unknown'),
    ('last_name',None), ('last_name','...'), ('last_name','نام خانوادگی'),
    ('identity_number',''), ('identity_number','---'), ('identity_number','???'),
    ('phone',''), ('phone','123'), ('phone',None), ('category',None), ('gender','invalid'),
])
def test_v151_invalid_or_missing_fields_never_register(env, field, value):
    with env.db.transaction() as s:
        user = users.identify(s, 777, 777)
        for data in (registration_data(**{field:value}), {k:v for k,v in registration_data().items() if k != field}):
            with pytest.raises(DomainError), s.begin_nested(): users.register(s, env.cfg, user, data)
            assert not user.registered and user.phone is None and user.first_name == ''


@pytest.mark.parametrize('field,value', [('identity_number','۱۰۳'), ('phone','+۹۸۹۱۲۰۰۰۰۱۰۳')])
def test_v151_duplicate_identity_or_phone_normalizes_before_check(env, field, value):
    with env.db.transaction() as s:
        user = users.identify(s, 777, 777)
        with pytest.raises(DomainError, match='قبلاً ثبت شده'):
            users.register(s, env.cfg, user, registration_data(**{field:value}))
        assert not user.registered


@pytest.mark.parametrize('category,ident', [('STUDENT','۷۷۷۰۰۱'), ('STAFF','EMP-۷۷۷'), ('FACULTY','FAC-۷۷۷')])
def test_v151_real_form_submission_pending_and_duplicate_confirmation(env, category, ident):
    with env.db.transaction() as s: uid = users.identify(s, 777, 777).id
    ui = HandlerUI(env, 777); ui.send('/start')
    fill_registration(ui, category=category, identity_number=ident)
    view = ui.view(); code = next(k for k,v in view.view['actions'].items() if v.startswith('fo:'))
    ui.confirm()
    stale = callback(999, 777, code); stale['callback_query']['message']['message_id'] = 500
    ui.process(stale)
    env.db.initialize()
    with env.db.transaction() as s:
        user = s.get(User, uid)
        assert user.registration_status == 'PENDING' and user.phone == '09123456789'
        assert user.identity_number == ident.translate(DIGITS)
        with pytest.raises(DomainError): reservations.reserve(s, env.cfg, user, env.menu_id)
        with pytest.raises(DomainError): users.register(s, env.cfg, user, registration_data())
        assert s.scalar(select(func.count()).select_from(User).where(User.bale_id == 777)) == 1
    admin = start_admin(env, 101); admin.send(action='pendingusers:0'); admin.send(action=f'user:{uid}')
    assert all(part in admin.text() for part in ('مریم رضایی', '09123456789', '777', 'در انتظار تأیید'))
    actions = set(admin.view().view['actions'].values())
    assert {f'ua:{uid}:approve', f'ua:{uid}:reject', f'userdelete:{uid}', 'back'} <= actions
    assert f'ua:{uid}:block' not in actions


@pytest.mark.parametrize('contact', [
    {'user_id':777,'phone_number':'+989123456789'},
    {'user_id':778,'phone_number':'09123456789'},
    {'phone_number':'09123456789'},
])
def test_v151_application_contact_sharing_and_manual_fallback(env, contact):
    from test_navigation import UI
    ui = UI(env, 777); ui.send('/start')
    for value in ('مریم','رضایی','777001'): ui.send(value)
    assert any(p.get('reply_markup', {}).get('keyboard', [[{}]])[0][0].get('request_contact') for _,p in ui.api.calls)
    ui.send(contact=contact)
    if contact.get('user_id') != 777:
        assert ui.state().data['step'] == 3 and 'دستی' in ui.text()
        ui.send('۰۹۱۲۳۴۵۶۷۸۹')
    assert ui.state().data['values']['phone'] == '09123456789'
    assert any(p.get('reply_markup', {}).get('remove_keyboard') for _,p in ui.api.calls)
    choice(ui, 'FEMALE'); choice(ui, 'STUDENT'); ui.confirm()
    assert 'در انتظار تأیید' in ui.text()


@pytest.mark.parametrize('sender', [101,104])
def test_v151_rejected_user_resubmits_and_stale_admin_confirmation_fails(env, sender):
    grant_manager(env)
    with env.db.transaction() as s: uid = new_user(env, s).id
    # The other administrator's pending confirmation must not approve a later application.
    stale_admin = start_admin(env, 104 if sender == 101 else 101)
    stale_admin.send(action='pendingusers:0'); stale_admin.send(action=f'user:{uid}'); stale_admin.send(action=f'ua:{uid}:approve')
    admin = start_admin(env, sender); admin.send(action='pendingusers:0'); admin.send(action=f'user:{uid}')
    admin.send(action=f'ua:{uid}:reject'); admin.confirm()
    with env.db.transaction() as s:
        user = s.get(User, uid); assert user.registration_status == 'REJECTED' and not user.blocked
        with pytest.raises(DomainError): reservations.reserve(s, env.cfg, user, env.menu_id)
    ui = HandlerUI(env, 777); ui.send('شروع'); fill_registration(ui); ui.confirm()
    with pytest.raises(DomainError, match='تغییر کرده'): stale_admin.confirm()
    admin.send(action='home'); admin.send(action='admin'); admin.send(action='pendingusers:0'); admin.send(action=f'user:{uid}')
    admin.send(action=f'ua:{uid}:approve'); admin.confirm(); env.db.initialize()
    with env.db.transaction() as s:
        assert s.get(User, uid).registration_status == 'ACTIVE'
        reservations.reserve(s, env.cfg, s.get(User, uid), env.menu_id)
        check_integrity(s)


@pytest.mark.parametrize('sender', [101,104])
def test_v151_actual_hard_delete_and_same_bale_reregistration(env, sender):
    from models import Conversation, Navigation
    grant_manager(env)
    with env.db.transaction() as s: uid = new_user(env, s).id
    ui = HandlerUI(env, 777); ui.send('/start')
    admin = start_admin(env, sender); admin.send(action='pendingusers:0'); admin.send(action=f'user:{uid}')
    admin.send(action=f'userdelete:{uid}'); admin.send(action='cancel')
    with env.db.transaction() as s: assert s.get(User, uid)
    admin.send(action=f'userdelete:{uid}'); admin.confirm()
    assert 'واقعاً' in admin.text() and f'user:{uid}' not in admin.view().view['actions'].values()
    with env.db.transaction() as s:
        assert not s.get(User, uid) and not s.get(Conversation, uid) and not s.get(Navigation, uid)
        check_integrity(s)
    env.db.initialize()
    with env.db.transaction() as s:
        fresh = users.identify(s, 777, 777)
        assert fresh.id > uid and fresh.registration_status == 'UNREGISTERED' and not fresh.blocked
    ui.send('/start'); fill_registration(ui); ui.confirm()
    with env.db.transaction() as s:
        assert s.scalar(select(User).where(User.bale_id == 777)).registration_status == 'PENDING'
        check_integrity(s)


def test_v151_legacy_preview_owner_only_reset_history_and_verified_backup(env):
    import sqlite3
    from models import Receipt, RoleName, UserRole
    grant_manager(env)
    with env.db.transaction() as s:
        reservation, payment = submitted(s, env); rid, pid = reservation.id, payment.id
        # Existing active and incomplete legacy accounts both fall in the explicit all scope.
        users.identify(s, 777, 777)
        banned = users.identify(s, 778, 778); banned.blocked = True
        before = (payment.receipt_hash, payment.receipt_file_id, reservation.status, reservation.active_slot)
        with pytest.raises(DomainError): users.legacy_reset_plan(s, env.cfg, actor(s, env, 'other'), 'all')
    admin = start_admin(env, 101); admin.send(action='legacyusers'); admin.send(action='legacyusers:all')
    assert 'قابل بازنشانی: 2' in admin.text() and 'دارای سوابق وابسته: 1' in admin.text()
    admin.send(action='cancel')
    with env.db.transaction() as s: assert actor(s, env).registered
    admin.send(action='legacyusers:all'); admin.confirm()
    assert 'بازنشانی موفق: 2' in admin.text() and 'ناموفق: 0' in admin.text()
    with env.db.transaction() as s:
        user = actor(s, env); assert user.registration_status == 'UNREGISTERED' and not user.blocked
        p, r = s.get(Payment, pid), s.get(Reservation, rid)
        assert before == (p.receipt_hash, p.receipt_file_id, r.status, r.active_slot)
        assert s.get(Receipt, pid)
        for name in ('super','other','finance','chef','cafe'): assert actor(s, env, name).registered
        assert s.scalar(select(User).where(User.bale_id == 778)).blocked
        assert s.get(UserRole, (env.ids['other'], RoleName.GENERAL_MANAGER))
        with pytest.raises(DomainError): users.legacy_reset_plan(s, env.cfg, actor(s, env, 'super'), 'all')
        check_integrity(s)
    backups = list((Path(env.db.engine.url.database).parent/'backups').glob('*.db'))
    assert len(backups) == 1
    with sqlite3.connect(backups[0]) as copied:
        assert copied.execute('PRAGMA integrity_check').fetchone() == ('ok',)
        assert copied.execute('PRAGMA foreign_key_check').fetchall() == []
        assert copied.execute('SELECT approved FROM users WHERE id=?', (env.ids['student'],)).fetchone() == (1,)
    # Same identity is reused, so re-registration cannot bypass an existing daily entitlement.
    ui = HandlerUI(env, 103); ui.send('/start'); fill_registration(ui, identity_number='103', phone='09120000103'); ui.confirm()
    with env.db.transaction() as s:
        users.manage_user(s, env.cfg, actor(s, env, 'super'), actor(s, env), 'approve')
        with pytest.raises(DomainError, match='قبلاً غذا'): reservations.reserve(s, env.cfg, actor(s, env), env.menu_id)


def test_v151_backup_failure_and_changed_preview_leave_users_untouched(env, monkeypatch):
    import sqlite3
    from services import storage_service
    with env.db.transaction() as s:
        u = new_user(env, s); uid = u.id
        plan = users.legacy_reset_plan(s, env.cfg, actor(s, env, 'super'), 'all')
        users.manage_user(s, env.cfg, actor(s, env, 'super'), u, 'approve')
        with pytest.raises(DomainError, match='تغییر کرده'):
            users.reset_legacy_users(s, env.cfg, actor(s, env, 'super'), 'all', plan['fingerprint'])
    def failure(_): raise sqlite3.DatabaseError('backup failed')
    monkeypatch.setattr(storage_service, 'backup', failure)
    with env.db.transaction() as s:
        root = actor(s, env, 'super'); plan = users.legacy_reset_plan(s, env.cfg, root, 'all')
        with pytest.raises(DomainError, match='پشتیبان'):
            users.reset_legacy_users(s, env.cfg, root, 'all', plan['fingerprint'])
        assert s.get(User, uid).approved and not s.get(Setting, users.RESET_KEY)
        check_integrity(s)


def test_v151_v6_migration_adds_columns_without_unblocking_or_modifying_history(env):
    with env.db.transaction() as s:
        user = new_user(env, s); uid = user.id
        actor(s, env, 'other').blocked = True
        reservations.reserve(s, env.cfg, actor(s, env), env.menu_id)
    with env.db.engine.begin() as c:
        c.exec_driver_sql('ALTER TABLE users DROP COLUMN registration_token')
        c.exec_driver_sql('ALTER TABLE users DROP COLUMN rejected')
        c.exec_driver_sql("UPDATE settings SET value='6' WHERE key='schema_version'")
    env.db.initialize(); env.db.initialize()
    with env.db.transaction() as s:
        assert s.get(Setting, 'schema_version').value == 7
        assert s.get(User, uid).registration_status == 'PENDING'
        assert actor(s, env, 'other').blocked and actor(s, env).approved
        assert s.scalar(select(func.count()).select_from(Reservation)) == 1
        plan = users.legacy_reset_plan(s, env.cfg, actor(s, env, 'super'), 'legacy')
        assert {uid, env.ids['student']} <= set(plan['ids'])
        check_integrity(s)


def test_v151_registration_back_cancel_and_restart_retire_contact_keyboard(env):
    from test_navigation import UI
    ui = UI(env, 777); ui.send('/start')
    for value in ('مریم','رضایی','777001'): ui.send(value)
    ui.send('/start')  # Also exercise a saved phone-page snapshot with the keyboard flag.
    ui.send('09123456789'); ui.send(action='back')
    assert ui.state().data['step'] == 3
    keyboards = [p['reply_markup'] for _,p in ui.api.calls if 'reply_markup' in p and 'inline_keyboard' not in p['reply_markup']]
    assert keyboards[-1]['keyboard'][0][0]['request_contact']
    ui.send(action='cancel'); assert ui.state() is None
    assert any(p.get('reply_markup', {}).get('remove_keyboard') for _,p in ui.api.calls)
    ui.send('/start'); ui.send('مریم'); ui.send(action='registerrestart')
    ui.send(action='back')
    assert ui.state() is None  # Restarted draft cannot be restored from old navigation history.


def test_v151_incomplete_legacy_profile_cannot_be_approved_or_listed(env):
    with env.db.transaction() as s:
        user = users.identify(s, 777, 777); user.registered = True; uid = user.id
        with pytest.raises(DomainError): users.manage_user(s, env.cfg, actor(s, env, 'super'), user, 'approve')
    admin = start_admin(env, 101); admin.send(action='pendingusers:0')
    assert f'user:{uid}' not in admin.view().view['actions'].values()


def test_v151_unauthorized_reset_routes_and_hard_delete_history_rejected(env):
    with env.db.transaction() as s:
        user = actor(s, env); root = actor(s, env, 'super')
        for action in ('legacyusers', 'legacyusers:all', f'registrationdelete:{env.ids["other"]}'):
            with pytest.raises(DomainError): dispatch(Context(s, env.cfg, user), action=action)
        reservation, payment = submitted(s, env)
        _, _, counts, stamp = users.user_removal_plan(s, env.cfg, root, user.id)
        assert counts['reservations'] and counts['payments']
        with pytest.raises(DomainError, match='سوابق'): users.remove_user(s, env.cfg, root, user.id, stamp)
        assert s.get(Reservation, reservation.id) and s.get(Payment, payment.id)
        check_integrity(s)


def test_v151_backup_verifies_foreign_keys_before_allowing_cleanup(tmp_path):
    import sqlite3
    from migrations import backup
    path = tmp_path/'invalid.db'
    with sqlite3.connect(path) as conn:
        conn.executescript('CREATE TABLE users (id INTEGER PRIMARY KEY); '
                           'CREATE TABLE refs (user_id INTEGER REFERENCES users(id)); INSERT INTO refs VALUES (999);')
    with pytest.raises(sqlite3.DatabaseError, match='integrity'): backup(path)


def test_v151_old_user_page_cannot_review_a_resubmitted_application(env):
    with env.db.transaction() as s: uid = new_user(env, s).id
    ui = start_admin(env, 101); ui.send(action='pendingusers:0'); ui.send(action=f'user:{uid}')
    with env.db.transaction() as s:
        target = s.get(User, uid)
        users.manage_user(s, env.cfg, actor(s, env, 'super'), target, 'reject')
        users.register(s, env.cfg, target, registration_data())
    with pytest.raises(DomainError, match='تغییر کرده'): ui.send(action=f'ua:{uid}:approve')
    with env.db.transaction() as s: assert s.get(User, uid).registration_status == 'PENDING'


def test_v151_bulk_reset_reports_failed_rows_and_rolls_them_back(env, monkeypatch):
    with env.db.transaction() as s: uid = new_user(env, s).id
    original = users.reset_registration
    def fail_one(session, admin, target, **kwargs):
        original(session, admin, target, **kwargs)
        if target.id == uid: raise DomainError('simulated row failure')
    monkeypatch.setattr(users, 'reset_registration', fail_one)
    with env.db.transaction() as s:
        root = actor(s, env, 'super'); plan = users.legacy_reset_plan(s, env.cfg, root, 'all')
        assert users.reset_legacy_users(s, env.cfg, root, 'all', plan['fingerprint']) == (2,4,1)
    with env.db.transaction() as s:
        assert s.get(User, uid).registration_status == 'PENDING'
        assert actor(s, env).registration_status == 'UNREGISTERED'
        assert actor(s, env, 'other').registration_status == 'UNREGISTERED'
        assert s.get(Setting, users.RESET_KEY).value['failed'] == [uid]
        check_integrity(s)


@pytest.mark.parametrize('sender', [101, 104, 106])
def test_v152_delivery_filters_before_pagination_and_preserves_history(env, sender):
    from models import Receipt, ReservationArchive
    from test_v10 import free_reservation
    grant_manager(env)
    with env.db.transaction() as s:
        review, payment = submitted(s, env)
        confirmed = reservations.reserve(s, env.cfg, actor(s, env, 'other'), env.menu_id)
        confirmed.status, confirmed.hold_expires_at = RS.CONFIRMED, None
        expected = [review.id, confirmed.id]
        # Recent expired records must not consume either page's slots.
        for rid in range(3, 34):
            status = RS.CANCELLED if rid % 3 == 0 else RS.EXPIRED
            free_reservation(s, env, rid, status)
            if status != RS.EXPIRED:
                expected.append(rid)
        archived = free_reservation(s, env, 34)
        s.add(ReservationArchive(reservation_id=archived.id, archived_by=env.ids['super']))
        s.flush()
        expected.sort(reverse=True)
        before = {model.__tablename__:s.execute(select(model.__table__).order_by(list(model.__table__.primary_key)[0])).all()
                  for model in (Reservation, Payment, Receipt, ReservationArchive, MealMenu)}
    ui = start_admin(env, sender); ui.send(action='reservations:0')
    def visible():
        return [int(v.split(':')[1]) for v in ui.view().view['actions'].values() if v.startswith('ar:')]
    assert visible() == expected[:10]
    assert {'reservations:10', 'back', 'home'} <= set(ui.view().view['actions'].values())
    ui.send(action='reservations:10'); assert visible() == expected[10:]
    assert f'ar:{review.id}' in ui.view().view['actions'].values()
    assert f'ar:{confirmed.id}' in ui.view().view['actions'].values()
    assert 'reservations:20' not in ui.view().view['actions'].values()
    ui.send(action='reservations:0'); assert visible() == expected[:10]
    ui.send(action='back'); assert visible() == expected[10:]
    ui.send(action='back'); assert visible() == expected[:10]
    ui.send(action='back'); assert 'مدیریت سلف' in ui.text()
    ui.send(action='home'); assert 'خوش آمدید' in ui.text()
    with env.db.transaction() as s:
        for model in (Reservation, Payment, Receipt, ReservationArchive, MealMenu):
            assert s.execute(select(model.__table__).order_by(list(model.__table__.primary_key)[0])).all() == before[model.__tablename__]
        check_integrity(s)


@pytest.mark.parametrize('sender', [101, 104, 106])
def test_v152_delivery_revisit_refreshes_and_empty_page_keeps_navigation(env, sender):
    grant_manager(env)
    with env.db.transaction() as s:
        review, payment = submitted(s, env); rid, pid = review.id, payment.id
    ui = start_admin(env, sender); ui.send(action='reservations:0'); ui.send(action=f'ar:{rid}')
    with env.db.transaction() as s:
        s.get(Reservation, rid).hold_expires_at = utcnow() - timedelta(seconds=1)
        reservations.expire_holds(s)  # Existing expiration rule, unchanged by this fix.
    ui.send(action='back')
    assert ui.text() == 'رزروی برای نمایش وجود ندارد.'
    assert not any(v.startswith('ar:') for v in ui.view().view['actions'].values())
    assert {'back', 'home'} <= set(ui.view().view['actions'].values())
    ui.send(action='back'); ui.send(action='reservations:0')
    assert ui.text() == 'رزروی برای نمایش وجود ندارد.'
    with env.db.transaction() as s:
        assert s.get(Reservation, rid).status == RS.EXPIRED
        assert s.get(Payment, pid).status == 'SUBMITTED'
        check_integrity(s)


@pytest.mark.parametrize('sender', [101, 104, 106])
@pytest.mark.parametrize('stage', ['list', 'cancel', 'collect', 'confirm_cancel', 'confirm_collect'])
def test_v152_expired_reservation_rejects_previously_issued_buttons(env, sender, stage):
    from models import Conversation
    grant_manager(env)
    with env.db.transaction() as s:
        row, payment = submitted(s, env); rid = row.id
    ui = start_admin(env, sender); ui.send(action='reservations:0')
    if stage != 'list':
        ui.send(action=f'ar:{rid}')
    if stage.startswith('confirm_'):
        ui.send(action=f'{"ac" if stage == "confirm_cancel" else "av"}:{rid}')
    with env.db.transaction() as s:
        s.get(Reservation, rid).hold_expires_at = utcnow() - timedelta(seconds=1)
        reservations.expire_holds(s)
        before = s.execute(select(Payment.__table__)).all()
    with pytest.raises(DomainError):
        if stage.startswith('confirm_'):
            ui.confirm()
        else:
            prefix = {'list':'ar', 'cancel':'ac', 'collect':'av'}[stage]
            ui.send(action=f'{prefix}:{rid}')
    with env.db.transaction() as s:
        assert s.get(Reservation, rid).status == RS.EXPIRED
        assert s.execute(select(Payment.__table__)).all() == before
        if not stage.startswith('confirm_'):
            assert not s.get(Conversation, s.scalar(select(User.id).where(User.bale_id == sender)))
        check_integrity(s)


def test_v152_delivery_permissions_unchanged(env):
    with env.db.transaction() as s:
        for name in ('student', 'finance', 'chef'):
            for action in ('reservations:0', 'ar:999', 'ac:999', 'av:999'):
                with pytest.raises(DomainError, match='اجازه دسترسی'):
                    dispatch(Context(s, env.cfg, actor(s, env, name)), action=action)
