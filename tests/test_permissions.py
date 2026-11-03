from dataclasses import replace

import pytest
from conftest import actor
from sqlalchemy import select

from database import put_setting
from models import AuditLog, RoleName, UserRole
from permissions import DomainError, allowed, assign_role, require
from permissions import Permission as P
from services.user_service import identify, register


def test_env_super_admin_and_revocation(env):
    with env.db.transaction() as s:
        admin = actor(s, env, "super")
        assert allowed(s, env.cfg, admin, P.ROLES)
        s.add(UserRole(user_id=admin.id, role=RoleName.SUPER_ADMIN))
        s.flush()
        assert not allowed(
            s, replace(env.cfg, super_admin_ids=frozenset()), admin, P.ROLES
        )


def test_unauthorized_admin_and_financial_isolation(env):
    with env.db.transaction() as s:
        with pytest.raises(DomainError):
            require(s, env.cfg, actor(s, env), P.ADMIN)
        assert not allowed(s, env.cfg, actor(s, env, "chef"), P.PAYMENTS)
        assert not allowed(s, env.cfg, actor(s, env, "finance"), P.ROLES)
        assert not allowed(s, env.cfg, actor(s, env, "cafe"), P.FINANCE)


def test_role_assignment_revocation_and_audit(env):
    with env.db.transaction() as s:
        admin, student = actor(s, env, "super"), actor(s, env)
        assign_role(s, env.cfg, admin, student, RoleName.CHEF)
        s.flush()
        assert allowed(s, env.cfg, student, P.KITCHEN)
        assign_role(s, env.cfg, admin, student, RoleName.CHEF, False)
        s.flush()
        assert not allowed(s, env.cfg, student, P.KITCHEN)
        assert s.scalar(select(AuditLog).where(AuditLog.action == "role_revoked"))
        for issuer, role in (
            (actor(s, env, "finance"), RoleName.CHEF),
            (admin, RoleName.SUPER_ADMIN),
        ):
            with pytest.raises(DomainError):
                assign_role(s, env.cfg, issuer, student, role)


def test_registration_duplicates_and_approval(env):
    with env.db.transaction() as s:
        put_setting(s, "registration_approval", True)
        user = identify(s, 999, 999)
        data = {
            "first_name": "علی",
            "last_name": "احمدی",
            "identity_number": "9001",
            "phone": "۰۹۱۲۹۹۹۹۹۹۹",
            "gender": "UNDISCLOSED",
            "category": "STAFF",
        }
        register(s, env.cfg, user, data)
        assert user.registered and not user.approved and user.phone == "09129999999"
        other = actor(s, env, "other")
        with pytest.raises(DomainError):
            register(s, env.cfg, other, data)
        data["identity_number"] = "9002"
        with pytest.raises(DomainError):
            register(s, env.cfg, other, data)
        put_setting(s, "allow_undisclosed_gender", False)
        s.flush()
        with pytest.raises(DomainError):
            register(s, env.cfg, user, data)


def test_blocked_admin_denied(env):
    with env.db.transaction() as s:
        admin = actor(s, env, "super")
        admin.blocked = True
        with pytest.raises(DomainError):
            require(s, env.cfg, admin, P.USERS)
