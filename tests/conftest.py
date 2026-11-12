from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import delete

from config import Config
from database import Database
from models import Meal, RoleName, User, Outbox, utcnow
import models
from permissions import assign_role
from services.payment_service import configure_card
from services.reservation_service import save_food, save_menu
from services.user_service import identify, register


@pytest.fixture(autouse=True)
def frozen_clock(monkeypatch):
    instant = datetime(2026, 11, 3, 9, tzinfo=UTC)
    monkeypatch.setattr(models, "_clock", lambda: instant)


@pytest.fixture
def env(tmp_path):
    cfg = Config(
        super_admin_ids=frozenset({101}),
        database_url=f"sqlite:///{tmp_path / 'test.db'}",
    )
    db = Database(cfg)
    db.initialize()
    ids = {}
    with db.transaction() as s:
        for i, name in enumerate(
            ("super", "finance", "student", "other", "chef", "cafe"), 101
        ):
            user = identify(s, i, i)
            register(
                s,
                cfg,
                user,
                {
                    "first_name": "نام",
                    "last_name": "خانوادگی",
                    "identity_number": str(i),
                    "phone": f"09120000{i:03d}",
                    "gender": "FEMALE" if i == 104 else "MALE",
                    "category": "STUDENT",
                },
            )
            user.approved = True  # Existing active accounts, independent of new-registration policy.
            ids[name] = user.id
        admin = s.get(User, ids["super"])
        for name, role in (
            ("finance", RoleName.FINANCIAL_MANAGER),
            ("chef", RoleName.CHEF),
            ("cafe", RoleName.CAFETERIA_MANAGER),
        ):
            assign_role(s, cfg, admin, s.get(User, ids[name]), role)
        configure_card(
            s,
            cfg,
            admin,
            "6037991234567893",
            "دانشگاه",
            "بانک دانشگاه",
            "مبلغ را به ریال واریز کنید.",
        )
        food = save_food(s, cfg, admin, "چلوخورش", 100000)
        day = utcnow().astimezone(cfg.tz).date() + timedelta(days=2)
        collection_start = datetime(day.year, day.month, day.day, 12, tzinfo=cfg.tz)
        menu = save_menu(
            s,
            cfg,
            admin,
            food_id=food.id,
            meal_date=day,
            meal=Meal.LUNCH,
            price=food.price,
            capacity=3,
            reserve_until=collection_start - timedelta(hours=3),
            cancel_until=collection_start - timedelta(hours=2),
            collection_start=collection_start,
            collection_end=collection_start + timedelta(hours=2),
        )
        menu_id, food_id = menu.id, food.id
        s.execute(delete(Outbox))  # Discard only notifications from fixture setup.
    yield SimpleNamespace(cfg=cfg, db=db, ids=ids, menu_id=menu_id, food_id=food_id)
    db.engine.dispose()


def actor(s, env, name="student"):
    return s.get(User, env.ids[name])
