from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta

import pytest
from conftest import actor
from sqlalchemy import select

from models import MealMenu, Payment, utcnow
from models import PaymentStatus as PS
from models import ReservationStatus as RS
from permissions import DomainError
from services import payment_service as pay
from services import reservation_service as res
from services.admin_service import financial_report


def pending(s, env, name="student"):
    r = res.reserve(s, env.cfg, actor(s, env, name), env.menu_id)
    s.flush()
    p = s.scalar(select(Payment).where(Payment.reservation_id == r.id))
    return r, p


def submitted(s, env, name="student", now=None):
    r, p = pending(s, env, name)
    pay.submit_receipt(
        s, env.cfg, actor(s, env, name), p.id, "bale-file", "a" * 64, now=now
    )
    return r, p


def test_receipt_ownership_and_pending_only(env):
    with env.db.transaction() as s:
        r, p = pending(s, env)
        with pytest.raises(DomainError):
            pay.submit_receipt(
                s, env.cfg, actor(s, env, "other"), p.id, "file", "a" * 64
            )
        pay.submit_receipt(s, env.cfg, actor(s, env), p.id, "file", "a" * 64)
        assert r.status == RS.PAYMENT_REVIEW
        with pytest.raises(DomainError):
            pay.submit_receipt(s, env.cfg, actor(s, env), p.id, "other-file", "b" * 64)


def test_queue_chronological_then_id_and_duplicates_warning(env):
    with env.db.transaction() as s:
        time = utcnow()
        _r1, p1 = submitted(s, env, now=time)
        _r2, p2 = submitted(s, env, "other", now=time)
        finance = actor(s, env, "finance")
        assert [p.id for p in pay.review_queue(s, env.cfg, finance)] == [p1.id, p2.id]
        p2.submitted_at = time - timedelta(seconds=5)
        s.flush()
        assert [p.id for p in pay.review_queue(s, env.cfg, finance)] == [p2.id, p1.id]
        assert pay.duplicate_warning(s, env.cfg, finance, p1)
        assert p1.status == p2.status == PS.SUBMITTED
        with pytest.raises(DomainError):
            pay.review_queue(s, env.cfg, actor(s, env, "chef"))


def test_approval_and_double_approval_rejected(env):
    with env.db.transaction() as s:
        r, p = submitted(s, env)
        with pytest.raises(DomainError):
            pay.review(s, env.cfg, actor(s, env), p.id, "approve")
        pay.review(s, env.cfg, actor(s, env, "finance"), p.id, "approve")
        assert r.status == RS.CONFIRMED and p.status == PS.APPROVED
        assert p.reviewed_by == env.ids["finance"] and p.reviewed_at
        with pytest.raises(DomainError):
            pay.review(s, env.cfg, actor(s, env, "super"), p.id, "approve")


@pytest.mark.parametrize(
    "decision,status", [("reject", PS.REJECTED), ("correct", PS.CORRECTION_REQUESTED)]
)
def test_rejection_preserves_attempt_history(env, decision, status):
    with env.db.transaction() as s:
        r, p = submitted(s, env)
        pay.review(
            s,
            env.cfg,
            actor(s, env, "finance"),
            p.id,
            decision,
            "مبلغ یا تصویر را بررسی کنید",
        )
        assert p.status == status and p.rejection_reason and p.receipt_file_id
        assert r.status == RS.PENDING_PAYMENT
        s.flush()
        attempts = s.scalars(
            select(Payment).where(Payment.reservation_id == r.id).order_by(Payment.id)
        ).all()
        assert len(attempts) == 2 and attempts[1].status == PS.PENDING


def test_approval_race(env):
    with env.db.transaction() as s:
        _r, p = submitted(s, env)
        payment_id = p.id

    def approve(name):
        try:
            with env.db.transaction() as s:
                pay.review(s, env.cfg, actor(s, env, name), payment_id, "approve")
            return True
        except DomainError:
            return False

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(approve, ["finance", "super"])) == [False, True]


def test_expired_hold_no_capacity_refund_path(env):
    with env.db.transaction() as s:
        menu = s.get(MealMenu, env.menu_id)
        menu.capacity = 1
        r, p = submitted(s, env)
        res.expire_holds(s, r.hold_expires_at)
        res.reserve(s, env.cfg, actor(s, env, "other"), menu.id)
        with pytest.raises(DomainError):
            pay.review(s, env.cfg, actor(s, env, "finance"), p.id, "approve")
        pay.review(
            s, env.cfg, actor(s, env, "finance"), p.id, "approve", refund_only=True
        )
        assert r.status == RS.EXPIRED and p.needs_refund
        pay.mark_refunded(s, env.cfg, actor(s, env, "finance"), p.id)
        assert p.refunded_at
        with pytest.raises(DomainError):
            pay.mark_refunded(s, env.cfg, actor(s, env, "finance"), p.id)


def test_expired_hold_reacquires_capacity_and_paid_cancel_refund(env):
    with env.db.transaction() as s:
        r, p = submitted(s, env)
        res.expire_holds(s, r.hold_expires_at)
        pay.review(s, env.cfg, actor(s, env, "finance"), p.id, "approve")
        assert (
            r.status == RS.CONFIRMED
            and s.get(MealMenu, env.menu_id).reserved_count == 1
        )
        res.cancel(s, env.cfg, actor(s, env), r.id)
        assert p.needs_refund
        report = financial_report(
            s,
            env.cfg,
            actor(s, env, "finance"),
            utcnow().astimezone(env.cfg.tz).date(),
            "day",
        )
        assert report["received"] == 100000 and report["refund_liability"] == 100000


def test_finance_cannot_review_own_receipt(env):
    with env.db.transaction() as s:
        _r, p = submitted(s, env, "finance")
        with pytest.raises(DomainError):
            pay.review(s, env.cfg, actor(s, env, "finance"), p.id, "approve")
