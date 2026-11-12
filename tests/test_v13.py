"""Focused offline checks; every write uses the temporary fixture database."""
import asyncio
from datetime import date, timedelta
from types import SimpleNamespace

import jdatetime
import pytest
from sqlalchemy import select, func

from bale_api import BaleError
from conftest import actor
from database import put_setting
from main import Application
from models import (AuditLog, MealMenu, Outbox, Payment, Receipt,
                    Reservation, ReservationArchive, Role, RoleName, Setting, utcnow)
from models import PaymentStatus as PS, ReservationStatus as RS
from permissions import DomainError, Permission, allowed, assign_role, save_role
from services import storage_service as storage, ticket_service
from services.common import today
from services.user_service import manage_user
from test_handlers import callback
from test_navigation import UI, TimelineAPI
from test_payments import submitted
from test_v10 import age_menu, free_reservation, old_receipts


def grant_manager(env):
    with env.db.transaction() as s:
        assign_role(s, env.cfg, actor(s, env, 'super'), actor(s, env, 'other'), RoleName.GENERAL_MANAGER)


def test_manager_operational_parity_and_protected_owner(env):
    grant_manager(env)
    with env.db.transaction() as s:
        manager, owner = actor(s, env, 'other'), actor(s, env, 'super')
        assert all(allowed(s, env.cfg, manager, p) == allowed(s, env.cfg, owner, p) for p in Permission)
        assert ticket_service.departments(s, env.cfg, manager) == ticket_service.departments(s, env.cfg, owner)
        role = save_role(s, env.cfg, manager, 'نقش آزمایشی', permissions=[Permission.KITCHEN])
        s.flush()
        assign_role(s, env.cfg, manager, actor(s, env), role.name)
        assert storage.storage_info(s, env.cfg, manager)['disk']['total'] > 0
        assert storage.cleanup_plan(s, env.cfg, manager, today().isoformat())[0] == []
        for operation in (lambda:assign_role(s, env.cfg, manager, manager, RoleName.SUPER_ADMIN),
                          lambda:manage_user(s, env.cfg, manager, owner, 'block'),
                          lambda:save_role(s, env.cfg, manager, 'تغییر مالک', RoleName.SUPER_ADMIN),
                          lambda:save_role(s, env.cfg, manager, 'تغییر مدیر کل', RoleName.GENERAL_MANAGER)):
            with pytest.raises(DomainError): operation()
        assert not owner.blocked
    ui = UI(env, 104); ui.send('/start'); ui.send(action='admin')
    assert {'roles:0','users:0','filemanager','database','storage','settings','broadcast','financial'} <= set(ui.view().view['actions'].values())
    ui.send(action='roles:0'); ui.send(action='roleview:GENERAL_MANAGER')
    assert 'همهٔ امکانات اجرایی' in ui.text()
    assert not any(v.startswith('rperm:') for v in ui.view().view['actions'].values())


@pytest.mark.parametrize('condition', ['blocked', 'inactive', 'revoked'])
def test_manager_access_revocation(env, condition):
    grant_manager(env)
    with env.db.transaction() as s:
        manager = actor(s, env, 'other')
        if condition == 'blocked': manager.blocked = True
        elif condition == 'inactive': s.get(Role, RoleName.GENERAL_MANAGER).active = False
        else: assign_role(s, env.cfg, actor(s, env, 'super'), manager, RoleName.GENERAL_MANAGER, False)
        s.flush()
        assert not allowed(s, env.cfg, manager, Permission.SETTINGS)
        with pytest.raises(DomainError): storage.storage_info(s, env.cfg, manager)


@pytest.mark.parametrize('unit', ['day','week','month'])
def test_date_selected_files_preview_cancel_and_bulk_delete(env, unit):
    ids = old_receipts(env)
    ui = UI(env, 102); ui.send('/start'); ui.send(action='admin'); ui.send(action='filemanager')
    ui.send(action='filedates:day:0')
    if unit != 'day': ui.send(action=f'filedates:{unit}:0')
    ui.send(action=next(v for v in ui.view().view['actions'].values() if v.startswith('fileperiod:')))
    assert 'انتخاب‌شده: 2' in ui.text()
    ui.send(action='filedelete'); ui.send(action='cancel')
    with env.db.transaction() as s: assert all(s.get(Payment, pid).receipt_file_id for pid in ids)
    ui.send(action=next(v for v in ui.view().view['actions'].values() if v.startswith('filedateview:')))
    ui.send(action=f'review:{ids[0]}'); ui.send(action='back')
    assert 'انتخاب‌شده: 2' in ui.text()
    ui.send(action='filedelete'); ui.confirm()
    with env.db.transaction() as s:
        assert all(s.get(Receipt, pid).deleted_at for pid in ids)
        assert all(s.get(Payment, pid).status == PS.APPROVED for pid in ids)


def test_receipt_upload_date_uses_tehran_and_live_reservations_protected(env):
    ids = old_receipts(env, 1)
    with env.db.transaction() as s:
        payment = s.get(Payment, ids[0])
        payment.submitted_at = utcnow().replace(hour=21, minute=0)
        rows = storage.periods(s, env.cfg, actor(s, env, 'finance'), 'day', {})
        assert rows[0]['since'] == (today()+timedelta(days=1)).isoformat()
        reservation = s.get(Reservation, payment.reservation_id)
        reservation.status = RS.CONFIRMED
        with pytest.raises(DomainError): storage.receipt_plan(s, env.cfg, actor(s, env, 'finance'), ids)


@pytest.mark.parametrize('unit', ['day','week','month'])
def test_cleanup_only_eligible_periods_confirmation_cancel_and_replay(env, unit):
    grant_manager(env)
    ids = old_receipts(env, 1)
    with env.db.transaction() as s:
        old = age_menu(s, env)
        free_reservation(s, env, 1000)
        free_reservation(s, env, 1001, RS.CONFIRMED, legacy=True)
        free_reservation(s, env, 1002)
        s.add(Payment(reservation_id=1002, user_id=env.ids['student'], card_id=s.get(Payment, ids[0]).card_id,
                      expected_amount=1000, status=PS.PENDING))
        s.flush()
        options = storage.periods(s, env.cfg, actor(s, env, 'other'), unit)
        assert len(options) == 1 and options[0]['count'] == 2
        assert parse_bounds(options[0])[0] <= old.meal_date < parse_bounds(options[0])[1]
    ui = UI(env, 104); ui.send('/start'); ui.send(action='admin'); ui.send(action='database'); ui.send(action=f'cleanperiods:{unit}:0')
    ui.send(action=next(v for v in ui.view().view['actions'].values() if v.startswith('cleantoggle:')))
    ui.send(action='cleanpreview'); ui.send(action='cancel')
    with env.db.transaction() as s: assert s.get(Reservation, 1000)
    ui.send(action='cleanpreview')
    view = ui.view(); code = next(k for k, v in view.view['actions'].items() if v.startswith('fo:'))
    ui.confirm()
    with env.db.transaction() as s:
        assert s.get(Reservation, 1000) is None and s.get(Reservation, 1001) and s.get(Reservation, 1002)
        assert s.get(ReservationArchive, s.get(Payment, ids[0]).reservation_id)
        assert s.get(Payment, ids[0]).status == PS.APPROVED
    ui.seq += 1; stale = callback(ui.seq, 104, code); stale['callback_query']['message']['message_id'] = view.message_id
    ui.process(stale)
    with env.db.transaction() as s:
        assert s.scalar(select(func.count()).select_from(AuditLog).where(AuditLog.action == 'reservations_cleaned')) == 1


def parse_bounds(period):
    return date.fromisoformat(period['since']), date.fromisoformat(period['before'])


def test_jalali_month_leap_year_and_saturday_week():
    day = jdatetime.date(1403, 12, 30).togregorian()
    first, before = storage.period_bounds(day, 'month')
    assert first == jdatetime.date(1403, 12, 1).togregorian()
    assert before == jdatetime.date(1404, 1, 1).togregorian()
    assert (before-first).days == 30
    first, before = storage.period_bounds(day, 'week')
    assert first.weekday() == 5 and (before-first).days == 7 and first <= day < before


def test_non_contiguous_cleanup_excludes_gap_and_rechecks(env):
    with env.db.transaction() as s:
        original = age_menu(s, env, 6)
        menus = [original]
        for delta in (2, 4):
            menu = MealMenu(food_id=env.food_id, meal_date=original.meal_date+timedelta(days=delta), meal='LUNCH', price=0, capacity=3,
                            reserve_until=original.reserve_until, cancel_until=original.cancel_until,
                            collection_start=original.collection_start, collection_end=original.collection_end)
            s.add(menu); s.flush(); menus.append(menu)
        for i, menu in enumerate(menus): free_reservation(s, env, 1000+i, menu_id=menu.id)
        manager = actor(s, env, 'super')
        periods = storage.periods(s, env.cfg, manager, 'day')
        selected = [periods[0], periods[2]]
        plan, stamp = storage.selected_cleanup_plan(s, env.cfg, manager, selected)
        assert {rid for rid, _ in plan} == {1000, 1002}
        s.get(Reservation, 1002).status = RS.CONFIRMED
        with pytest.raises(DomainError): storage.cleanup_periods(s, env.cfg, manager, selected, stamp)
        s.get(Reservation, 1002).status = RS.CANCELLED
        assert storage.cleanup_periods(s, env.cfg, manager, selected, stamp) == (2, 0)
        assert s.get(Reservation, 1001)


def test_storage_measurement_and_unavailable_fallback(env, monkeypatch):
    monkeypatch.setattr(storage.shutil, 'disk_usage', lambda path:SimpleNamespace(total=2000, used=1400, free=600))
    with env.db.transaction() as s:
        info = storage.storage_info(s, env.cfg, actor(s, env, 'super'))
        assert info['disk'] == {'total':2000, 'used':1400, 'free':600, 'percent':70}
        assert info['bytes'] > 0 and info['user_bytes'] == info['receipt_bytes'] == 0
    def fail(path): raise OSError()
    monkeypatch.setattr(storage.shutil, 'disk_usage', fail)
    ui = UI(env, 101); ui.send('/start'); ui.send(action='admin'); ui.send(action='storage')
    assert 'اطلاعات حافظه فعلاً در دسترس نیست' in ui.text()
    assert {'home','back','storage','database','filemanager'} <= set(ui.view().view['actions'].values())


@pytest.mark.parametrize('usage,level', [(0,0),(79.99,0),(80,1),(89.99,1),(90,2),(94.99,2),(95,3),(100,3)])
def test_storage_thresholds(usage, level):
    assert storage.storage_level(usage) == level


def test_alert_recipients_escalation_recovery_and_restart_dedup(env, monkeypatch):
    grant_manager(env)
    current = {'percent':80}
    monkeypatch.setattr(storage, 'disk_info', lambda s:{**current, 'total':100, 'used':current['percent'], 'free':100-current['percent']})
    def check(percent):
        current['percent'] = percent
        with env.db.transaction() as s:
            state = s.get(Setting, 'storage_monitor')
            if state: state.value = {**state.value, 'checked':0}
            storage.monitor_storage(s, env.cfg)
            return s.scalars(select(Outbox).where(Outbox.payload['_open'].as_string() == 'storage')).all()
    rows = check(80)
    assert {r.actor_id for r in rows} == {env.ids['super'], env.ids['other']}
    assert len(check(85)) == 2 and len(check(90)) == 4 and len(check(95)) == 6
    assert len(check(90)) == len(check(95)) == 6
    assert len(check(70)) == 6 and len(check(80)) == 8
    with env.db.transaction() as s:
        assign_role(s, env.cfg, actor(s, env, 'super'), actor(s, env, 'other'), RoleName.GENERAL_MANAGER, False)
    ui = UI(env, 101); asyncio.run(ui.app.deliver(100))
    assert not any(p.get('chat_id') == 104 for m, p in ui.api.calls if m == 'sendMessage')
    with env.db.transaction() as s:
        job = s.scalar(select(Outbox).where(Outbox.actor_id == env.ids['super'], Outbox.method == 'sendMessage', Outbox.sent_at.is_not(None)))
        update = callback(1, 101, f'notice:{job.id}')
        update['callback_query']['message']['message_id'] = job.payload['_delivered_message_id']
    ui.process(update)
    assert 'وضعیت حافظه سرور' in ui.text()


class ReceiptAPI(TimelineAPI):
    def __init__(self, media_error=None, delete_error=None, markup_error=None):
        super().__init__(delete_error=delete_error)
        self.media_error, self.markup_error = media_error, markup_error

    async def call(self, method, **payload):
        if method in {'sendPhoto', 'sendDocument'}:
            self.calls.append((method, payload))
            assert not any(k.startswith('_') for k in payload)
            if self.media_error: raise self.media_error
            self.next_id += 1; self.messages[self.next_id] = dict(payload)
            return {'message_id':self.next_id}
        if method == 'editMessageReplyMarkup' and self.markup_error:
            self.calls.append((method, payload)); raise self.markup_error
        return await super().call(method, **payload)


def reviewer(env, api=None, kind='photo'):
    with env.db.transaction() as s:
        _, payment = submitted(s, env)
        pid = payment.id; s.get(Receipt, pid).kind = kind
    ui = UI(env, 102, api or ReceiptAPI())
    ui.send('/start'); ui.send(action='admin'); ui.send(action='financial'); ui.send(action='queue:0')
    ui.api.calls.clear()
    return ui, pid


@pytest.mark.parametrize('kind', ['photo', 'document'])
@pytest.mark.parametrize('delete_error', [None, BaleError(405)])
def test_receipt_before_new_menu_back_home_and_approval(env, kind, delete_error):
    ui, pid = reviewer(env, ReceiptAPI(delete_error=delete_error), kind)
    old = ui.view().message_id
    ui.send(action=f'review:{pid}')
    methods = [m for m, _ in ui.api.calls]
    media_method = 'sendPhoto' if kind == 'photo' else 'sendDocument'
    assert methods.index(media_method) < methods.index('sendMessage')
    new = ui.view().message_id
    assert new > old and new == max(ui.api.messages)
    assert not any(m == 'editMessageText' for m, _ in ui.api.calls)
    assert not ui.api.messages.get(old, {}).get('reply_markup', {}).get('inline_keyboard')
    media_ids = {mid for mid, msg in ui.api.messages.items() if 'photo' in msg or 'document' in msg}
    count = methods.count('sendMessage')
    ui.send(action=f'pa:{pid}'); ui.send(action='cancel')
    ui.send(action='back'); assert 'صف رسیدها' in ui.text()
    ui.send(action=f'review:{pid}'); ui.send(action=f'pa:{pid}'); ui.confirm()
    with env.db.transaction() as s: assert s.get(Payment, pid).status == PS.APPROVED
    ui.send(action='home'); assert 'خوش آمدید' in ui.text()
    assert media_ids <= set(ui.api.messages)
    assert count == 1


@pytest.mark.parametrize('error', [BaleError(400), BaleError(403), BaleError(405), BaleError(0), BaleError(503)])
def test_failed_media_shows_error_and_accessible_menu_without_retry(env, error):
    ui, pid = reviewer(env, ReceiptAPI(media_error=error))
    ui.send(action=f'review:{pid}')
    assert 'نمایش تصویر رسید انجام نشد' in ui.text()
    assert {'back','home', f'pa:{pid}', f'pr:{pid}'} <= set(ui.view().view['actions'].values())
    asyncio.run(ui.app.deliver(100))
    assert sum(m == 'sendPhoto' for m, _ in ui.api.calls) == 1
    assert ui.view().message_id == max(ui.api.messages)
    with env.db.transaction() as s: assert s.get(Payment, pid).receipt_file_id


def test_rate_limit_waits_for_media_then_menu_and_superseded_media_is_dropped(env):
    ui, pid = reviewer(env, ReceiptAPI(media_error=BaleError(429, retry_after=2)))
    old = ui.view().message_id
    ui.send(action=f'review:{pid}')
    assert ui.view().message_id == old and not any(m == 'sendMessage' for m, _ in ui.api.calls)
    ui.api.media_error = None
    with env.db.transaction() as s:
        put_setting(s, 'bale_delivery_after', 0)
        for row in s.scalars(select(Outbox).where(Outbox.sent_at.is_(None))): row.available_at = utcnow()
    asyncio.run(ui.app.deliver(100))
    assert ui.view().message_id > old
    ui.send(action='back'); ui.send(action=f'review:{pid}', deliver=False)
    ui.send(action='home', deliver=False)
    sent = sum(m == 'sendPhoto' for m, _ in ui.api.calls)
    asyncio.run(ui.app.deliver(100))
    assert sum(m == 'sendPhoto' for m, _ in ui.api.calls) == sent
    assert 'خوش آمدید' in ui.text()


def test_missing_receipt_and_unsupported_menu_retirement(env):
    ui, pid = reviewer(env, ReceiptAPI(delete_error=BaleError(405), markup_error=BaleError(405)))
    old = ui.view(); stale_code = next(k for k,v in old.view['actions'].items() if v == f'review:{pid}')
    ui.send(action=f'review:{pid}')
    new_id = ui.view().message_id
    ui.seq += 1; stale = callback(ui.seq, 102, stale_code); stale['callback_query']['message']['message_id'] = old.message_id
    ui.process(stale)
    assert ui.view().message_id == new_id
    with env.db.transaction() as s: s.get(Payment, pid).receipt_file_id = None
    ui.send(action='back'); ui.send(action=f'review:{pid}')
    assert 'تصویر رسید در دسترس نیست' in ui.text()
    assert sum(m == 'sendPhoto' for m, _ in ui.api.calls) == 1


def test_media_unknown_outcome_after_restart_is_not_resent(env):
    ui, pid = reviewer(env)
    ui.send(action=f'review:{pid}', deliver=False)
    with env.db.transaction() as s:
        job = s.scalar(select(Outbox).where(Outbox.method == 'sendPhoto'))
        job.payload = {**job.payload, '_sending_media':True}
    ui.app = Application(env.cfg, env.db, ui.api)
    asyncio.run(ui.app.deliver(100))
    assert not any(m == 'sendPhoto' for m, _ in ui.api.calls)
    assert 'نمایش تصویر رسید انجام نشد' in ui.text()
