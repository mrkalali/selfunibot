"""Authorization always uses the sender from a trusted API update."""

import logging
from enum import StrEnum

from sqlalchemy import select

from models import AuditLog, Role, RoleName, UserRole


class DomainError(Exception):
    """A safe Persian message that may be displayed to the user."""


class Permission(StrEnum):
    ADMIN = "ADMIN"
    ROLES = "ROLES"
    USERS = "USERS"
    USERS_EDIT = "users.edit"
    GROUPS = "GROUPS"
    MENU = "MENU"
    RESERVATIONS = "RESERVATIONS"
    KITCHEN = "KITCHEN"
    GENDER = "GENDER"
    PAYMENTS = "PAYMENTS"
    CARDS = "CARDS"
    FINANCE = "FINANCE"
    TICKETS = "TICKETS"
    CONTACT = "CONTACT"
    BROADCAST = "BROADCAST"
    SETTINGS = "SETTINGS"
    AUDIT = "AUDIT"
    VERIFY_COLLECTION = "VERIFY_COLLECTION"
    SELF_SERVICE = "SELF_SERVICE"


ADMIN_ROLES = {RoleName.GENERAL_MANAGER, RoleName.CAFETERIA_MANAGER, RoleName.FINANCIAL_MANAGER, RoleName.CHEF}
CATEGORIES = {RoleName.STUDENT, RoleName.STAFF, RoleName.FACULTY, RoleName.OTHER}
ROLE_PERMISSIONS = {
    RoleName.SUPER_ADMIN: set(Permission),
    RoleName.GENERAL_MANAGER: set(Permission),
    RoleName.CAFETERIA_MANAGER: {
        Permission.ADMIN,
        Permission.MENU,
        Permission.RESERVATIONS,
        Permission.KITCHEN,
        Permission.GENDER,
        Permission.TICKETS,
        Permission.CONTACT,
        Permission.VERIFY_COLLECTION,
        Permission.SELF_SERVICE,
    },
    RoleName.FINANCIAL_MANAGER: {
        Permission.ADMIN,
        Permission.PAYMENTS,
        Permission.CARDS,
        Permission.FINANCE,
        Permission.TICKETS,
        Permission.CONTACT,
        Permission.SELF_SERVICE,
    },
    RoleName.CHEF: {
        Permission.ADMIN,
        Permission.KITCHEN,
        Permission.GENDER,
        Permission.TICKETS,
        Permission.CONTACT,
        Permission.SELF_SERVICE,
    },
    **{role: {Permission.SELF_SERVICE} for role in CATEGORIES},
}


def effective_roles(session, config, user):
    if user.blocked:
        return set()
    roles = set(session.scalars(select(UserRole.role).join(Role).where(UserRole.user_id == user.id, Role.active))) - CATEGORIES
    # A database row can never grant SUPER_ADMIN. Removing an ID from env revokes it.
    roles.discard(RoleName.SUPER_ADMIN)
    if user.bale_id in config.super_admin_ids:
        roles.add(RoleName.SUPER_ADMIN)
    return roles


def allowed(session, config, user, permission):
    roles = effective_roles(session, config, user)
    if roles & {RoleName.SUPER_ADMIN, RoleName.GENERAL_MANAGER}:
        return True
    if permission in {Permission.ROLES, Permission.GROUPS, Permission.SETTINGS, Permission.BROADCAST}:
        return False
    if permission == Permission.SELF_SERVICE:
        return user.registered and not user.blocked
    permissions = {p for r in roles for p in session.get(Role, r).permissions}
    return bool(permissions) if permission == Permission.ADMIN else permission in permissions


def require(session, config, user, permission):
    if not allowed(session, config, user, permission):
        raise DomainError("⛔ اجازه دسترسی به این بخش را ندارید.")


def require_registered(user):
    if user.blocked:
        raise DomainError("حساب شما غیرفعال است. با پشتیبانی دانشگاه تماس بگیرید.")
    if not user.registered:
        raise DomainError("ابتدا ثبت‌نام خود را تکمیل کنید.")
    if not user.approved:
        raise DomainError("ثبت‌نام شما در انتظار تأیید مدیر است.")


def audit(session, actor, action, target):
    session.add(
        AuditLog(
            actor_id=actor.id if actor else None, action=action, target=str(target)
        )
    )
    logging.getLogger("audit").info(
        "action=%s actor=%s target=%s", action, actor.id if actor else None, target
    )


def assign_role(session, config, actor, target, role, grant=True):
    require(session, config, actor, Permission.ROLES)
    defined = session.get(Role, role)
    if not defined or not defined.active or role in CATEGORIES or role == RoleName.SUPER_ADMIN:
        raise DomainError(
            "مدیر اصلی فقط از تنظیمات امن سرور تعیین می‌شود؛ نقش انتخاب‌شده مجاز نیست."
        )
    row = session.get(UserRole, (target.id, role))
    if grant and not row:
        session.add(UserRole(user_id=target.id, role=role))
    elif not grant and row:
        session.delete(row)
    audit(
        session,
        actor,
        "role_granted" if grant else "role_revoked",
        f"{target.id}:{role}",
    )


DELEGABLE = set(Permission) - {Permission.ROLES, Permission.GROUPS, Permission.SETTINGS, Permission.BROADCAST, Permission.ADMIN, Permission.SELF_SERVICE}


def save_role(session, config, actor, title, role_id=None, active=True, permissions=()):
    require(session, config, actor, Permission.ROLES)
    from services.common import clean
    import secrets
    if not set(permissions) <= DELEGABLE:
        raise DomainError("این مجوز مخصوص مدیر اصلی است.")
    if role_id in {RoleName.SUPER_ADMIN, RoleName.GENERAL_MANAGER} or role_id in CATEGORIES:
        raise DomainError("این نقش از این بخش قابل تغییر نیست.")
    role = session.get(Role, role_id) if role_id else Role(name='R' + secrets.token_hex(6))
    if role is None:
        raise DomainError("نقش پیدا نشد.")
    role.title, role.active, role.permissions = clean(title, 80, 2), active, sorted(permissions)
    session.add(role)
    audit(session, actor, 'role_updated', role.name)
    return role
