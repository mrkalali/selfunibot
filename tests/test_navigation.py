"""End-to-end offline UI tests: only real rendered buttons are clicked."""
import asyncio
from datetime import timedelta

import pytest
from sqlalchemy import select, func

import navigation
from bale_api import BaleError
from conftest import actor
from database import put_setting
from handlers import Context
from main import Application
from models import Conversation, Navigation, Outbox, Payment, Reservation, RoleName, User, utcnow
from permissions import assign_role
from test_handlers import message, callback, FakeAPI


class UI:
    def __init__(self, env, sender=103, api=None):
        self.env, self.sender = env, sender
        self.api = api or FakeAPI()
        self.app = Application(env.cfg, env.db, self.api)
        self.seq = 0

    def send(self, text=None, action=None, deliver=True, **fields):
        self.seq += 1
        if action:
            view = self.view()
            code = next(k for k, v in view.view['actions'].items() if v == action)
            update = callback(self.seq, self.sender, code)
            update['callback_query']['message']['message_id'] = view.message_id
        else:
            update = message(self.seq, self.sender, text, **fields)
        self.process(update, deliver)
        return update

    def process(self, update, deliver=True):
        if hasattr(self.api, 'record_input'):
            self.api.record_input(update)
        asyncio.run(self.app.process_update(update))
        if deliver:
            asyncio.run(self.app.deliver(100))

    def view(self):
        with self.env.db.transaction() as s:
            user = s.scalar(select(User).where(User.bale_id == self.sender))
            return s.get(Navigation, user.id)

    def text(self):
        return self.view().view['text']

    def state(self):
        with self.env.db.transaction() as s:
            return s.get(Conversation, self.view_id(s))

    def view_id(self, s):
        return s.scalar(select(User.id).where(User.bale_id == self.sender))

    def confirm(self):
        self.send(action=next(v for v in self.view().view['actions'].values() if v.startswith('fo:')))

    def day(self):
        return next(v for v in self.view().view['actions'].values() if v.startswith('day:'))


def test_reservation_home_cancel_and_each_back_step(env):
    ui = UI(env)
    ui.send('/start')
    for exit_action in ('home', 'cancel'):
        ui.send(action='menu:dates:0')
        ui.send(action=exit_action)
        assert 'خوش آمدید' in ui.text()
    ui.send(action='menu:dates:0')
    ui.send(action=ui.day())
    ui.send(action='back')
    assert 'تاریخ موردنظر' in ui.text()
    ui.send(action=ui.day())
    ui.send(action=next(v for v in ui.view().view['actions'].values() if v.startswith('meal:')))
    ui.send(action=f'item:{env.menu_id}')
    assert ui.state().flow == 'reserve'
    ui.send(action='back')
    assert 'غذا را انتخاب' in ui.text() and ui.state() is None
    ui.send(action='back')
    assert 'انتخاب وعده' in ui.text()
    assert sum(m == 'sendMessage' for m, _ in ui.api.calls) == 1


@pytest.mark.parametrize('sender,path,exit_action,expected', [
    (103, ['profile'], 'home', 'خوش آمدید'),
    (106, ['admin', 'foods:0', 'foodnew'], 'cancel', 'غذاها و تعرفه'),
    (106, ['admin', 'weekedit:0'], 'back', 'مدیریت سلف'),
    (101, ['admin', 'users:0'], 'home', 'خوش آمدید'),
    (101, ['admin', 'roles:0'], 'back', 'مدیریت سلف'),
    (102, ['admin', 'financial', 'cards:0', 'card'], 'cancel', 'کارت‌های مقصد'),
    (103, ['tickets:own:0', 'ticketnew'], 'cancel', 'تیکت‌های شما'),
    (105, ['admin', 'reports', 'kitchen'], 'home', 'خوش آمدید'),
])
def test_role_navigation(env, sender, path, exit_action, expected):
    ui = UI(env, sender)
    ui.send('/start')
    for route in path:
        ui.send(action=route)
    ui.send(action=exit_action)
    assert expected in ui.text()
    assert ui.state() is None
    assert sum(m == 'sendMessage' for m, _ in ui.api.calls) == 1


def reserve(ui):
    ui.send('/start')
    ui.send(action='menu:dates:0')
    ui.send(action=ui.day())
    ui.send(action=next(v for v in ui.view().view['actions'].values() if v.startswith('meal:')))
    ui.send(action=f'item:{ui.env.menu_id}')
    return ui


def test_payment_receipt_cancel_preserves_business_records(env):
    ui = reserve(UI(env))
    ui.confirm()
    with env.db.transaction() as s:
        payment = s.scalar(select(Payment))
        pid = payment.id
    ui.send(action=f'pay:{pid}')
    ui.send(action=f'upload:{pid}')
    ui.send(action='cancel')
    assert 'کارت مقصد' in ui.text() and ui.state() is None
    with env.db.transaction() as s:
        assert s.get(Payment, pid).status == 'PENDING'
        assert s.scalar(select(func.count()).select_from(Reservation)) == 1


def test_invalid_input_back_and_restart(env):
    ui = UI(env, 106)
    ui.send('/start')
    for action in ('admin', 'foods:0', 'foodnew'):
        ui.send(action=action)
    ui.send('غذای جدید')
    ui.send('قیمت نامعتبر')
    assert ui.state().data['step'] == 1
    assert 'قیمت' in ui.text()
    ui.app = Application(env.cfg, env.db, ui.api)
    ui.send(action='back')
    assert ui.state().data['step'] == 0
    ui.send(action='home')
    assert ui.state() is None
    assert sum(m == 'sendMessage' for m, _ in ui.api.calls) == 1


def test_stale_same_message_wrong_message_and_foreign_user(env):
    ui = UI(env)
    ui.send('/start')
    old = ui.send(action='profile')
    ui.send(action='home')
    token = ui.view().view['token']
    old['update_id'] = 4
    old['callback_query']['id'] = '2-stale'
    ui.process(old)
    assert navigation.STALE in ui.api.calls[-1][1]['text']
    assert ui.view().view['token'] == token
    code = next(iter(ui.view().view['actions']))
    forged = callback(5, 103, code)
    forged['callback_query']['message']['message_id'] = 999
    ui.process(forged)
    assert ui.view().view['token'] == token
    foreign = callback(6, 104, code)
    ui.process(foreign)
    assert ui.view().view['token'] == token


def test_double_confirmation_concurrent_and_replayed_callback(env):
    ui = reserve(UI(env))
    code = next(k for k, v in ui.view().view['actions'].items() if v.startswith('fo:'))
    first = callback(6, 103, code)
    second = callback(7, 103, code)
    async def clicks():
        await asyncio.gather(ui.app.process_update(first), ui.app.process_update(second))
        await ui.app.deliver(100)
    asyncio.run(clicks())
    first['update_id'] = 8  # Same callback ID in a different update.
    ui.process(first)
    with env.db.transaction() as s:
        assert s.scalar(select(func.count()).select_from(Reservation)) == 1
        assert s.scalar(select(func.count()).select_from(Payment)) == 1


@pytest.mark.parametrize('delete_fails,markup_fails', [(False, False), (True, False), (True, True)])
def test_fallback_order(env, delete_fails, markup_fails):
    class API(FakeAPI):
        async def call(self, method, **payload):
            self.calls.append((method, payload))
            if method == 'editMessageText' or method == 'deleteMessage' and delete_fails or method == 'editMessageReplyMarkup' and markup_fails:
                raise BaleError(400)
            return {'message_id': 1000 + len(self.calls)} if method == 'sendMessage' else True
    ui = UI(env, api=API())
    ui.send('/start')
    old_id = ui.view().message_id
    ui.send(action='profile')
    methods = [m for m, _ in ui.api.calls if m != 'answerCallbackQuery']
    assert methods == ['sendMessage', 'deleteMessage', 'editMessageText', 'deleteMessage'] + (['editMessageReplyMarkup'] if delete_fails else []) + ['sendMessage']
    assert ui.view().message_id != old_id
    for method, payload in ui.api.calls:
        if method == 'editMessageReplyMarkup':
            assert payload['reply_markup'] == {'inline_keyboard': []}


@pytest.mark.parametrize('failure', [BaleError(0), BaleError(429, retry_after=2), BaleError(503)])
def test_edit_transient_errors_retry_without_sending(env, failure):
    ui = UI(env)
    ui.send('/start')
    ui.api.fail = failure
    ui.send(action='profile')
    assert sum(m == 'sendMessage' for m, _ in ui.api.calls) == 1
    with env.db.transaction() as s:
        row = s.scalar(select(Outbox).order_by(Outbox.id.desc()))
        assert not row.failed and row.sent_at is None
        row.available_at = utcnow()-timedelta(seconds=1)
    ui.api.fail = None
    asyncio.run(ui.app.deliver())
    assert sum(m == 'sendMessage' for m, _ in ui.api.calls) == 1


def test_unchanged_and_ambiguous_send(env):
    ui = UI(env)
    ui.send('/start')
    ui.api.fail = BaleError(400, unchanged=True)
    ui.send(action='profile')
    with env.db.transaction() as s:
        assert s.scalar(select(Outbox).order_by(Outbox.id.desc())).sent_at
        s.get(Navigation, env.ids['student']).message_id = None
    ui.api.fail = BaleError(0)
    ui.send('/start')
    with env.db.transaction() as s:
        assert s.scalar(select(Outbox).order_by(Outbox.id.desc())).failed
    count = len(ui.api.calls)
    asyncio.run(ui.app.deliver())
    assert len(ui.api.calls) == count


def test_long_text_pagination_and_notification_separation(env):
    ui = UI(env)
    ui.send('/start')
    with env.db.transaction() as s:
        from database import enqueue
        Context(s, env.cfg, actor(s, env)).respond('شرح گزارش ' * 1000)
        enqueue(s, 103, 'اعلان مستقل')
    asyncio.run(ui.app.deliver())
    ui.send(action='np:1')
    assert ui.view().message_id == 500
    assert sum(m == 'sendMessage' for m, _ in ui.api.calls) == 2
    assert all(len(p.get('text', '')) <= 4096 for _, p in ui.api.calls)


def test_role_revocation_blocks_pending_view_and_back(env):
    ui = UI(env, 106)
    ui.send('/start')
    ui.send(action='admin')
    ui.send(action='foods:0', deliver=False)
    with env.db.transaction() as s:
        assign_role(s, env.cfg, actor(s, env, 'super'), actor(s, env, 'cafe'), RoleName.CAFETERIA_MANAGER, False)
    count = len(ui.api.calls)
    asyncio.run(ui.app.deliver())
    assert len(ui.api.calls) == count
    ui.send(action='back')
    assert 'خوش آمدید' in ui.text()
    assert 'admin' not in ui.view().view['actions'].values()


def test_role_permission_toggle_cannot_replay_or_reexecute_on_back(env):
    from models import Role
    ui = UI(env, 101)
    ui.send('/start')
    for action in ('admin', 'roles:0', 'roleview:CHEF'):
        ui.send(action=action)
    action = next(v for v in ui.view().view['actions'].values() if v.startswith('rperm:'))
    update = ui.send(action=action)
    with env.db.transaction() as s:
        changed = s.get(Role, 'CHEF').permissions
    update['update_id'] = 6
    update['callback_query']['id'] = '2-replay'
    ui.process(update)
    ui.seq = 6
    ui.send(action='back')
    assert 'نقش‌ها و مجوزها' in ui.text()
    with env.db.transaction() as s:
        assert s.get(Role, 'CHEF').permissions == changed


def test_receipt_reference_saved_and_user_photo_not_deleted(env):
    ui = reserve(UI(env))
    ui.confirm()
    with env.db.transaction() as s:
        pid = s.scalar(select(Payment.id))
    ui.send(action=f'pay:{pid}')
    ui.send(action=f'upload:{pid}')
    ui.send(photo=[{'file_id': 'receipt-ref', 'width': 20, 'height': 20}])
    assert ui.state() is None
    with env.db.transaction() as s:
        assert s.get(Payment, pid).receipt_file_id == 'receipt-ref'
    assert all(p['message_id'] != ui.seq for m, p in ui.api.calls if m == 'deleteMessage')
    ui.send(action='back')
    assert not ui.state()  # Never restore an already-submitted receipt form.
    ui.send('/start')
    ui.send('/myid')
    with env.db.transaction() as s:
        payment = s.get(Payment, pid)
        assert payment.receipt_file_id == 'receipt-ref' and payment.status == 'SUBMITTED'
        assert s.get(Reservation, payment.reservation_id).status == 'PAYMENT_REVIEW'


def test_expired_navigation_recovers_and_old_client_gets_visible_feedback(env):
    ui = UI(env)
    ui.send('/start')
    expired = callback(2, 103, next(iter(ui.view().view['actions'])))
    with env.db.transaction() as s:
        s.get(Navigation, env.ids['student']).updated_at = utcnow()-timedelta(hours=1)
    ui.process(expired)
    assert 'خوش آمدید' in ui.text()
    expired['update_id'] = 3
    expired['callback_query']['id'] = '1-old-client'
    ui.process(expired)
    assert navigation.STALE in ui.text()
    assert sum(m == 'sendMessage' for m, _ in ui.api.calls) == 1


def test_cancel_keeps_confirmed_reservation_and_profile(env):
    from services import reservation_service as service
    from models import ReservationStatus
    ui = reserve(UI(env))
    ui.confirm()
    with env.db.transaction() as s:
        reservation = s.scalar(select(Reservation))
        reservation.status = ReservationStatus.CONFIRMED
        rid = reservation.id
    ui.send(action=f'rcancel:{rid}')
    ui.send(action='cancel')
    with env.db.transaction() as s:
        assert service.owned(s, actor(s, env), rid).status == ReservationStatus.CONFIRMED
        assert actor(s, env).registered


def test_superseded_pending_pages_and_bounded_retries(env):
    ui = UI(env)
    ui.send('/start', deliver=False)
    ui.send('/start', deliver=False)
    asyncio.run(ui.app.deliver())
    assert sum(m == 'sendMessage' for m, _ in ui.api.calls) == 1
    ui.api.fail = BaleError(429)
    ui.send(action='profile')
    with env.db.transaction() as s:
        row = s.scalar(select(Outbox).order_by(Outbox.id.desc()))
        row.attempts = 11
        row.available_at = utcnow()-timedelta(seconds=1)
        put_setting(s, 'bale_delivery_after', 0)
    asyncio.run(ui.app.deliver())
    with env.db.transaction() as s:
        assert s.scalar(select(Outbox).order_by(Outbox.id.desc())).failed


def test_all_form_prompts_have_exit_controls(env):
    from handlers import admin, food, payments, tickets, users
    from states import FORMS, start
    from services.ticket_service import create_ticket
    with env.db.transaction() as s:
        user = actor(s, env, 'super')
        ticket = create_ticket(s, env.cfg, user, RoleName.FINANCIAL_MANAGER, 'موضوع', 'متن نمونه')
        common = {'summary': 'نمونه', 'user_id': env.ids['student'], 'field': 'phone',
                  'ticket_id': ticket.id, 'payment_id': 1, 'reservation_id': 1,
                  'menu_id': env.menu_id, 'source': '2026-11-05', 'target': '2026-11-06'}
        for name in FORMS:
            ctx = Context(s, env.cfg, user)
            start(ctx, name, common)
            nav = navigation.get(ctx)
            actions = nav.view['actions'].values()
            assert {'back', 'home', 'cancel'} <= set(actions), name
            assert all(len(key.encode()) <= 64 for key in nav.view['actions']), name


def test_schema_v2_upgrade_preserves_data_and_backs_up(env):
    from models import Setting
    from pathlib import Path
    with env.db.transaction() as s:
        s.get(Setting, 'schema_version').value = 2
    env.db.initialize()
    with env.db.transaction() as s:
        assert s.get(Setting, 'schema_version').value == 4
        assert s.scalar(select(func.count()).select_from(User)) == 6
    assert list((Path(env.db.engine.url.database).parent/'backups').glob('*.db'))


class TimelineAPI(FakeAPI):
    """Track actual chat order, deletions and still-active inline keyboards."""
    def __init__(self, delete_error=None):
        super().__init__()
        self.messages = {}
        self.next_id = 1000
        self.delete_error = delete_error

    def record_input(self, update):
        if 'message' in update:
            msg = update['message']
            self.messages[msg['message_id']] = {**msg, 'input': True}

    async def call(self, method, **payload):
        self.calls.append((method, payload))
        if method == 'deleteMessage':
            if self.delete_error:
                raise self.delete_error
            self.messages.pop(payload['message_id'], None)
        elif method == 'sendMessage':
            self.next_id += 1
            self.messages[self.next_id] = dict(payload)
            return {'message_id': self.next_id}
        elif method in {'editMessageText', 'editMessageReplyMarkup'}:
            self.messages[payload['message_id']].update(payload)
        return True

    def active(self):
        return [mid for mid, msg in self.messages.items()
                if msg.get('reply_markup', {}).get('inline_keyboard')]


@pytest.mark.parametrize('command', ['/start', '/myid', '/admin', '/cancel'])
def test_repeated_commands_delete_input_keep_latest_menu(env, command):
    api = TimelineAPI()
    ui = UI(env, sender=101, api=api)
    for _ in range(3):
        ui.send(command)
    assert len(api.messages) == 1
    assert api.active() == [ui.view().message_id]
    assert sum(m == 'sendMessage' for m, _ in api.calls) == (3 if command == '/start' else 1)
    assert [p['message_id'] for m, p in api.calls if m == 'deleteMessage' and p['message_id'] < 1000] == [1, 2, 3]
    if command == '/myid':
        assert '101' in ui.text()


@pytest.mark.parametrize('error', [BaleError(405), BaleError(403), BaleError(400, unsupported=True)])
def test_unsupported_deletion_is_cached_and_fresh_menu_at_bottom(env, error):
    api = TimelineAPI(delete_error=error)
    ui = UI(env, api=api)
    for _ in range(3):
        ui.send('/start')
    assert sum(m == 'deleteMessage' for m, _ in api.calls) == 1
    assert api.active() == [ui.view().message_id]
    assert list(api.messages)[-1] == ui.view().message_id
    ui.app = Application(env.cfg, env.db, api)
    ui.send('/myid')
    assert sum(m == 'deleteMessage' for m, _ in api.calls) == 1
    assert api.active() == [ui.view().message_id]


def test_refresh_after_notification_keeps_notification_and_user_evidence(env):
    from database import enqueue
    api = TimelineAPI()
    ui = UI(env, api=api)
    ui.send('/start')
    old = ui.view().message_id
    with env.db.transaction() as s:
        enqueue(s, 103, 'اعلان مهم پرداخت')
    asyncio.run(ui.app.deliver())
    notification = api.next_id
    ui.send('پیام مهم کاربر')
    evidence = ui.seq
    ui.send('/myid')
    assert old not in api.messages
    assert notification in api.messages and evidence not in api.messages
    assert list(api.messages)[-1] == ui.view().message_id
    assert api.active() == [ui.view().message_id]


def test_batched_start_commands_all_cleaned_with_one_menu(env):
    api = TimelineAPI()
    ui = UI(env, api=api)
    for _ in range(4):
        ui.send('/start', deliver=False)
    asyncio.run(ui.app.deliver())
    assert len(api.messages) == 1
    assert sum(m == 'sendMessage' for m, _ in api.calls) == 1
    assert [p['message_id'] for m, p in api.calls if m == 'deleteMessage'] == [1, 2, 3, 4]


def test_failed_command_delete_not_retried_during_send_rate_limit(env):
    class API(FakeAPI):
        async def call(self, method, **payload):
            self.calls.append((method, payload))
            if method == 'deleteMessage':
                raise BaleError(400)
            if method == 'sendMessage' and self.fail:
                raise self.fail
            return {'message_id': 500} if method == 'sendMessage' else True
    api = API()
    api.fail = BaleError(429, retry_after=1)
    ui = UI(env, api=api)
    ui.send('/start')
    with env.db.transaction() as s:
        row = s.scalar(select(Outbox).order_by(Outbox.id.desc()))
        row.available_at = utcnow()-timedelta(seconds=1)
    api.fail = None
    with env.db.transaction() as s:
        put_setting(s, 'bale_delivery_after', 0)
    asyncio.run(ui.app.deliver())
    assert sum(m == 'deleteMessage' for m, _ in api.calls) == 1
    assert ui.view().message_id == 500


def test_text_is_cleaned_but_media_caption_is_preserved(env):
    api = TimelineAPI()
    ui = UI(env, api=api)
    ui.send('/start متن اضافی مهم')
    ui.send(photo=[{'file_id': 'evidence', 'width': 1, 'height': 1}], caption='/start')
    assert 1 not in api.messages and 2 in api.messages
    assert [p['message_id'] for m, p in api.calls if m == 'deleteMessage'] == [1]


@pytest.mark.parametrize('sender', [101, 102, 103, 104, 105, 106])
def test_irrelevant_text_all_roles_cleaned_without_duplicate_menus(env, sender):
    api = TimelineAPI()
    ui = UI(env, sender=sender, api=api)
    ui.send('/start')
    for text in ('متن بی‌ربط', '/unknown', 'پیام نامرتبط دیگر'):
        ui.send(text)
        assert 'خوش آمدید' in ui.text()
        assert ui.state() is None
    assert len(api.messages) == 1
    assert sum(m == 'sendMessage' for m, _ in api.calls) == 1
    with env.db.transaction() as s:
        assert not any('متن بی‌ربط' in str(o.payload) for o in s.scalars(select(Outbox)))


@pytest.mark.parametrize('flow,inputs,expected', [
    ('food', ['غذای نمونه', '۱۲۳۰۰۰'], {'name': 'غذای نمونه', 'price_1': 123000}),
    ('card', ['۶۰۳۷۹۹۱۲۳۴۵۶۷۸۹۳'], {'number': '6037991234567893'}),
    ('register', ['محمد'], {'first_name': 'محمد'}),
])
def test_valid_inputs_are_committed_before_delete(env, flow, inputs, expected):
    from states import start
    class API(TimelineAPI):
        async def call(self, method, **payload):
            if method == 'deleteMessage' and payload['message_id'] == len(inputs):
                with env.db.transaction() as s:
                    state = s.get(Conversation, env.ids['super'])
                    assert state.data['step'] == len(inputs)
                    assert all(state.data['values'][k] == v for k, v in expected.items())
                    assert s.get(__import__('models').Setting, 'poll_offset').value == len(inputs)+1
            return await super().call(method, **payload)
    api = API()
    ui = UI(env, sender=101, api=api)
    with env.db.transaction() as s:
        start(Context(s, env.cfg, actor(s, env, 'super')), flow)
    asyncio.run(ui.app.deliver())
    for text in inputs:
        ui.send(text)
    assert len(api.messages) == 1


def test_invalid_date_cleanup_keeps_step_and_buttons(env):
    from states import start
    api = TimelineAPI()
    ui = UI(env, sender=106, api=api)
    with env.db.transaction() as s:
        start(Context(s, env.cfg, actor(s, env, 'cafe')), 'menu_new')
    asyncio.run(ui.app.deliver())
    ui.send('hello')
    assert ui.state().data['step'] == 0
    assert 'hello' not in str(ui.state().data)
    assert {'back', 'home', 'cancel'} <= set(ui.view().view['actions'].values())
    assert 'تاریخ' in ui.text() and 1 not in api.messages


def test_ticket_draft_committed_before_cleanup_and_history_saved(env):
    from states import start
    from models import TicketMessage
    class API(TimelineAPI):
        async def call(self, method, **payload):
            if method == 'deleteMessage' and payload['message_id'] == 1:
                with env.db.transaction() as s:
                    assert s.get(Conversation, env.ids['student']).data['values']['body'] == '/متن کامل تیکت'
            return await super().call(method, **payload)
    ui = UI(env, api=API())
    with env.db.transaction() as s:
        ctx = Context(s, env.cfg, actor(s, env))
        start(ctx, 'ticket_new', {'department': 'FINANCIAL_MANAGER', 'subject': 'موضوع تست', 'priority': 'NORMAL'})
        state = s.get(Conversation, ctx.user.id)
        state.data = {**state.data, 'step': 3}
        from states import prompt
        prompt(ctx, state)
    asyncio.run(ui.app.deliver())
    ui.send('/متن کامل تیکت')
    ui.confirm()
    with env.db.transaction() as s:
        assert s.scalar(select(TicketMessage.body)) == '/متن کامل تیکت'
    assert 1 not in ui.api.messages


def test_processing_failure_does_not_delete_input(env, monkeypatch):
    import main
    api = TimelineAPI()
    ui = UI(env, api=api)
    def fail(*args, **kwargs):
        raise RuntimeError('unexpected processing error')
    monkeypatch.setattr(main, 'dispatch', fail)
    with pytest.raises(RuntimeError):
        ui.send('داده هنوز ذخیره نشده')
    assert 1 in api.messages
    assert not any(m == 'deleteMessage' for m, _ in api.calls)
    with env.db.transaction() as s:
        assert s.scalar(select(func.count()).select_from(Outbox)) == 0


def test_plain_text_delete_failure_continues_and_does_not_retry(env):
    api = TimelineAPI(delete_error=BaleError(405))
    ui = UI(env, api=api)
    ui.send('متن بی‌ربط')
    ui.send('متن بعدی')
    assert 'خوش آمدید' in ui.text()
    assert api.active() == [ui.view().message_id]
    assert sum(m == 'deleteMessage' for m, _ in api.calls) == 1


def test_delete_requires_explicit_api_confirmation(env):
    class API(FakeAPI):
        async def call(self, method, **payload):
            return False
    assert asyncio.run(navigation.cleanup_user_message(API(), env.db, 103, 1)) is False


class StartAPI(TimelineAPI):
    """Reject missing edits; assert a tracked menu exists before every cleanup."""
    def __init__(self, env, **kwargs):
        super().__init__(**kwargs)
        self.env = env
        self.send_error = None

    async def call(self, method, **payload):
        if method == 'sendMessage' and self.send_error:
            self.calls.append((method, payload))
            raise self.send_error
        if method == 'editMessageText' and payload['message_id'] not in self.messages:
            self.calls.append((method, payload))
            raise BaleError(400)
        if method == 'deleteMessage':
            with self.env.db.transaction() as s:
                user = s.scalar(select(User).where(User.chat_id == payload['chat_id']))
                active_id = s.get(Navigation, user.id).message_id
                assert active_id in self.active()
                assert active_id != payload['message_id']
        return await super().call(method, **payload)


@pytest.mark.parametrize('language', ['fa', 'en'])
@pytest.mark.parametrize('sender', [777, 103, 101])
def test_start_language_independent_screen_before_cleanup(env, language, sender):
    ui = UI(env, sender=sender, api=StartAPI(env))
    ui.send('/start', **{'from': {'id': sender, 'language_code': language}})
    assert ui.api.calls[0][0] == 'sendMessage'
    assert ui.api.active() == [ui.view().message_id]
    assert 1 not in ui.api.messages
    if sender == 777:
        assert ui.state().flow == 'register' and ui.state().data['step'] == 0
    else:
        assert 'خوش آمدید' in ui.text()
        assert ('admin' in ui.view().view['actions'].values()) == (sender == 101)
    ui.send('/start@selfunibot payload')
    assert len(ui.api.messages) == 1


@pytest.mark.parametrize('stale_id', [999, 0, -1, 2])
def test_start_recovers_missing_or_invalid_menu_id(env, stale_id):
    api = StartAPI(env)
    ui = UI(env, api=api)
    ui.send('/start')
    api.messages.clear()  # Previous conversation/menu is no longer available.
    with env.db.transaction() as s:
        s.get(Navigation, env.ids['student']).message_id = stale_id
    ui.send('/start')
    assert api.active() == [ui.view().message_id]
    assert 2 not in api.messages


@pytest.mark.parametrize('failure', [BaleError(0), BaleError(429), BaleError(403)])
def test_start_send_failure_preserves_start_and_old_menu(env, failure):
    api = StartAPI(env)
    ui = UI(env, api=api)
    ui.send('/start')
    old_id = ui.view().message_id
    with env.db.transaction() as s:
        navigation.set_tail(s, env.ids['student'], False)
    api.send_error = failure
    before = len(api.calls)
    ui.send('/start')
    assert 2 in api.messages and old_id in api.messages
    assert ui.view().message_id == old_id
    assert not any(m == 'deleteMessage' for m, _ in api.calls[before:])
    api.send_error = None
    with env.db.transaction() as s:
        put_setting(s, 'bale_delivery_after', 0)
    ui.send('/start')
    assert api.active() == [ui.view().message_id]
    assert ui.view().message_id != old_id


def test_start_cleanup_failure_keeps_menu_visible(env):
    api = StartAPI(env, delete_error=BaleError(405))
    ui = UI(env, api=api)
    for _ in range(3):
        ui.send('/start')
        assert api.active() == [ui.view().message_id]
    assert sum(m == 'deleteMessage' for m, _ in api.calls) == 1


def test_batched_starts_wait_for_successful_menu_before_any_cleanup(env):
    api = StartAPI(env)
    ui = UI(env, api=api)
    for _ in range(3):
        ui.send('/start', deliver=False)
    api.send_error = BaleError(429)
    asyncio.run(ui.app.deliver())
    assert not any(m == 'deleteMessage' for m, _ in api.calls)
    assert {1, 2, 3} <= set(api.messages)
    api.send_error = None
    with env.db.transaction() as s:
        put_setting(s, 'bale_delivery_after', 0)
        row = s.scalar(select(Outbox).order_by(Outbox.id.desc()))
        row.available_at = utcnow()-timedelta(seconds=1)
    asyncio.run(ui.app.deliver())
    assert api.active() == [ui.view().message_id]
    assert len(api.messages) == 1


def test_start_not_deleted_when_delivery_is_denied(env):
    api = TimelineAPI()
    ui = UI(env, api=api)
    with env.db.transaction() as s:
        actor(s, env).blocked = True
    ui.send('/start')
    assert 1 in api.messages
    assert not any(m == 'deleteMessage' for m, _ in api.calls)


@pytest.mark.parametrize('sender', [777, 103, 101])
def test_start_sends_visible_screen_when_cached_menu_is_not_visible(env, sender):
    class ReopenedChatAPI(StartAPI):
        hidden = None

        def active(self):
            # Editing server-side history does not add a new visible message.
            return [mid for mid in super().active() if mid != self.hidden]

    api = ReopenedChatAPI(env)
    ui = UI(env, sender=sender, api=api)
    ui.send('/start')
    api.hidden = ui.view().message_id
    before = len(api.calls)
    ui.send('/start')
    assert api.calls[before][0] == 'sendMessage'
    assert api.active() == [ui.view().message_id]
    assert ui.view().message_id != api.hidden
    assert api.hidden not in api.messages
    if sender == 777:
        assert ui.state().flow == 'register'
        ui.send('محمد')
        assert ui.state().data['values']['first_name'] == 'محمد'
    else:
        assert 'خوش آمدید' in ui.text()
        assert ('admin' in ui.view().view['actions'].values()) == (sender == 101)
        ui.send(action='profile')
        ui.send('متن نامرتبط')
        assert 'خوش آمدید' in ui.text()
    assert ui.seq not in api.messages  # Subsequent text cleanup still works.
    assert len(api.messages) == 1
    assert sum(m == 'sendMessage' for m, _ in api.calls) == 2
