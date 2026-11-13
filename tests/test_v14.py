"""Synchronous handler/service checks on isolated SQLite; no API delivery here."""
import sys

import pytest
from sqlalchemy import func, select, text

import main
import navigation
from conftest import actor
from handlers import dispatch, Context
from models import (AuditLog, Food, FoodPrice, MealMenu, Payment, Receipt, Reservation, ReservationGroup,
                    Role, RoleName, Ticket, TicketMessage, TicketStatus, User, UserRole)
from permissions import (DomainError, Permission, allowed, assign_role, remove_role,
                         role_removal_plan, save_role)
from services import reservation_service as food, ticket_service as tickets
from services.user_service import (edit_profile, identify, manage_user,
                                   remove_user, user_removal_plan)
from test_handlers import callback
from test_payments import submitted
from test_v10 import old_receipts, age_menu, free_reservation
from test_v13 import grant_manager


class HandlerUI:
    """Exercise real dispatch, signed navigation and forms without an event loop."""
    def __init__(self, env, sender):
        self.env, self.sender, self.seq = env, sender, 0

    def view(self):
        from models import Navigation
        with self.env.db.transaction() as s:
            uid = s.scalar(select(User.id).where(User.bale_id == self.sender))
            return s.get(Navigation, uid)

    def text(self):
        return self.view().view['text']

    def send(self, text=None, action=None):
        self.seq += 1
        with self.env.db.transaction() as s:
            user = s.scalar(select(User).where(User.bale_id == self.sender))
            ctx = Context(s, self.env.cfg, user, message_id=500, can_edit=bool(action))
            if action:
                nav = navigation.get(ctx)
                code = next(k for k,v in nav.view['actions'].items() if v == action)
                action = navigation.resolve(ctx, code)
            dispatch(ctx, text=text, action=action)
            # The handler contract ends at queued output. Delivery was tested in V13.
            navigation.get(ctx).message_id = 500

    def confirm(self):
        self.send(action=next(v for v in self.view().view['actions'].values() if v.startswith('fo:')))

    def process(self, update):
        with self.env.db.transaction() as s:
            user = s.scalar(select(User).where(User.bale_id == self.sender))
            event = update['callback_query']
            ctx = Context(s, self.env.cfg, user, message_id=event['message']['message_id'], can_edit=True)
            with pytest.raises(DomainError, match='منو دیگر فعال نیست'):
                navigation.resolve(ctx, event['data'])


def choice(ui, value):
    ui.send(action=next(v for v in ui.view().view['actions'].values() if v.startswith('fv:') and v.endswith(':'+value)))


def start_admin(env, sender):
    ui = HandlerUI(env, sender); ui.send('/start'); ui.send(action='admin')
    return ui


def check_integrity(session):
    assert session.scalar(text('PRAGMA integrity_check')) == 'ok'
    assert session.execute(text('PRAGMA foreign_key_check')).all() == []


def test_general_manager_assignment_ui_restart_and_revocation(env):
    ui = start_admin(env, 101); ui.send(action='users:0'); ui.send(action=f'user:{env.ids["other"]}')
    ui.send(action=f'role:{env.ids["other"]}'); choice(ui, 'GENERAL_MANAGER'); choice(ui, 'true'); ui.confirm()
    assert 'مدیر کل' in ui.text()
    env.db.initialize()
    ui = HandlerUI(env, 104); ui.send('/start'); ui.send(action='admin')
    assert {'roles:0','filemanager','database','users:0','foods:0','settings','broadcast'} <= set(ui.view().view['actions'].values())
    ui.sender = 101; ui.send('/start'); ui.send(action='admin'); ui.send(action='users:0'); ui.send(action=f'user:{env.ids["other"]}')
    ui.send(action=f'role:{env.ids["other"]}'); choice(ui, 'GENERAL_MANAGER'); choice(ui, 'false'); ui.confirm()
    with env.db.transaction() as s:
        assert not s.get(UserRole, (env.ids['other'], RoleName.GENERAL_MANAGER))
        assert not allowed(s, env.cfg, actor(s, env, 'other'), Permission.ADMIN)
        assert s.get(Role, RoleName.GENERAL_MANAGER)
        check_integrity(s)


def test_system_roles_visible_on_every_page_and_owner_members_use_environment(env):
    with env.db.transaction() as s:
        root = actor(s, env, 'super')
        for i in range(12): save_role(s, env.cfg, root, f'نقش سفارشی {i}')
        # A forged database assignment must never appear as an actual owner.
        s.add(UserRole(user_id=env.ids['student'], role=RoleName.SUPER_ADMIN))
    ui = start_admin(env, 101); ui.send(action='roles:0')
    assert {'roleview:SUPER_ADMIN','roleview:GENERAL_MANAGER'} <= set(ui.view().view['actions'].values())
    labels = [b['text'] for row in ui.view().view['markup']['inline_keyboard'] for b in row]
    assert any('سفارشی' in value for value in labels) and any('سیستمی' in value for value in labels)
    ui.send(action='roles:10')
    assert {'roleview:SUPER_ADMIN','roleview:GENERAL_MANAGER'} <= set(ui.view().view['actions'].values())
    ui.send(action='roleview:SUPER_ADMIN')
    assert 'SUPER_ADMIN_IDS' in ui.text()
    ui.send(action='roleusers:SUPER_ADMIN:0')
    assert f'user:{env.ids["super"]}' in ui.view().view['actions'].values()
    assert f'user:{env.ids["student"]}' not in ui.view().view['actions'].values()
    with env.db.transaction() as s:
        assert not allowed(s, env.cfg, actor(s, env), Permission.ROLES)


def test_manager_shortcut_confirmation_immediate_permissions_and_restart(env):
    with env.db.transaction() as s:
        identify(s, 9999, 9999)
        actor(s, env, 'student').blocked = True
    ui = start_admin(env, 101); ui.send(action='roles:0'); ui.send(action='roleview:GENERAL_MANAGER')
    ui.send(action='managerusers:0')
    assert f'managergrant:{env.ids["student"]}' not in ui.view().view['actions'].values()
    with env.db.transaction() as s:
        new_id = s.scalar(select(User.id).where(User.bale_id == 9999))
    assert f'managergrant:{new_id}' not in ui.view().view['actions'].values()
    ui.send(action=f'managergrant:{env.ids["other"]}'); ui.send(action='cancel')
    with env.db.transaction() as s: assert not allowed(s, env.cfg, actor(s, env, 'other'), Permission.ROLES)
    ui.send(action=f'managergrant:{env.ids["other"]}'); ui.confirm()
    with env.db.transaction() as s:
        assert s.get(UserRole, (env.ids['other'], RoleName.GENERAL_MANAGER))
        assert all(allowed(s, env.cfg, actor(s, env, 'other'), permission) for permission in Permission)
    env.db.initialize()
    manager = start_admin(env, 104)
    assert 'roles:0' in manager.view().view['actions'].values()
    manager.send(action='roles:0')
    assert {'roleview:SUPER_ADMIN','roleview:GENERAL_MANAGER'} <= set(manager.view().view['actions'].values())


@pytest.mark.parametrize('actor_name', ['student', 'finance'])
def test_manager_shortcut_denies_unauthorized_actors(env, actor_name):
    with env.db.transaction() as s:
        ctx = Context(s, env.cfg, actor(s, env, actor_name))
        for action in ('roles:0', 'roleview:SUPER_ADMIN', 'managerusers:0', f'managergrant:{env.ids["other"]}'):
            with pytest.raises(DomainError): dispatch(ctx, action=action)
        assert not s.get(UserRole, (env.ids['other'], RoleName.GENERAL_MANAGER))


@pytest.mark.parametrize('name', ['super','other'])
def test_both_principal_admins_edit_profile_and_category(env, name):
    grant_manager(env)
    ui = start_admin(env, 101 if name == 'super' else 104)
    uid = env.ids['student']
    ui.send(action='users:0'); ui.send(action=f'user:{uid}'); ui.send(action=f'edituser:{uid}'); ui.send(action=f'uf:{uid}:first_name')
    ui.send('نام اصلاح‌شده'); ui.confirm()
    assert 'نام اصلاح‌شده' in ui.text()
    with env.db.transaction() as s:
        target = actor(s, env)
        edit_profile(s, env.cfg, actor(s, env, name), target, 'category', 'STAFF')
        assert target.category == RoleName.STAFF
        with pytest.raises(DomainError): edit_profile(s, env.cfg, target, target, 'first_name', 'خودویرایش')
        check_integrity(s)


@pytest.mark.parametrize('sender', [101, 104])
@pytest.mark.parametrize('history', [False, True])
def test_safe_user_removal_confirmation_preserves_identity_and_history(env, sender, history):
    grant_manager(env)
    with env.db.transaction() as s:
        uid = env.ids['student']; target = actor(s, env)
        assign_role(s, env.cfg, actor(s, env, 'super'), target, RoleName.CHEF)
        if history:
            _, payment = submitted(s, env); pid = payment.id
            ticket = tickets.create_ticket(s, env.cfg, target, RoleName.FINANCIAL_MANAGER, 'رسید پرداخت', 'لطفاً بررسی کنید')
            tid = ticket.id
    ui = start_admin(env, sender); ui.send(action='users:0'); ui.send(action=f'user:{uid}'); ui.send(action=f'userdelete:{uid}')
    assert 'شناسه بله: 103' in ui.text() and 'آشپز' in ui.text()
    ui.send(action=f'registrationdelete:{uid}')
    ui.send(action='cancel')
    with env.db.transaction() as s: assert not s.get(User, uid).blocked
    ui.send(action='back'); ui.send(action=f'userdelete:{uid}')
    assert 'حذف واقعی به دلیل سوابق' in ui.text()  # Role audit itself requires retention.
    ui.send(action=f'registrationdelete:{uid}'); ui.confirm()
    assert 'ثبت‌نام و دسترسی پاک شد' in ui.text() and 'کاربران' in ui.text()
    env.db.initialize()
    with env.db.transaction() as s:
        target = s.get(User, uid)
        assert not target.blocked and not target.registered
        assert not s.scalar(select(UserRole).where(UserRole.user_id == uid))
        assert not allowed(s, env.cfg, target, Permission.KITCHEN)
        if history:
            assert s.get(Payment, pid).status == 'SUBMITTED' and s.get(Receipt, pid)
            assert s.get(Ticket, tid).status != TicketStatus.CLOSED
            assert s.scalar(select(TicketMessage).where(TicketMessage.ticket_id == tid))
        check_integrity(s)


def test_owner_and_self_lockout_guards_and_user_snapshot(env):
    grant_manager(env)
    with env.db.transaction() as s:
        root, manager, student = actor(s, env, 'super'), actor(s, env, 'other'), actor(s, env)
        for who in (root, manager):
            for target in (who, root):
                with pytest.raises(DomainError): user_removal_plan(s, env.cfg, who, target.id)
                with pytest.raises(DomainError): manage_user(s, env.cfg, who, target, 'block')
            with pytest.raises(DomainError): assign_role(s, env.cfg, who, root, RoleName.SUPER_ADMIN, False)
            for system_role in (RoleName.SUPER_ADMIN, RoleName.GENERAL_MANAGER):
                with pytest.raises(DomainError): role_removal_plan(s, env.cfg, who, system_role)
        with pytest.raises(DomainError): assign_role(s, env.cfg, manager, manager, RoleName.GENERAL_MANAGER, False)
        _, _, _, stamp = user_removal_plan(s, env.cfg, root, student.id)
        assign_role(s, env.cfg, root, student, RoleName.CHEF)
        with pytest.raises(DomainError): remove_user(s, env.cfg, root, student.id, stamp)
        unregistered = identify(s, 9999, 9999)
        with pytest.raises(DomainError): assign_role(s, env.cfg, root, unregistered, RoleName.GENERAL_MANAGER)
        assert allowed(s, env.cfg, root, Permission.ROLES)


@pytest.mark.parametrize('sender', [101, 104])
def test_custom_role_delete_ui_revokes_immediately_and_rejects_replay(env, sender):
    grant_manager(env)
    with env.db.transaction() as s:
        admin = actor(s, env, 'super' if sender == 101 else 'other')
        role = save_role(s, env.cfg, admin, 'گزارشگر', permissions=[Permission.AUDIT]); s.flush(); rid = role.name
        assign_role(s, env.cfg, admin, actor(s, env), rid)
    ui = start_admin(env, sender); ui.send(action='roles:0'); ui.send(action=f'roleview:{rid}'); ui.send(action=f'roledelete:{rid}')
    ui.send(action='cancel')
    with env.db.transaction() as s: assert s.get(Role, rid)
    ui.send(action=f'roledelete:{rid}')
    view = ui.view(); code = next(k for k,v in view.view['actions'].items() if v.startswith('fo:'))
    ui.confirm(); assert 'نقش حذف شد' in ui.text()
    ui.seq += 1; stale = callback(ui.seq, sender, code); stale['callback_query']['message']['message_id'] = view.message_id
    ui.process(stale)
    with env.db.transaction() as s:
        assert not s.get(Role, rid) and not allowed(s, env.cfg, actor(s, env), Permission.AUDIT)
        assert s.scalar(select(func.count()).select_from(AuditLog).where(AuditLog.action == 'role_deleted')) == 1
        check_integrity(s)


def test_role_with_ticket_history_archived_open_ticket_protected(env):
    grant_manager(env)
    with env.db.transaction() as s:
        admin, user = actor(s, env, 'other'), actor(s, env)
        role = save_role(s, env.cfg, admin, 'پشتیبانی آزمایشی', permissions=[Permission.TICKETS]); s.flush()
        assign_role(s, env.cfg, admin, actor(s, env, 'cafe'), role.name)
        ticket = tickets.create_ticket(s, env.cfg, user, role.name, 'درخواست', 'نیاز به بررسی')
        with pytest.raises(DomainError): role_removal_plan(s, env.cfg, admin, role.name)
        ticket.status = TicketStatus.CLOSED
        _, _, _, stamp = role_removal_plan(s, env.cfg, admin, role.name)
        assert remove_role(s, env.cfg, admin, role.name, stamp)[0] == 'archive'
        assert not role.active and tickets.accessible(s, env.cfg, admin, ticket.id) == ticket
        assert tickets.accessible(s, env.cfg, user, ticket.id) == ticket
        check_integrity(s)


@pytest.mark.parametrize('sender', [101, 104])
@pytest.mark.parametrize('history', [False, True])
def test_food_delete_or_archive_ui_and_history_preservation(env, sender, history):
    grant_manager(env)
    if history:
        ids = old_receipts(env, 1); fid = env.food_id
    else:
        with env.db.transaction() as s:
            row = food.save_food(s, env.cfg, actor(s, env, 'super'), 'غذای آزمایشی', 10000); fid = row.id
    ui = start_admin(env, sender); ui.send(action='foods:0'); ui.send(action=f'fooddelete:{fid}')
    assert 'منوها:' in ui.text() and 'پرداخت‌ها:' in ui.text()
    ui.send(action='cancel')
    with env.db.transaction() as s: assert s.get(Food, fid)
    ui.send(action=f'fooddelete:{fid}'); ui.confirm()
    assert 'غذاها و تعرفه‌ها' in ui.text()
    with env.db.transaction() as s:
        if history:
            assert not s.get(Food, fid).active and not s.get(MealMenu, env.menu_id).active
            assert s.get(Payment, ids[0]).status == 'APPROVED'
            assert s.get(Reservation, s.get(Payment, ids[0]).reservation_id)
        else:
            assert not s.get(Food, fid) and not s.scalar(select(FoodPrice).where(FoodPrice.food_id == fid))
        check_integrity(s)


def test_food_with_future_confirmed_or_pending_reservation_cannot_be_removed(env):
    with env.db.transaction() as s:
        reservation, payment = submitted(s, env)
        admin = actor(s, env, 'super')
        for status in ('PAYMENT_REVIEW', 'CONFIRMED'):
            reservation.status = status
            with pytest.raises(DomainError): food.food_removal_plan(s, env.cfg, admin, env.food_id)
            with pytest.raises(DomainError): food.save_food(s, env.cfg, admin, 'غذای غیرفعال', food_id=env.food_id, active=False)
        assert s.get(Food, env.food_id).active and payment.status == 'SUBMITTED'


@pytest.mark.parametrize('sender', [101,104])
def test_food_edit_refreshes_list_and_preserves_payment_snapshot(env, sender):
    grant_manager(env)
    ids = old_receipts(env, 1)
    ui = start_admin(env, sender); ui.send(action='foods:0'); ui.send(action=f'foodedit:{env.food_id}')
    ui.send('نام جدید غذا')
    with env.db.transaction() as s:
        count = s.scalar(select(func.count()).select_from(ReservationGroup).where(ReservationGroup.active))
    for _ in range(count): ui.send('120000')
    choice(ui, 'true'); ui.confirm()
    assert 'غذاها و تعرفه‌ها' in ui.text()
    with env.db.transaction() as s:
        assert s.get(Food, env.food_id).name == 'نام جدید غذا'
        assert all(v == 120000 for v in s.scalars(select(FoodPrice.amount).where(FoodPrice.food_id == env.food_id)))
        assert s.get(Payment, ids[0]).expected_amount == 100000
        check_integrity(s)


@pytest.mark.parametrize('unit', ['day','week','month'])
def test_cleanup_and_receipt_deletion_refresh_lists(env, unit):
    ids = old_receipts(env, 1)
    with env.db.transaction() as s:
        age_menu(s, env); free_reservation(s, env, 1000)
    ui = start_admin(env, 101); ui.send(action='filemanager'); ui.send(action='files')
    ui.send(action=f'filetoggle:{ids[0]}:0'); ui.send(action='filedelete'); ui.confirm()
    assert 'رسید/مرجع حذف شد' in ui.text() and 'انتخاب‌شده: 0' in ui.text()
    ui.send(action='home'); ui.send(action='admin'); ui.send(action='database'); ui.send(action=f'cleanperiods:{unit}:0')
    ui.send(action=next(v for v in ui.view().view['actions'].values() if v.startswith('cleantoggle:')))
    ui.send(action='cleanpreview'); ui.confirm()
    assert 'پاک‌سازی انجام شد' in ui.text() and 'مدیریت پایگاه داده' in ui.text()
    assert f'cleanperiods:{unit}:0' in ui.view().view['actions'].values()
    with env.db.transaction() as s:
        assert not s.get(Reservation, 1000)
        assert s.get(Payment, ids[0]).status == 'APPROVED'
        check_integrity(s)


def test_inactive_assignment_can_be_revoked_without_reactivation(env):
    with env.db.transaction() as s:
        root, target = actor(s, env, 'super'), actor(s, env)
        role = save_role(s, env.cfg, root, 'نقش قدیمی', permissions=[Permission.AUDIT]); s.flush()
        assign_role(s, env.cfg, root, target, role.name)
        role.active = False; rid = role.name
    ui = start_admin(env, 101); ui.send(action='users:0'); ui.send(action=f'user:{env.ids["student"]}')
    ui.send(action=f'role:{env.ids["student"]}'); choice(ui, rid); choice(ui, 'false'); ui.confirm()
    with env.db.transaction() as s:
        assert not s.get(UserRole, (env.ids['student'], rid)) and not s.get(Role, rid).active


def test_unauthorized_destructive_routes_and_services(env):
    with env.db.transaction() as s:
        user = actor(s, env)
        for action in (f'userdelete:{env.ids["other"]}', f'fooddelete:{env.food_id}', 'roledelete:Rfake', 'database'):
            with pytest.raises(DomainError): dispatch(Context(s, env.cfg, user), action=action)
        with pytest.raises(DomainError): remove_user(s, env.cfg, user, env.ids['other'], 'fake')
        with pytest.raises(DomainError): remove_role(s, env.cfg, user, 'Rfake', 'fake')
        with pytest.raises(DomainError): food.remove_food(s, env.cfg, user, env.food_id, 'fake')
        check_integrity(s)


def test_offline_application_startup_and_schema_integrity(env, monkeypatch, capsys):
    monkeypatch.setattr(main.Config, 'load', lambda:env.cfg)
    monkeypatch.setattr(sys, 'argv', ['main.py', '--init-db'])
    assert main.main() == 0
    assert 'پایگاه داده آماده شد' in capsys.readouterr().out
    with env.db.transaction() as s:
        assert s.get(Role, RoleName.GENERAL_MANAGER).active
        check_integrity(s)
