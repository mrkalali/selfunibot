import pytest
from conftest import actor
from sqlalchemy import func, select

from models import RoleName as R
from models import TicketMessage
from models import TicketStatus as TS
from permissions import DomainError
from services import ticket_service as svc


def test_ticket_creation_replies_history_status(env):
    with env.db.transaction() as s:
        user, finance = actor(s, env), actor(s, env, "finance")
        t = svc.create_ticket(
            s,
            env.cfg,
            user,
            R.FINANCIAL_MANAGER,
            "بررسی پرداخت",
            "رسید واریز را بررسی کنید",
        )
        svc.reply(s, env.cfg, finance, t.id, "در حال بررسی حساب هستیم")
        assert t.status == TS.ANSWERED
        svc.reply(s, env.cfg, user, t.id, "بسیار ممنون")
        assert t.status == TS.OPEN
        svc.set_status(s, env.cfg, finance, t.id, TS.IN_PROGRESS)
        svc.set_status(s, env.cfg, user, t.id, TS.CLOSED)
        with pytest.raises(DomainError):
            svc.reply(s, env.cfg, finance, t.id, "پاسخ جدید")
        svc.set_status(s, env.cfg, user, t.id, TS.OPEN)
        assert (
            s.scalar(
                select(func.count())
                .select_from(TicketMessage)
                .where(TicketMessage.ticket_id == t.id)
            )
            == 3
        )


def test_ticket_access_departments_and_owner(env):
    with env.db.transaction() as s:
        t = svc.create_ticket(
            s,
            env.cfg,
            actor(s, env),
            R.FINANCIAL_MANAGER,
            "درخواست مالی",
            "بررسی رسید واریز",
        )
        for name in ("other", "chef", "cafe"):
            with pytest.raises(DomainError):
                svc.accessible(s, env.cfg, actor(s, env, name), t.id)
            with pytest.raises(DomainError):
                svc.reply(s, env.cfg, actor(s, env, name), t.id, "پاسخ غیرمجاز")
        assert svc.accessible(s, env.cfg, actor(s, env, "super"), t.id) == t
        assert (
            len(svc.list_tickets(s, env.cfg, actor(s, env, "finance"), assigned=True))
            == 1
        )
        assert not svc.list_tickets(s, env.cfg, actor(s, env, "chef"), assigned=True)


def test_admin_to_user_and_chef_department_constraint(env):
    with env.db.transaction() as s:
        chef, user = actor(s, env, "chef"), actor(s, env)
        t = svc.create_ticket(
            s,
            env.cfg,
            chef,
            R.CHEF,
            "درباره غذا",
            "غذا آماده تحویل است",
            recipient_id=user.id,
        )
        assert t.user_id == user.id and t.sender_id == chef.id
        assert svc.accessible(s, env.cfg, user, t.id)
        with pytest.raises(DomainError):
            svc.create_ticket(
                s,
                env.cfg,
                chef,
                R.FINANCIAL_MANAGER,
                "غیرمجاز",
                "دسترسی غیرمجاز",
                recipient_id=user.id,
            )
        with pytest.raises(DomainError):
            svc.create_ticket(
                s,
                env.cfg,
                user,
                R.CHEF,
                "غیرمجاز",
                "ارسال به دیگری",
                recipient_id=chef.id,
            )
