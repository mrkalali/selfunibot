from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta

import pytest
from conftest import actor
from sqlalchemy import func, select

from database import Database, put_setting
from models import MealMenu, Reservation, FoodPrice, utcnow
from models import ReservationStatus as RS
from permissions import DomainError
from services import reservation_service as svc


def test_reservation_pending_snapshot_and_duplicate(env):
    with env.db.transaction() as s:
        user = actor(s, env)
        row = svc.reserve(s, env.cfg, user, env.menu_id)
        assert row.status == RS.PENDING_PAYMENT and row.amount == 100000
        assert row.gender == user.gender
        with pytest.raises(DomainError):
            svc.reserve(s, env.cfg, user, env.menu_id)
        assert s.get(MealMenu, env.menu_id).reserved_count == 1


def test_capacity_race_between_transactions(env):
    with env.db.transaction() as s:
        s.get(MealMenu, env.menu_id).capacity = 1

    def book(name):
        try:
            with env.db.transaction() as s:
                svc.reserve(s, env.cfg, actor(s, env, name), env.menu_id)
            return True
        except DomainError:
            return False

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(book, ["student", "other"])) == [False, True]
    with env.db.transaction() as s:
        assert s.get(MealMenu, env.menu_id).reserved_count == 1
        assert s.scalar(select(func.count()).select_from(Reservation)) == 1


def test_deadline_and_capacity(env):
    with env.db.transaction() as s:
        menu = s.get(MealMenu, env.menu_id)
        with pytest.raises(DomainError):
            svc.reserve(s, env.cfg, actor(s, env), menu.id, now=menu.reserve_until)
        menu.capacity = 0
        with pytest.raises(DomainError):
            svc.reserve(s, env.cfg, actor(s, env), menu.id)


def test_free_meal_collection_ownership_window_duplicate(env):
    with env.db.transaction() as s:
        menu = s.get(MealMenu, env.menu_id)
        menu.price = 0
        for tariff in s.scalars(select(FoodPrice).where(FoodPrice.food_id==menu.food_id)): tariff.amount=0
        user = actor(s, env)
        row = svc.reserve(s, env.cfg, user, menu.id)
        assert row.status == RS.CONFIRMED
        with pytest.raises(DomainError):
            svc.collect(
                s, env.cfg, actor(s, env, "other"), row.id, now=menu.collection_start
            )
        with pytest.raises(DomainError):
            svc.collect(
                s,
                env.cfg,
                user,
                row.id,
                now=menu.collection_start - timedelta(seconds=1),
            )
        svc.collect(s, env.cfg, user, row.id, now=menu.collection_start)
        assert row.collected_at == menu.collection_start and row.status == RS.COLLECTED
        with pytest.raises(DomainError):
            svc.collect(s, env.cfg, user, row.id, now=menu.collection_start)
        svc.collect(
            s,
            env.cfg,
            actor(s, env, "cafe"),
            row.id,
            staff=True,
            now=menu.collection_start,
        )
        assert row.staff_verified_by == env.ids["cafe"]
        with pytest.raises(DomainError):
            svc.collect(
                s,
                env.cfg,
                actor(s, env, "cafe"),
                row.id,
                staff=True,
                now=menu.collection_start,
            )


def test_cancel_expire_release_once_and_deadlines(env):
    with env.db.transaction() as s:
        row = svc.reserve(s, env.cfg, actor(s, env), env.menu_id)
        svc.expire_holds(s, row.hold_expires_at)
        assert row.status == RS.EXPIRED
        assert svc.expire_holds(s, utcnow() + timedelta(days=10)) == 0
        assert s.get(MealMenu, env.menu_id).reserved_count == 0
        row = svc.reserve(s, env.cfg, actor(s, env), env.menu_id)
        menu = s.get(MealMenu, env.menu_id)
        with pytest.raises(DomainError):
            svc.cancel(s, env.cfg, actor(s, env), row.id, now=menu.cancel_until)
        svc.cancel(s, env.cfg, actor(s, env), row.id)
        assert svc.cancel(s, env.cfg, actor(s, env), row.id).status == RS.CANCELLED
        assert menu.reserved_count == 0


def test_multiple_policy_and_db_persistence(env):
    with env.db.transaction() as s:
        put_setting(s, "allow_multiple_reservations", True)
        s.flush()
        svc.reserve(s, env.cfg, actor(s, env), env.menu_id)
        with pytest.raises(DomainError, match='برای این روز قبلاً'):
            svc.reserve(s, env.cfg, actor(s, env), env.menu_id)
    reopened = Database(env.cfg)
    reopened.initialize()
    with reopened.transaction() as s:
        assert s.scalar(select(func.count()).select_from(Reservation)) == 1
        assert s.get(MealMenu, env.menu_id).reserved_count == 1
    reopened.engine.dispose()


def test_gender_category_report(env):
    with env.db.transaction() as s:
        menu = s.get(MealMenu, env.menu_id)
        menu.price = 0
        for tariff in s.scalars(select(FoodPrice).where(FoodPrice.food_id==menu.food_id)): tariff.amount=0
        for name in ("student", "other"):
            svc.reserve(s, env.cfg, actor(s, env, name), menu.id)
        rows = svc.kitchen_report(s, env.cfg, actor(s, env, "chef"), menu.meal_date)
        assert sum(row[-1] for row in rows) == 2
        assert {str(row[4]) for row in rows} == {"MALE", "FEMALE"}
        with pytest.raises(DomainError):
            svc.kitchen_report(s, env.cfg, actor(s, env), menu.meal_date)
        put_setting(s, "gender_reports", False)
        s.flush()
        rows = svc.kitchen_report(s, env.cfg, actor(s, env, "chef"), menu.meal_date)
        assert all(row[4] is None for row in rows)


def test_capacity_edit_below_bookings_denied(env):
    with env.db.transaction() as s:
        svc.reserve(s, env.cfg, actor(s, env), env.menu_id)
        m = s.get(MealMenu, env.menu_id)
        with pytest.raises(DomainError):
            svc.save_menu(
                s,
                env.cfg,
                actor(s, env, "cafe"),
                menu_id=m.id,
                food_id=m.food_id,
                meal_date=m.meal_date,
                meal=m.meal,
                price=m.price,
                capacity=0,
                reserve_until=m.reserve_until,
                cancel_until=m.cancel_until,
                collection_start=m.collection_start,
                collection_end=m.collection_end,
            )
