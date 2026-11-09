import logging
from contextlib import contextmanager
from pathlib import Path

from sqlalchemy import create_engine, event, text, select
from sqlalchemy.engine import make_url
from sqlalchemy.orm import sessionmaker

from config import ROOT, Config
from models import Outbox, Role, RoleName, Setting, ReservationGroup, FoodPrice, Food, User, Reservation, MealMenu, Payment, PaymentCard

log = logging.getLogger(__name__)


class Database:
    def __init__(self, config: Config):
        url = make_url(config.database_url)
        if url.get_backend_name() != "sqlite":
            raise ValueError("این نسخه فقط پایگاه داده SQLite را پشتیبانی می‌کند.")
        if url.database and url.database != ":memory:":
            path = Path(url.database)
            path = path if path.is_absolute() else ROOT / path
            path.parent.mkdir(parents=True, exist_ok=True)
            url = url.set(database=str(path))
        self.engine = create_engine(
            url, connect_args={"check_same_thread": False, "timeout": 30}
        )

        @event.listens_for(self.engine, "connect")
        def configure(conn, record):
            record.info['profile_edit'] = False
            conn.create_function('profile_edit_allowed', 0, lambda: int(record.info.get('profile_edit', False)))
            conn.execute("PRAGMA foreign_keys=ON")
            conn.execute("PRAGMA busy_timeout=30000")
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=FULL")

        self.sessions = sessionmaker(self.engine, expire_on_commit=False)

    def initialize(self):
        from migrations import upgrade, install_guards
        upgrade(self.engine)
        with self.transaction() as s:
            seed(s, False)
            install_guards(s.connection())

    @contextmanager
    def transaction(self):
        # Acquire the SQLite writer lock BEFORE any reads. Every domain mutation
        # uses this unit of work, including independent processes and maintenance.
        with self.sessions() as session:
            session.execute(text("BEGIN IMMEDIATE"))
            try:
                yield session
                session.commit()
            except BaseException:
                session.rollback()
                raise


def get_setting(session, config, key):
    row = session.get(Setting, key)
    return row.value if row is not None else getattr(config, key)


def put_setting(session, key, value):
    row = session.get(Setting, key)
    if row:
        row.value = value
    else:
        session.add(Setting(key=key, value=value))


def enqueue(
    session, chat_id, message, keyboard=None, *, actor_id=None, permission=None,
    ticket_id=None, open_action=None, group=None, dedupe=None, open_label='📩 مشاهده در ربات',
):
    if chat_id is None:
        return
    if dedupe and session.scalar(select(Outbox.id).where(
        Outbox.payload['_dedupe'].as_string()==dedupe,
        Outbox.payload['chat_id'].as_integer()==chat_id).limit(1)):
        return
    payload = {"chat_id": chat_id, "text": message}
    if dedupe:
        payload['_dedupe'] = dedupe
    if group:
        payload['_group'] = group
    if keyboard:
        payload["reply_markup"] = keyboard
    row = Outbox(
            method="sendMessage",
            payload=payload,
            actor_id=actor_id,
            permission=permission,
            ticket_id=ticket_id,
        )
    session.add(row)
    if open_action:
        session.flush()
        row.payload = {**row.payload, '_open':open_action,
            'reply_markup':{'inline_keyboard':[[{'text':open_label,'callback_data':f'notice:{row.id}'}]]}}


def seed(s, migrated):
    from permissions import ROLE_PERMISSIONS
    from services.common import label
    version = s.get(Setting, "schema_version")
    if not version:
        s.add(Setting(key="schema_version", value=5))
    for role in RoleName:
        row = s.get(Role, role)
        if row is None:
            row = Role(name=role)
            s.add(row)
        if not row.title:
            row.title = label(role)
            row.permissions = list(ROLE_PERMISSIONS[role])
        if role == RoleName.SUPER_ADMIN and row.title in {'مدیر کل', 'مدیر اصلی'}:
            row.title = label(role)
    for code in ('STUDENT', 'STAFF', 'FACULTY', 'OTHER', 'GUEST'):
        if not s.scalar(select(ReservationGroup).where(ReservationGroup.code == code)):
            s.add(ReservationGroup(code=code, name=label(code)))
    s.flush()
    if migrated:
        groups = {g.code: g for g in s.scalars(select(ReservationGroup))}
        for user in s.scalars(select(User)):
            user.group_id = groups.get(user.category, groups['OTHER']).id
        for food in s.scalars(select(Food)):
            for code in ('STUDENT', 'STAFF', 'FACULTY', 'OTHER'):
                s.add(FoodPrice(food_id=food.id, group_id=groups[code].id, amount=food.price))
        for row in s.scalars(select(Reservation)):
            group = groups.get(row.category, groups['OTHER'])
            row.group_id, row.group_name = group.id, group.name
            row.food_name = s.get(Food, s.get(MealMenu, row.menu_id).food_id).name
        for payment in s.scalars(select(Payment)):
            card = s.get(PaymentCard, payment.card_id)
            payment.card_snapshot = {k: getattr(card, k) for k in ('number','holder','bank','instructions','title')}
    s.flush()
