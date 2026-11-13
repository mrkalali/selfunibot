"""Normalized schema. UTC-aware datetimes round-trip through SQLite."""

from datetime import UTC, date, datetime
from enum import StrEnum

from sqlalchemy import (
    JSON,
    BigInteger,
    CheckConstraint,
    Date,
    DateTime,
    Enum,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column
from sqlalchemy.types import TypeDecorator


_clock = lambda: datetime.now(UTC)


def utcnow():
    """Shared injectable clock; ORM defaults and handlers use the same instant."""
    return _clock()


class UTCDateTime(TypeDecorator):
    impl = DateTime
    cache_ok = True

    def process_bind_param(self, value, dialect):
        if value is None:
            return None
        if value.tzinfo is None:
            raise ValueError("UTC-aware datetime required")
        return value.astimezone(UTC).replace(tzinfo=None)

    def process_result_value(self, value, dialect):
        return value.replace(tzinfo=UTC) if value is not None else None


class RoleName(StrEnum):
    SUPER_ADMIN = "SUPER_ADMIN"
    GENERAL_MANAGER = "GENERAL_MANAGER"
    CAFETERIA_MANAGER = "CAFETERIA_MANAGER"
    FINANCIAL_MANAGER = "FINANCIAL_MANAGER"
    CHEF = "CHEF"
    STUDENT = "STUDENT"
    STAFF = "STAFF"
    FACULTY = "FACULTY"
    OTHER = "OTHER"


class Gender(StrEnum):
    MALE = "MALE"
    FEMALE = "FEMALE"
    UNDISCLOSED = "UNDISCLOSED"


class Meal(StrEnum):
    BREAKFAST = "BREAKFAST"
    LUNCH = "LUNCH"
    DINNER = "DINNER"


class ReservationStatus(StrEnum):
    PENDING_PAYMENT = "PENDING_PAYMENT"
    PAYMENT_REVIEW = "PAYMENT_REVIEW"
    CONFIRMED = "CONFIRMED"
    CANCELLED = "CANCELLED"
    EXPIRED = "EXPIRED"
    COLLECTED = "COLLECTED"


class PaymentStatus(StrEnum):
    PENDING = "PENDING"
    SUBMITTED = "SUBMITTED"
    APPROVED = "APPROVED"
    REJECTED = "REJECTED"
    CORRECTION_REQUESTED = "CORRECTION_REQUESTED"
    CANCELLED = "CANCELLED"


class TicketStatus(StrEnum):
    OPEN = "OPEN"
    IN_PROGRESS = "IN_PROGRESS"
    ANSWERED = "ANSWERED"
    CLOSED = "CLOSED"


def enum_type(cls):
    return Enum(cls, native_enum=False, create_constraint=True)


class Base(DeclarativeBase):
    pass


class User(Base):
    __tablename__ = "users"
    id: Mapped[int] = mapped_column(primary_key=True)
    bale_id: Mapped[int] = mapped_column(BigInteger, unique=True)
    chat_id: Mapped[int | None] = mapped_column(BigInteger)
    first_name: Mapped[str] = mapped_column(String(80), default="")
    last_name: Mapped[str] = mapped_column(String(80), default="")
    identity_number: Mapped[str | None] = mapped_column(String(32), unique=True)
    phone: Mapped[str | None] = mapped_column(String(16), unique=True)
    gender: Mapped[Gender | None] = mapped_column(enum_type(Gender))
    category: Mapped[RoleName | None] = mapped_column(enum_type(RoleName))
    group_id: Mapped[int | None] = mapped_column(ForeignKey("reservation_groups.id"))
    registered: Mapped[bool] = mapped_column(default=False)
    approved: Mapped[bool] = mapped_column(default=False)
    blocked: Mapped[bool] = mapped_column(default=False)
    rejected: Mapped[bool] = mapped_column(default=False, server_default="0")
    registration_token: Mapped[str | None] = mapped_column(String(32))
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    __table_args__ = (
        CheckConstraint(
            "category IS NULL OR category IN ('STUDENT','STAFF','FACULTY','OTHER')"
        ),
    )

    @property
    def registration_status(self):
        if self.blocked:
            return 'INACTIVE'
        if not self.registered:
            return 'UNREGISTERED'
        if self.rejected:
            return 'REJECTED'
        return 'ACTIVE' if self.approved else 'PENDING'


class Role(Base):
    __tablename__ = "roles"
    name: Mapped[str] = mapped_column(String(40), primary_key=True)
    title: Mapped[str] = mapped_column(String(80), default="")
    active: Mapped[bool] = mapped_column(default=True)
    permissions: Mapped[list] = mapped_column(JSON, default=list)


class UserRole(Base):
    __tablename__ = "user_roles"
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), primary_key=True)
    role: Mapped[RoleName] = mapped_column(ForeignKey("roles.name"), primary_key=True)


class Food(Base):
    __tablename__ = "foods"
    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(120), unique=True)
    price: Mapped[int] = mapped_column(Integer)
    active: Mapped[bool] = mapped_column(default=True)
    __table_args__ = (CheckConstraint("price >= 0"),)


class ReservationGroup(Base):
    __tablename__ = "reservation_groups"
    id: Mapped[int] = mapped_column(primary_key=True)
    code: Mapped[str] = mapped_column(String(40), unique=True)
    name: Mapped[str] = mapped_column(String(80), unique=True)
    active: Mapped[bool] = mapped_column(default=True)
    can_reserve: Mapped[bool] = mapped_column(default=True)
    daily_quota: Mapped[int] = mapped_column(default=3)
    allowed_meals: Mapped[list] = mapped_column(JSON, default=lambda: list(Meal))
    __table_args__ = (CheckConstraint("daily_quota >= 0"),)


class FoodPrice(Base):
    __tablename__ = "food_prices"
    food_id: Mapped[int] = mapped_column(ForeignKey("foods.id"), primary_key=True)
    group_id: Mapped[int] = mapped_column(ForeignKey("reservation_groups.id"), primary_key=True)
    amount: Mapped[int] = mapped_column(Integer)
    __table_args__ = (CheckConstraint("amount >= 0"),)


class MealMenu(Base):
    __tablename__ = "meal_menus"
    id: Mapped[int] = mapped_column(primary_key=True)
    food_id: Mapped[int] = mapped_column(ForeignKey("foods.id"))
    meal_date: Mapped[date] = mapped_column(Date, index=True)
    meal: Mapped[Meal] = mapped_column(enum_type(Meal))
    price: Mapped[int] = mapped_column(Integer)
    capacity: Mapped[int] = mapped_column(Integer)
    reserved_count: Mapped[int] = mapped_column(default=0)
    reserve_until: Mapped[datetime] = mapped_column(UTCDateTime)
    cancel_until: Mapped[datetime] = mapped_column(UTCDateTime)
    collection_start: Mapped[datetime] = mapped_column(UTCDateTime)
    collection_end: Mapped[datetime] = mapped_column(UTCDateTime)
    active: Mapped[bool] = mapped_column(default=True)
    __table_args__ = (
        UniqueConstraint("food_id", "meal_date", "meal"),
        CheckConstraint("price >= 0 AND capacity >= 0"),
        CheckConstraint("reserved_count >= 0 AND reserved_count <= capacity"),
        CheckConstraint(
            "reserve_until <= collection_start AND cancel_until <= collection_start"
        ),
        CheckConstraint("collection_start < collection_end"),
    )


class Reservation(Base):
    __tablename__ = "reservations"
    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    menu_id: Mapped[int] = mapped_column(ForeignKey("meal_menus.id"), index=True)
    status: Mapped[ReservationStatus] = mapped_column(
        enum_type(ReservationStatus), index=True
    )
    # NULL after release; SQLite UNIQUE permits multiple NULLs.
    active_slot: Mapped[str | None] = mapped_column(String(100), unique=True)
    amount: Mapped[int] = mapped_column(Integer)
    gender: Mapped[Gender] = mapped_column(enum_type(Gender))
    category: Mapped[RoleName] = mapped_column(enum_type(RoleName))
    group_id: Mapped[int | None] = mapped_column(ForeignKey("reservation_groups.id"))
    group_name: Mapped[str] = mapped_column(String(80), default="")
    food_name: Mapped[str] = mapped_column(String(120), default="")
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    hold_expires_at: Mapped[datetime | None] = mapped_column(UTCDateTime, index=True)
    collected_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    staff_verified_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    staff_verified_by: Mapped[int | None] = mapped_column(ForeignKey("users.id"))
    __table_args__ = (CheckConstraint("amount >= 0"),)


class PaymentCard(Base):
    __tablename__ = "payment_cards"
    id: Mapped[int] = mapped_column(primary_key=True)
    number: Mapped[str] = mapped_column(String(16))
    holder: Mapped[str] = mapped_column(String(120))
    bank: Mapped[str] = mapped_column(String(80))
    title: Mapped[str] = mapped_column(String(80), default="کارت سلف")
    instructions: Mapped[str] = mapped_column(String(800))
    active: Mapped[bool] = mapped_column(default=True)
    # Immutable card versions preserve the destination shown for old payments.
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)


class Payment(Base):
    __tablename__ = "payments"
    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    reservation_id: Mapped[int] = mapped_column(
        ForeignKey("reservations.id"), index=True
    )
    card_id: Mapped[int] = mapped_column(ForeignKey("payment_cards.id"))
    card_snapshot: Mapped[dict | None] = mapped_column(JSON)
    expected_amount: Mapped[int] = mapped_column(Integer)
    status: Mapped[PaymentStatus] = mapped_column(enum_type(PaymentStatus))
    receipt_file_id: Mapped[str | None] = mapped_column(String(512))
    receipt_hash: Mapped[str | None] = mapped_column(String(64), index=True)
    tracking_number: Mapped[str | None] = mapped_column(String(64), index=True)
    submitted_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    reviewed_by: Mapped[int | None] = mapped_column(ForeignKey("users.id"))
    reviewed_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    rejection_reason: Mapped[str | None] = mapped_column(String(800))
    needs_refund: Mapped[bool] = mapped_column(default=False)
    refunded_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    refunded_by: Mapped[int | None] = mapped_column(ForeignKey("users.id"))
    __table_args__ = (
        Index("ix_payment_queue", "status", "submitted_at", "id"),
        CheckConstraint("expected_amount > 0"),
    )


class Receipt(Base):
    """Receipt details; financial facts remain on Payment after evidence removal."""
    __tablename__ = "receipts"
    payment_id: Mapped[int] = mapped_column(ForeignKey("payments.id"), primary_key=True)
    kind: Mapped[str] = mapped_column(String(16))
    file_name: Mapped[str | None] = mapped_column(String(255))
    mime_type: Mapped[str | None] = mapped_column(String(80))
    file_size: Mapped[int | None] = mapped_column(BigInteger)
    paid_amount: Mapped[int | None] = mapped_column(Integer)
    paid_on: Mapped[date | None] = mapped_column(Date)
    description: Mapped[str | None] = mapped_column(String(800))
    analysis: Mapped[dict | None] = mapped_column(JSON)
    deleted_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    deleted_by: Mapped[int | None] = mapped_column(ForeignKey("users.id"))
    __table_args__ = (
        CheckConstraint("kind IN ('photo','document','text')"),
        CheckConstraint("file_size IS NULL OR file_size >= 0"),
        CheckConstraint("paid_amount IS NULL OR paid_amount > 0"),
    )


class ReservationArchive(Base):
    __tablename__ = "reservation_archives"
    reservation_id: Mapped[int] = mapped_column(ForeignKey("reservations.id"), primary_key=True)
    archived_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    archived_by: Mapped[int] = mapped_column(ForeignKey("users.id"))


class Ticket(Base):
    __tablename__ = "tickets"
    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    sender_id: Mapped[int] = mapped_column(ForeignKey("users.id"))
    department: Mapped[RoleName] = mapped_column(ForeignKey("roles.name"), index=True)
    subject: Mapped[str] = mapped_column(String(150))
    status: Mapped[TicketStatus] = mapped_column(
        enum_type(TicketStatus), default=TicketStatus.OPEN
    )
    priority: Mapped[str] = mapped_column(String(12), default="NORMAL")
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    __table_args__ = (CheckConstraint("priority IN ('NORMAL','HIGH')"),)


class TicketMessage(Base):
    __tablename__ = "ticket_messages"
    id: Mapped[int] = mapped_column(primary_key=True)
    ticket_id: Mapped[int] = mapped_column(ForeignKey("tickets.id"), index=True)
    sender_id: Mapped[int] = mapped_column(ForeignKey("users.id"))
    body: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)


class Setting(Base):
    __tablename__ = "settings"
    key: Mapped[str] = mapped_column(String(80), primary_key=True)
    value: Mapped[dict] = mapped_column(JSON)


class AuditLog(Base):
    __tablename__ = "audit_logs"
    id: Mapped[int] = mapped_column(primary_key=True)
    actor_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"))
    action: Mapped[str] = mapped_column(String(80))
    target: Mapped[str] = mapped_column(String(100))
    created_at: Mapped[datetime] = mapped_column(
        UTCDateTime, default=utcnow, index=True
    )


class Conversation(Base):
    __tablename__ = "conversations"
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), primary_key=True)
    flow: Mapped[str] = mapped_column(String(40))
    data: Mapped[dict] = mapped_column(JSON)
    expires_at: Mapped[datetime] = mapped_column(UTCDateTime)


class Navigation(Base):
    """One durable UI per user; independent notifications never replace it."""

    __tablename__ = "navigation"
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), primary_key=True)
    message_id: Mapped[int | None] = mapped_column()
    view: Mapped[dict] = mapped_column(JSON, default=dict)
    history: Mapped[list] = mapped_column(JSON, default=list)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)


class ProcessedCallback(Base):
    __tablename__ = "processed_callbacks"
    callback_id: Mapped[str] = mapped_column(String(256), primary_key=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)


class Outbox(Base):
    """Committed notifications survive restarts and network outages."""

    __tablename__ = "outbox"
    id: Mapped[int] = mapped_column(primary_key=True)
    method: Mapped[str] = mapped_column(String(40))
    payload: Mapped[dict] = mapped_column(JSON)
    attempts: Mapped[int] = mapped_column(default=0)
    available_at: Mapped[datetime] = mapped_column(
        UTCDateTime, default=utcnow, index=True
    )
    sent_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    failed: Mapped[bool] = mapped_column(default=False)
    # Re-check the initiating admin's permission before delivering private data.
    actor_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"))
    permission: Mapped[str | None] = mapped_column(String(40))
    ticket_id: Mapped[int | None] = mapped_column(ForeignKey("tickets.id"))
