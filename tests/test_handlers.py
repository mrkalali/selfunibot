import asyncio
from datetime import timedelta

from conftest import actor
from sqlalchemy import func, select

from bale_api import BaleError
from handlers import Context
from main import Application, cursor, event_from
from models import (
    Conversation,
    Navigation,
    MealMenu,
    Outbox,
    Payment,
    PaymentStatus,
    Reservation,
    RoleName,
    Ticket,
    User,
    utcnow,
)
from permissions import assign_role
from services.ticket_service import create_ticket


class FakeAPI:
    def __init__(self):
        self.calls = []
        self.fail = None

    async def call(self, method, **payload):
        self.calls.append((method, payload))
        if self.fail:
            raise self.fail
        return {'message_id': 500} if method in {'sendMessage', 'editMessageText', 'sendPhoto', 'sendDocument'} else True

    async def receipt(self, file_id, limit):
        return "a" * 64


def message(update_id, sender, text=None, **fields):
    return {
        "update_id": update_id,
        "message": {
            "message_id": update_id,
            "from": {"id": sender},
            "chat": {"id": sender, "type": "private"},
            "text": text,
            **fields,
        },
    }


def callback(update_id, sender, data):
    return {
        "update_id": update_id,
        "callback_query": {
            "id": f"2-{update_id}",
            "from": {"id": sender},
            "data": data,
            "message": {
                "message_id": 500,
                "from": {"id": 900, "is_bot": True},
                "chat": {"id": sender, "type": "private"},
                "text": "منوی ربات",
            },
        },
    }


class Chat:
    def __init__(self, env):
        self.env, self.api, self.update_id = env, FakeAPI(), 0
        self.app = Application(env.cfg, env.db, self.api)

    def send(self, sender, text=None, action=None, **fields):
        # Handler contract tests inject a server-issued route. Real navigation
        # tests in test_navigation.py use only buttons emitted by the application.
        if action and not action.startswith('n:'):
            from services.user_service import identify
            import navigation
            with self.env.db.transaction() as s:
                user = identify(s, sender, sender)
                nav = navigation.get(Context(s, self.env.cfg, user))
                code = f'n:test:{self.update_id+1}'
                nav.view = {**nav.view, 'actions': {code: action}}
                nav.message_id = 500
            action = code
        self.update_id += 1
        update = (
            callback(self.update_id, sender, action)
            if action
            else message(self.update_id, sender, text, **fields)
        )
        asyncio.run(self.app.process_update(update))
        return update

    def form(self, sender, **values):
        for key, value in values.items():
            with self.env.db.transaction() as s:
                user = s.scalar(select(User).where(User.bale_id == sender))
                state = s.get(Conversation, user.id)
                from states import FORMS, fields_for

                field = fields_for(FORMS[state.flow], Context(s,self.env.cfg,user))[state.data["step"]]
                assert field.key == key
                data = dict(state.data)
            if field.choices or field.kind=='date':
                self.send(sender, action=f"fv:{data['nonce']}:{data['step']}:{value}")
            else:
                self.send(sender, text=str(value))

    def confirm(self, sender):
        with self.env.db.transaction() as s:
            user = s.scalar(select(User).where(User.bale_id == sender))
            state = s.get(Conversation, user.id)
            data = state.data.copy()
        return self.send(sender, action=f"fo:{data['nonce']}")


def test_sender_source_and_private_only():
    assert event_from(callback(1, 101, "admin"))["sender_id"] == 101
    update = message(1, 103, "/admin", forward_from={"id": 101})
    assert event_from(update)["sender_id"] == 103
    update["message"]["chat"]["type"] = "group"
    assert event_from(update) is None
    update = callback(2, 103, "admin")
    update["callback_query"]["message"]["chat"]["id"] = 101
    assert event_from(update) is None


def test_myid_admin_denial_and_fake_role_callback(env):
    chat = Chat(env)
    chat.send(103, text="/myid")
    chat.send(103, text="/admin")
    chat.send(103, action=f"role:{env.ids['student']}")
    with env.db.transaction() as s:
        texts = [o.payload.get("text", "") for o in s.scalars(select(Outbox))]
        assert "103" in texts[0]
        assert sum("اجازه دسترسی" in t for t in texts) == 2
        assert s.get(Conversation, env.ids["student"]) is None


def test_complete_registration_and_persistent_forms(env):
    chat = Chat(env)
    chat.send(777, text="/start")
    chat.send(777, action="register")
    chat.form(777, first_name="مریم", last_name="رضایی", identity_number="777001")
    # Recreate application: form remains in SQLite.
    chat.app = Application(env.cfg, env.db, chat.api)
    chat.form(777, phone="۰۹۱۲۷۷۷۷۷۷۷", gender="FEMALE", category="FACULTY")
    chat.confirm(777)
    with env.db.transaction() as s:
        user = s.scalar(select(User).where(User.bale_id == 777))
        assert user.registered and user.approved and user.category == RoleName.FACULTY
        assert not s.get(Conversation, user.id)


def test_full_paid_workflow_and_update_replay(env):
    chat = Chat(env)
    chat.send(103, action=f"item:{env.menu_id}")
    update = chat.confirm(103)
    asyncio.run(chat.app.process_update(update))
    with env.db.transaction() as s:
        assert s.scalar(select(func.count()).select_from(Reservation)) == 1
        payment = s.scalar(select(Payment))
        payment_id, reservation_id = payment.id, payment.reservation_id
    chat.send(103, action=f"pay:{payment_id}")
    chat.send(103, action=f"upload:{payment_id}")
    chat.send(
        103, photo=[{"file_id": "image", "width": 20, "height": 20}], caption="۱۲۳۴۵۶"
    )
    chat.send(102, action="queue:0")
    chat.send(102, action=f"review:{payment_id}")
    chat.send(102, action=f"pa:{payment_id}")
    chat.confirm(102)
    with env.db.transaction() as s:
        assert s.get(Payment, payment_id).status == PaymentStatus.APPROVED
        assert str(s.get(Reservation, reservation_id).status) == "CONFIRMED"
        assert s.get(Payment, payment_id).tracking_number == "123456"
        menu = s.get(MealMenu, env.menu_id)
        now = utcnow()
        menu.meal_date = now.astimezone(env.cfg.tz).date()
        menu.reserve_until = now - timedelta(hours=2)
        menu.cancel_until = now - timedelta(hours=2)
        menu.collection_start, menu.collection_end = (
            now - timedelta(minutes=1),
            now + timedelta(minutes=1),
        )
    chat.send(103, action=f"collect:{reservation_id}")
    chat.confirm(103)
    chat.send(105, action="kitchen")
    with env.db.transaction() as s:
        assert str(s.get(Reservation, reservation_id).status) == "COLLECTED"
        assert cursor(s) == chat.update_id + 1


def test_ticket_ui_history_and_foreign_callback_denied(env):
    chat = Chat(env)
    chat.send(103, action="ticketnew")
    chat.form(
        103,
        department="FINANCIAL_MANAGER",
        subject="پیگیری واریز",
        priority="HIGH",
        body="رسید را ارسال کرده‌ام",
    )
    chat.confirm(103)
    with env.db.transaction() as s:
        ticket_id = s.scalar(select(Ticket.id))
    chat.send(102, action=f"tr:{ticket_id}")
    chat.form(102, body="واریز شما در حال بررسی است")
    chat.confirm(102)
    chat.send(104, action=f"ticket:{ticket_id}:0")
    with env.db.transaction() as s:
        last = s.scalar(select(Outbox).order_by(Outbox.id.desc()))
        assert "اجازه دسترسی" in last.payload["text"]
        assert "رسید را" not in last.payload["text"]


def test_admin_food_weekly_menu_settings_and_broadcast_forms(env):
    chat = Chat(env)
    chat.send(106, action="foodnew")
    chat.form(106, name="عدس پلو", price_1="50000", price_2="60000", price_3="70000", price_4="80000", price_5="90000", active="true")
    chat.confirm(106)
    with env.db.transaction() as s:
        from models import Food

        food_id = s.scalar(select(Food.id).where(Food.name == "عدس پلو"))
        menu = s.get(MealMenu, env.menu_id)
        day = menu.meal_date.isoformat()
    chat.send(106, action="menunew")
    chat.form(106, day=day, food_id=str(food_id))
    chat.confirm(106)
    with env.db.transaction() as s:
        assert s.scalar(select(func.count()).select_from(MealMenu)) == 2
    chat.send(101, action="setting:registration_approval")
    chat.form(101, value="true")
    chat.confirm(101)
    chat.send(101, action="broadcast")
    chat.form(101, group="FEMALE", body="اطلاعیه آزمایشی دانشگاه")
    chat.confirm(101)
    with env.db.transaction() as s:
        announcements = [
            o
            for o in s.scalars(select(Outbox))
            if o.payload.get("text", "").startswith("📢")
        ]
        assert len(announcements) == 1 and announcements[0].payload["chat_id"] == 104


def test_stale_confirmation_and_role_revoked_mid_form(env):
    chat = Chat(env)
    chat.send(106, action="foodnew")
    chat.form(106, name="نام غذا", price_1="100",price_2="100",price_3="100",price_4="100",price_5="100", active="true")
    with env.db.transaction() as s:
        assign_role(
            s,
            env.cfg,
            actor(s, env, "super"),
            actor(s, env, "cafe"),
            RoleName.CAFETERIA_MANAGER,
            False,
        )
    chat.confirm(106)
    with env.db.transaction() as s:
        last = s.scalar(select(Outbox).order_by(Outbox.id.desc()))
        assert "اجازه دسترسی" in last.payload["text"]
    chat.send(103, action=f"item:{env.menu_id}")
    first = chat.confirm(103)
    old_action = first["callback_query"]["data"]
    chat.send(103, action=old_action)
    with env.db.transaction() as s:
        assert s.scalar(select(func.count()).select_from(Reservation)) == 1


def test_outbox_retry_edit_fallback_and_permission_recheck(env):
    api = FakeAPI()
    app = Application(env.cfg, env.db, api)
    with env.db.transaction() as s:
        s.add(Navigation(user_id=env.ids['student'], message_id=9, view={}, history=[]))
        Context(s, env.cfg, actor(s, env), 9, True).respond("سلام")
    api.fail = BaleError(429, retry_after=1)
    asyncio.run(app.deliver())
    with env.db.transaction() as s:
        row = s.scalar(select(Outbox))
        assert row.attempts == 1 and row.sent_at is None and not row.failed
        row.available_at = utcnow() - timedelta(seconds=1)
        from database import put_setting
        put_setting(s, 'bale_delivery_after', 0)
    api.fail = None
    asyncio.run(app.deliver())
    with env.db.transaction() as s:
        assert s.scalar(select(Outbox)).sent_at
        ctx = Context(s, env.cfg, actor(s, env, "finance"), guard="PAYMENTS")
        ctx.respond("اطلاعات خصوصی رسید")
        assign_role(
            s,
            env.cfg,
            actor(s, env, "super"),
            actor(s, env, "finance"),
            RoleName.FINANCIAL_MANAGER,
            False,
        )
    before = len(api.calls)
    asyncio.run(app.deliver())
    assert len(api.calls) == before


def test_ticket_outbox_rechecks_department(env):
    chat = Chat(env)
    with env.db.transaction() as s:
        ticket = create_ticket(
            s,
            env.cfg,
            actor(s, env),
            RoleName.FINANCIAL_MANAGER,
            "موضوع مالی",
            "متن خصوصی تیکت",
        )
        ticket_id = ticket.id
    chat.send(102, action=f"ticket:{ticket_id}:0")
    with env.db.transaction() as s:
        assign_role(
            s,
            env.cfg,
            actor(s, env, "super"),
            actor(s, env, "finance"),
            RoleName.FINANCIAL_MANAGER,
            False,
        )
    asyncio.run(chat.app.deliver(100))
    assert not any("متن خصوصی" in p.get("text", "") for _, p in chat.api.calls)


def test_edit_falls_back_to_send_message(env):
    class CannotEdit(FakeAPI):
        async def call(self, method, **payload):
            self.calls.append((method, payload))
            if method == "editMessageText":
                raise BaleError(400)
            return {'message_id': 501} if method == 'sendMessage' else True

    api = CannotEdit()
    with env.db.transaction() as s:
        s.add(Navigation(user_id=env.ids['student'], message_id=9, view={}, history=[]))
        Context(s, env.cfg, actor(s, env), 9, True).respond("پیام جدید")
    asyncio.run(Application(env.cfg, env.db, api).deliver())
    assert [m for m, _ in api.calls] == ["editMessageText", "deleteMessage", "sendMessage"]
    assert "message_id" not in api.calls[-1][1]


def test_bad_weekly_menu_rolls_back_entire_confirmation(env):
    chat = Chat(env)
    with env.db.transaction() as s:
        menu = s.get(MealMenu, env.menu_id)
        day = (menu.meal_date - timedelta(days=1)).isoformat()
    from services.reservation_service import copy_menus
    from permissions import DomainError
    import pytest
    with env.db.transaction() as s:
        from services.common import parse_date
        with pytest.raises(DomainError):
            copy_menus(s,env.cfg,actor(s,env,'cafe'),parse_date(day)+timedelta(days=1),parse_date(day)+timedelta(days=1),7)
        assert s.scalar(select(func.count()).select_from(MealMenu)) == 1
