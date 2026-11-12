from sqlalchemy import select

from database import enqueue
from models import AuditLog, Role, RoleName, Ticket, TicketMessage, User, utcnow
from models import TicketStatus as TS
from permissions import (
    ADMIN_ROLES,
    DomainError,
    Permission,
    audit,
    effective_roles,
    require,
    allowed, require_registered,
)
from services.common import clean

DEPARTMENTS = {*ADMIN_ROLES, RoleName.SUPER_ADMIN}


def departments(session, config, actor):
    roles = effective_roles(session, config, actor)
    available = {r.name for r in session.scalars(select(Role).where(Role.active)) if Permission.TICKETS in r.permissions} | {RoleName.SUPER_ADMIN}
    # Principal administrators retain access to closed history of archived roles.
    return set(session.scalars(select(Role.name))) if roles & {RoleName.SUPER_ADMIN, RoleName.GENERAL_MANAGER} else roles & available


def accessible(session, config, actor, ticket_id):
    if actor.registered and not actor.approved and not allowed(session, config, actor, Permission.ADMIN):
        require_registered(actor)
    ticket = session.get(Ticket, ticket_id)
    if (
        actor.blocked
        or ticket is None
        or (
            ticket.user_id != actor.id
            and ticket.department not in departments(session, config, actor)
        )
    ):
        raise DomainError("تیکت پیدا نشد یا اجازه دسترسی به آن را ندارید.")
    return ticket


def notify(session, config, ticket, actor):
    # Notification contains no private conversation text.
    recipients = {ticket.user_id}
    session.flush()
    last_message = session.scalar(select(TicketMessage.id).where(TicketMessage.ticket_id==ticket.id).order_by(TicketMessage.id.desc()).limit(1))
    last_status = session.scalar(select(AuditLog.id).where(AuditLog.target==str(ticket.id),
        AuditLog.action.in_(['ticket_closed','ticket_open','ticket_in_progress'])).order_by(AuditLog.id.desc()).limit(1))
    for user in session.scalars(
        select(User).where(User.chat_id.is_not(None), User.blocked.is_(False))
    ):
        if ticket.department in departments(session, config, user):
            recipients.add(user.id)
    for user_id in recipients - {actor.id}:
        user = session.get(User, user_id)
        if user.blocked:
            continue
        enqueue(
            session,
            user.chat_id,
            f"🔔 پیام یا تغییر جدید در تیکت {ticket.id}\nبرای مشاهدهٔ مکاتبه، دکمهٔ زیر را بزنید.",
            actor_id=user.id, ticket_id=ticket.id, open_action=f'ticket:{ticket.id}:0',
            dedupe=f'ticket:{ticket.id}:{last_message}:{last_status}:{ticket.status}',
        )


def create_ticket(
    session,
    config,
    actor,
    department,
    subject,
    body,
    priority="NORMAL",
    recipient_id=None,
):
    if actor.blocked:
        raise DomainError("حساب شما غیرفعال است.")
    if actor.registered and not actor.approved and not allowed(session, config, actor, Permission.ADMIN):
        require_registered(actor)
    dept = session.get(Role,department)
    if not dept or not dept.active or (department != RoleName.SUPER_ADMIN and Permission.TICKETS not in dept.permissions) or priority not in {"NORMAL", "HIGH"}:
        raise DomainError("بخش مقصد یا اولویت مجاز نیست.")
    target = actor
    if recipient_id is not None:
        require(session, config, actor, Permission.CONTACT)
        if department not in departments(session, config, actor):
            raise DomainError("اجازه مکاتبه از طرف این بخش را ندارید.")
        target = session.get(User, recipient_id)
        if not target or not target.chat_id:
            raise DomainError("کاربر باید ابتدا ربات را شروع کرده باشد.")
    ticket = Ticket(
        user_id=target.id,
        sender_id=actor.id,
        department=department,
        subject=clean(subject, 150, 3),
        priority=priority,
    )
    session.add(ticket)
    session.flush()
    session.add(
        TicketMessage(
            ticket_id=ticket.id, sender_id=actor.id, body=clean(body, 2000, 3)
        )
    )
    if target.id != actor.id:
        audit(session, actor, "ticket_created_for_user", ticket.id)
    notify(session, config, ticket, actor)
    return ticket


def list_tickets(session, config, actor, assigned=False, offset=0):
    if actor.blocked:
        raise DomainError("حساب شما غیرفعال است.")
    condition = Ticket.user_id == actor.id
    if assigned:
        require(session, config, actor, Permission.TICKETS)
        condition = Ticket.department.in_(departments(session, config, actor))
    return session.scalars(
        select(Ticket)
        .where(condition)
        .order_by(Ticket.updated_at.desc(), Ticket.id.desc())
        .offset(offset)
        .limit(11)
    ).all()


def reply(session, config, actor, ticket_id, body):
    ticket = accessible(session, config, actor, ticket_id)
    if ticket.status == TS.CLOSED:
        raise DomainError("برای پاسخ ابتدا تیکت را بازگشایی کنید.")
    session.add(
        TicketMessage(ticket_id=ticket.id, sender_id=actor.id, body=clean(body, 2000))
    )
    ticket.updated_at = utcnow()
    ticket.status = TS.OPEN if actor.id == ticket.user_id else TS.ANSWERED
    notify(session, config, ticket, actor)
    return ticket


def set_status(session, config, actor, ticket_id, status):
    ticket = accessible(session, config, actor, ticket_id)
    if status not in {TS.CLOSED, TS.OPEN, TS.IN_PROGRESS}:
        raise DomainError("وضعیت مجاز نیست.")
    if status == TS.IN_PROGRESS and ticket.department not in departments(
        session, config, actor
    ):
        raise DomainError("فقط مسئول بخش می‌تواند تیکت را در حال پیگیری قرار دهد.")
    if status == TS.OPEN and ticket.status != TS.CLOSED:
        raise DomainError("این تیکت بسته نیست.")
    if status == ticket.status:
        raise DomainError("این وضعیت قبلاً ثبت شده است.")
    ticket.status, ticket.updated_at = status, utcnow()
    audit(session, actor, "ticket_" + status.lower(), ticket.id)
    notify(session, config, ticket, actor)
