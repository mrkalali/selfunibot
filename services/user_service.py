from sqlalchemy import func, or_, select

from database import enqueue, get_setting
from models import Gender, RoleName, User, ReservationGroup, UserRole, Role, Reservation, Payment, Ticket
from permissions import CATEGORIES, DomainError, Permission, audit, require, allowed
from services.common import clean, identity, phone


def identify(session, bale_id, chat_id):
    user = session.scalar(select(User).where(User.bale_id == bale_id))
    if user is None:
        user = User(bale_id=bale_id, chat_id=chat_id)
        session.add(user)
        session.flush()
    else:
        user.chat_id = chat_id
    return user


def register(session, config, user, data):
    if user.registered:
        raise DomainError('ثبت‌نام شما قبلاً تکمیل شده است؛ اصلاح مشخصات فقط توسط مدیر مجاز انجام می‌شود.')
    _write_profile(session, config, user, data)
    user.registered = True
    user.approved = False
    session.flush()
    for admin in session.scalars(select(User).where(User.blocked.is_(False), User.chat_id.is_not(None))):
        if allowed(session, config, admin, Permission.USERS):
            enqueue(session, admin.chat_id, '👥 ثبت‌نام جدید در انتظار تأیید است.',
                    actor_id=admin.id, permission=Permission.USERS, open_action='pendingusers:0',
                    dedupe=f'registration:{user.id}')


def _write_profile(session, config, user, data):
    if user.blocked:
        raise DomainError("حساب شما غیرفعال است.")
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
        setattr(user, field, clean(data[field], 80, 2))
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


def manage_user(session, config, actor, target, action):
    require(session, config, actor, Permission.USERS)
    if action not in {"approve", "reject", "block", "unblock"}:
        raise DomainError("عملیات نامعتبر است.")
    if target.bale_id in config.super_admin_ids and action in {'block', 'reject'}:
        raise DomainError("ادمین اصلیِ سرور فقط از تنظیمات امن سرور قابل تغییر است؛ آخرین ادمین باید فعال بماند.")
    if target.id == actor.id and action in {'block', 'reject'}:
        raise DomainError('برای جلوگیری از قطع دسترسی، حساب خود را غیرفعال نکنید.')
    if action in {'approve', 'reject'}:
        if not target.registered or target.approved or target.blocked:
            raise DomainError('این درخواست دیگر در انتظار تأیید نیست؛ فهرست را تازه کنید.')
        target.approved = action == 'approve'
        target.blocked = action == 'reject'
    else:
        target.blocked = action == "block"
    audit(session, actor, "user_" + action, target.id)
    enqueue(
        session,
        target.chat_id,
        {
            "approve": "✅ پروفایل شما تأیید و فعال شد. اکنون می‌توانید از خدمات ربات استفاده کنید.",
            "reject": "❌ درخواست ثبت‌نام شما رد شد. برای پیگیری با مدیریت دانشگاه تماس بگیرید.",
            "block": "حساب شما توسط مدیریت غیرفعال شد.",
            "unblock": "حساب شما دوباره فعال شد.",
        }[action],
    )


def user_removal_plan(session, config, actor, user_id):
    require(session, config, actor, Permission.USERS)
    from services.storage_service import fingerprint
    target = session.get(User, user_id)
    if not target or target.blocked:
        raise DomainError('کاربر پیدا نشد یا قبلاً غیرفعال شده است.')
    if target.id == actor.id or target.bale_id in config.super_admin_ids:
        raise DomainError('حساب خودتان و ادمین اصلیِ تنظیم‌شده در سرور از این بخش حذف نمی‌شوند.')
    roles = list(session.execute(select(Role.name, Role.title).join(UserRole).where(UserRole.user_id == user_id).order_by(Role.name)))
    if roles:
        require(session, config, actor, Permission.ROLES)
    counts = {key:session.scalar(select(func.count()).select_from(model).where(model.user_id == user_id))
              for key, model in (('reservations', Reservation), ('payments', Payment), ('tickets', Ticket))}
    stamp = fingerprint((target.id, target.bale_id, target.first_name, target.last_name, target.identity_number,
                         target.blocked, target.registered, [tuple(r) for r in roles], counts))
    return target, roles, counts, stamp


def remove_user(session, config, actor, user_id, expected):
    """Deactivate rather than erase identities referenced by financial/audit history."""
    from models import Conversation, Navigation
    from services.storage_service import backup_before_cleanup
    target, _, _, stamp = user_removal_plan(session, config, actor, user_id)
    if stamp != expected:
        raise DomainError('اطلاعات یا سوابق کاربر تغییر کرده است؛ دوباره تأیید کنید.')
    backup_before_cleanup(session)
    for assignment in session.scalars(select(UserRole).where(UserRole.user_id == target.id)):
        audit(session, actor, 'role_revoked', f'{target.id}:{assignment.role}')
        session.delete(assignment)
    state = session.get(Conversation, target.id)
    if state:
        session.delete(state)
    nav = session.get(Navigation, target.id)
    if nav:
        nav.view, nav.history = {}, []
    target.blocked = True
    audit(session, actor, 'user_deactivated', target.id)
    session.flush()
