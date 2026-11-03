from sqlalchemy import or_, select

from database import enqueue, get_setting
from models import Gender, RoleName, User, ReservationGroup
from permissions import CATEGORIES, DomainError, Permission, audit, require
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
    user.approved = not get_setting(session, config, "registration_approval")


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
    if action not in {"approve", "block", "unblock"}:
        raise DomainError("عملیات نامعتبر است.")
    if target.bale_id in config.super_admin_ids and action == "block":
        raise DomainError("غیرفعال‌کردن مدیر کل از این بخش مجاز نیست.")
    if action == "approve":
        if not target.registered:
            raise DomainError("ثبت‌نام کاربر هنوز تکمیل نشده است.")
        target.approved = True
    else:
        target.blocked = action == "block"
    audit(session, actor, "user_" + action, target.id)
    enqueue(
        session,
        target.chat_id,
        {
            "approve": "✅ ثبت‌نام شما تأیید شد.",
            "block": "حساب شما توسط مدیریت غیرفعال شد.",
            "unblock": "حساب شما دوباره فعال شد.",
        }[action],
    )
