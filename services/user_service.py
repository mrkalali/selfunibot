import logging
import secrets

from sqlalchemy import delete, func, or_, select
from sqlalchemy.exc import IntegrityError

from database import enqueue, get_setting, put_setting
from models import (Base, Gender, RoleName, User, ReservationGroup, UserRole, Role,
                    AuditLog, Conversation, Navigation, Outbox, Setting)
from permissions import CATEGORIES, DomainError, Permission, audit, require, allowed
from services.common import clean, identity, phone

STATUS_LABELS = {'UNREGISTERED':'ثبت‌نام تکمیل نشده', 'PENDING':'در انتظار تأیید',
                 'ACTIVE':'فعال', 'REJECTED':'درخواست رد شده؛ قابل اصلاح', 'INACTIVE':'غیرفعال'}
RESET_KEY = 'legacy_registration_reset_v151'


def profile_name(value):
    value = clean(value if isinstance(value, str) else '', 80, 2)
    if (value.casefold() in {'نام', 'نام خانوادگی', 'خانوادگی', 'کاربر', 'ناشناس', 'تست',
                             'test', 'unknown', 'none', 'null', 'user', 'firstname', 'lastname'}
            or sum(c.isalpha() for c in value) < 2
            or any(not (c.isalpha() or c in " \u200c-'’") for c in value)):
        raise DomainError('نام و نام خانوادگی واقعی را با حروف وارد کنید؛ مقدار خالی یا نمونه پذیرفته نیست.')
    return value


def validated_profile(data):
    try:
        result = {key: profile_name(data[key]) for key in ('first_name', 'last_name')}
        result.update(identity_number=identity(data['identity_number']), phone=phone(data['phone']),
                      category=str(data['category']), gender=Gender(data['gender']))
    except (KeyError, TypeError, AttributeError, ValueError):
        raise DomainError('همهٔ مشخصات الزامی را کامل و معتبر وارد کنید.') from None
    if (not any(c.isalnum() for c in result['identity_number'])
            or result['identity_number'] in {'TEST', 'UNKNOWN', 'NONE', 'NULL'}):
        raise DomainError('شماره دانشجویی یا پرسنلی معتبر وارد کنید.')
    return result


def profile_complete(user):
    try:
        validated_profile({key:getattr(user, key) for key in PROFILE_FIELDS})
        return bool(user.group_id and user.category)
    except DomainError:
        return False


def application_stamp(user):
    from services.storage_service import fingerprint
    return fingerprint((user.id, user.bale_id, user.registration_token, user.registration_status,
                        [str(getattr(user, key)) for key in PROFILE_FIELDS], user.group_id))


def preserve_id_sequence(session):
    # SQLite may reuse the highest deleted INTEGER PRIMARY KEY. Keep audit targets
    # and outstanding user callbacks from ever resolving to a different account.
    row = session.get(Setting, 'user_id_sequence')
    last = max(int(row.value) if row else 0, session.scalar(select(func.max(User.id))) or 0)
    put_setting(session, 'user_id_sequence', last)
    return last


def identify(session, bale_id, chat_id):
    user = session.scalar(select(User).where(User.bale_id == bale_id))
    if user is None:
        next_id = preserve_id_sequence(session) + 1
        put_setting(session, 'user_id_sequence', next_id)
        user = User(id=next_id, bale_id=bale_id, chat_id=chat_id)
        session.add(user)
        session.flush()
    else:
        user.chat_id = chat_id
    return user


def register(session, config, user, data):
    if user.registered and not user.rejected:
        raise DomainError('ثبت‌نام شما قبلاً تکمیل شده است؛ اصلاح مشخصات فقط توسط مدیر مجاز انجام می‌شود.')
    connection = session.connection()
    connection.info['profile_edit'] = True
    try:
        _write_profile(session, config, user, data)
        user.registered, user.approved, user.rejected = True, False, False
        user.registration_token = secrets.token_hex(16)
        session.flush()
    finally:
        connection.info['profile_edit'] = False
    for admin in session.scalars(select(User).where(User.blocked.is_(False), User.chat_id.is_not(None))):
        if allowed(session, config, admin, Permission.USERS):
            enqueue(session, admin.chat_id, '👥 ثبت‌نام جدید در انتظار تأیید است.',
                    actor_id=admin.id, permission=Permission.USERS, open_action='pendingusers:0',
                    dedupe=f'registration:{user.id}:{user.registration_token}')


def _write_profile(session, config, user, data):
    if user.blocked:
        raise DomainError("حساب شما غیرفعال است.")
    data = validated_profile(data)
    group = session.scalar(select(ReservationGroup).where(ReservationGroup.code == data['category']))
    gender = Gender(data['gender'])
    if not group or not group.active:
        raise DomainError("گروه کاربری مجاز نیست.")
    if gender == Gender.UNDISCLOSED and not get_setting(
        session, config, "allow_undisclosed_gender"
    ):
        raise DomainError("طبق سیاست فعلی دانشگاه، انتخاب جنسیت الزامی است.")
    ident, mobile = identity(data["identity_number"]), phone(data["phone"])
    duplicate = session.scalar(
        select(User.id).where(
            User.id != user.id, or_(User.identity_number == ident, User.phone == mobile)
        )
    )
    if duplicate:
        raise DomainError(
            "این شماره دانشجویی، پرسنلی یا همراه قبلاً ثبت شده است؛ با پشتیبانی تماس بگیرید."
        )
    for field in ("first_name", "last_name"):
        setattr(user, field, data[field])
    user.identity_number, user.phone = ident, mobile
    user.category = RoleName(group.code) if group.code in CATEGORIES else RoleName.OTHER
    user.group_id, user.gender = group.id, gender


PROFILE_FIELDS = {'first_name': 'نام', 'last_name': 'نام خانوادگی', 'identity_number': 'شماره دانشگاهی',
                  'phone': 'همراه', 'gender': 'جنسیت', 'category': 'گروه رزروکننده'}


def edit_profile(session, config, actor, target, field, value):
    require(session, config, actor, Permission.USERS_EDIT)
    if field not in PROFILE_FIELDS or not target.registered:
        raise DomainError('فیلد یا کاربر قابل ویرایش نیست.')
    group = session.get(ReservationGroup, target.group_id)
    if not group:
        raise DomainError('پروفایل قدیمی ناقص است؛ ابتدا ثبت‌نام کاربر را بازنشانی کنید.')
    data = {k: getattr(target, k) for k in PROFILE_FIELDS}
    data['category'] = group.code
    data[field] = value
    connection = session.connection()
    connection.info['profile_edit'] = True
    try:
        _write_profile(session, config, target, data)
        session.flush()
    finally:
        connection.info['profile_edit'] = False
    audit(session, actor, 'profile_edited', f'{target.id}:{field}')
    enqueue(session, target.chat_id, f'مشخصات شما توسط مدیر اصلاح شد: {PROFILE_FIELDS[field]}')


def manage_user(session, config, actor, target, action, expected=None):
    require(session, config, actor, Permission.USERS)
    if expected is not None and expected != application_stamp(target):
        raise DomainError('درخواست یا مشخصات تغییر کرده است؛ دوباره بررسی و تأیید کنید.')
    if action not in {"approve", "reject", "block", "unblock"}:
        raise DomainError("عملیات نامعتبر است.")
    if target.bale_id in config.super_admin_ids and action in {'block', 'reject'}:
        raise DomainError("ادمین اصلیِ سرور فقط از تنظیمات امن سرور قابل تغییر است؛ آخرین ادمین باید فعال بماند.")
    if target.id == actor.id and action in {'block', 'reject'}:
        raise DomainError('برای جلوگیری از قطع دسترسی، حساب خود را غیرفعال نکنید.')
    if action in {'approve', 'reject'}:
        if target.registration_status != 'PENDING' or not profile_complete(target):
            raise DomainError('این درخواست دیگر در انتظار تأیید نیست؛ فهرست را تازه کنید.')
        target.approved = action == 'approve'
        target.rejected = action == 'reject'
    else:
        target.blocked = action == "block"
    audit(session, actor, "user_" + action, target.id)
    enqueue(
        session,
        target.chat_id,
        {
            "approve": "✅ پروفایل شما تأیید و فعال شد. اکنون می‌توانید از خدمات ربات استفاده کنید.",
            "reject": "❌ درخواست ثبت‌نام شما رد شد. برای اصلاح مشخصات و ارسال دوباره، /start را بزنید؛ حساب شما مسدود نشده است.",
            "block": "حساب شما توسط مدیریت غیرفعال شد.",
            "unblock": "حساب شما دوباره فعال شد.",
        }[action],
    )
    invalidate_session(session, target)


def history_counts(session, user_id):
    """Check every real FK, including reviewers/senders, not just account owners."""
    counts = {}
    for table in Base.metadata.sorted_tables:
        if table.name in {'user_roles', 'conversations', 'navigation', 'outbox'}:
            continue
        refs = [fk.parent == user_id for fk in table.foreign_keys if fk.target_fullname == 'users.id']
        if refs:
            counts[table.name] = session.scalar(select(func.count()).select_from(table).where(or_(*refs)))
    # Audit targets are intentionally strings; preserve identity for these too.
    counts['audit_targets'] = session.scalar(select(func.count()).select_from(AuditLog).where(
        or_(AuditLog.action.like(r'user\_%', escape='\\'), AuditLog.action.in_(
            ('profile_edited', 'role_granted', 'role_revoked', 'registration_reset'))),
        or_(AuditLog.target == str(user_id), AuditLog.target.startswith(f'{user_id}:'))))
    return counts


def invalidate_session(session, target):
    state = session.get(Conversation, target.id)
    if state:
        if state.flow == 'register' and state.data.get('contact_keyboard'):
            enqueue(session, target.chat_id, 'فرم قبلی بسته شد؛ برای ادامه /start را بزنید.', {'remove_keyboard':True})
        session.delete(state)
    nav = session.get(Navigation, target.id)
    if nav:
        nav.view, nav.history = {}, []
    # Keep independent payment/ticket notifications; obsolete navigation cannot run.
    for job in session.scalars(select(Outbox).where(Outbox.actor_id == target.id,
            Outbox.method == 'navigation', Outbox.sent_at.is_(None))):
        job.failed = True


def user_removal_plan(session, config, actor, user_id):
    require(session, config, actor, Permission.USERS)
    from services.storage_service import fingerprint
    target = session.get(User, user_id)
    if not target:
        raise DomainError('کاربر پیدا نشد.')
    if target.id == actor.id or target.bale_id in config.super_admin_ids:
        raise DomainError('حساب خودتان و ادمین اصلیِ تنظیم‌شده در سرور از این بخش حذف نمی‌شوند.')
    roles = list(session.execute(select(Role.name, Role.title).join(UserRole).where(UserRole.user_id == user_id).order_by(Role.name)))
    if roles:
        require(session, config, actor, Permission.ROLES)
    counts = history_counts(session, user_id)
    stamp = fingerprint((application_stamp(target), [tuple(r) for r in roles], counts))
    return target, roles, counts, stamp


def remove_user(session, config, actor, user_id, expected):
    """Hard deletion is allowed only when no business/audit history refers to it."""
    from services.storage_service import backup_before_cleanup
    target, _, counts, stamp = user_removal_plan(session, config, actor, user_id)
    if stamp != expected:
        raise DomainError('اطلاعات یا سوابق کاربر تغییر کرده است؛ دوباره تأیید کنید.')
    if any(counts.values()):
        raise DomainError('حذف واقعی به دلیل سوابق وابسته مجاز نیست؛ «حذف ثبت‌نام با حفظ سوابق» را جداگانه تأیید کنید.')
    backup_before_cleanup(session)
    preserve_id_sequence(session)
    invalidate_session(session, target)
    session.flush()
    session.execute(delete(UserRole).where(UserRole.user_id == user_id))
    session.execute(delete(Navigation).where(Navigation.user_id == user_id))
    session.execute(delete(Setting).where(Setting.key == f'nav_tail:{user_id}'))
    for job in session.scalars(select(Outbox).where(Outbox.actor_id == user_id)):
        job.actor_id = None
        if not job.sent_at:
            job.failed = True
    bale_id = target.bale_id
    session.delete(target)
    session.flush()
    if session.scalar(select(User.id).where(User.bale_id == bale_id)) is not None:
        raise DomainError('حذف کاربر تأیید نشد؛ عملیات لغو شد.')
    audit(session, actor, 'user_deleted', f'{user_id}:bale:{bale_id}')


def reset_registration(session, actor, target, *, revoke_roles=False):
    """Delete registration access, retaining identity and every historical FK."""
    invalidate_session(session, target)
    if revoke_roles:
        for row in session.scalars(select(UserRole).where(UserRole.user_id == target.id)):
            audit(session, actor, 'role_revoked', f'{target.id}:{row.role}')
            session.delete(row)
    connection = session.connection()
    connection.info['profile_edit'] = True
    try:
        target.registered, target.approved, target.rejected = False, False, False
        target.registration_token = secrets.token_hex(16)
        session.flush()
    finally:
        connection.info['profile_edit'] = False
    audit(session, actor, 'registration_reset', target.id)
    enqueue(session, target.chat_id, 'ثبت‌نام قبلی لغو شد؛ سوابق شما محفوظ است. برای تکمیل فرم و تأیید مجدد /start را بزنید.')


def remove_registration(session, config, actor, user_id, expected):
    from services.storage_service import backup_before_cleanup
    target, _, counts, stamp = user_removal_plan(session, config, actor, user_id)
    if stamp != expected:
        raise DomainError('اطلاعات یا سوابق کاربر تغییر کرده است؛ دوباره تأیید کنید.')
    if not any(counts.values()) or target.blocked:
        raise DomainError('این مسیر برای حساب دارای سابقه و غیرمسدود است؛ وضعیت کاربر را بررسی کنید.')
    backup_before_cleanup(session)
    reset_registration(session, actor, target, revoke_roles=True)


def require_owner(session, config, actor):
    require(session, config, actor, Permission.USERS)
    if actor.bale_id not in config.super_admin_ids:
        raise DomainError('بازنشانی گروهی فقط با تأیید ادمین اصلیِ سرور مجاز است.')


def legacy_reset_plan(session, config, actor, scope):
    from services.storage_service import fingerprint
    require_owner(session, config, actor)
    if session.get(Setting, RESET_KEY):
        raise DomainError('بازنشانی یک‌باره قبلاً اجرا شده است؛ کاربران را جداگانه مدیریت کنید.')
    if scope not in {'legacy', 'all'}:
        raise DomainError('دامنهٔ بازنشانی معتبر نیست.')
    administrators = set(session.scalars(select(UserRole.user_id).where(UserRole.role.not_in(CATEGORIES))))
    targets, skipped, snapshots = [], [], []
    linked = 0
    for user in session.scalars(select(User).order_by(User.id)):
        if scope == 'legacy' and user.registration_token and profile_complete(user):
            continue
        protected = user.bale_id in config.super_admin_ids or user.id in administrators
        if protected or user.blocked:
            skipped.append(user.id)
        else:
            targets.append(user.id)
        counts = history_counts(session, user.id)
        linked += bool(any(counts.values())) and not (protected or user.blocked)
        snapshots.append((application_stamp(user), protected, counts))
    return {'ids':targets, 'skipped':skipped, 'linked':linked, 'fingerprint':fingerprint((scope, snapshots))}


def reset_legacy_users(session, config, actor, scope, expected):
    from services.storage_service import backup_before_cleanup
    plan = legacy_reset_plan(session, config, actor, scope)
    if plan['fingerprint'] != expected:
        raise DomainError('فهرست کاربران یا سوابق تغییر کرده است؛ پیش‌نمایش را دوباره باز کنید.')
    if not plan['ids']:
        raise DomainError('کاربر واجد شرایطی برای بازنشانی وجود ندارد.')
    backup_before_cleanup(session)
    reset, failed = [], []
    for user_id in plan['ids']:
        try:
            with session.begin_nested():
                reset_registration(session, actor, session.get(User, user_id))
            reset.append(user_id)
        except (DomainError, IntegrityError):
            logging.getLogger(__name__).warning('registration_reset_failed user=%s', user_id)
            failed.append(user_id)
    if reset:
        put_setting(session, RESET_KEY, {'reset':len(reset), 'skipped':len(plan['skipped']), 'failed':failed})
        audit(session, actor, 'legacy_registration_reset', len(reset))
    return len(reset), len(plan['skipped']), len(failed)
