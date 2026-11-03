from collections import defaultdict

from sqlalchemy import func, select

from database import get_setting
from handlers.food import page_buttons, reservation_text
from keyboards import keyboard
from models import (
    AuditLog,
    Outbox,
    Reservation,
    ReservationStatus,
    RoleName,
    Role, UserRole, ReservationGroup, Food, MealMenu,
    User,
    utcnow,
)
from permissions import (
    DomainError,
    Permission,
    allowed,
    assign_role,
    effective_roles,
    require, save_role, DELEGABLE,
)
from services import admin_service, reservation_service
from services.common import clean, fmt, label, money, number, parse_date
from services.user_service import manage_user, edit_profile, PROFILE_FIELDS
from states import FORMS, Field, Form, start

PERMISSION_LABELS = {
    Permission.USERS:'مدیریت وضعیت کاربران', Permission.USERS_EDIT:'ویرایش مشخصات کاربران',
    Permission.MENU:'غذا، تعرفه و منو', Permission.RESERVATIONS:'مشاهده و لغو رزرو',
    Permission.KITCHEN:'گزارش آشپزخانه',Permission.GENDER:'تفکیک جنسیت',
    Permission.PAYMENTS:'بررسی رسید و بازپرداخت',Permission.CARDS:'تنظیم کارت',
    Permission.FINANCE:'گزارش مالی',Permission.TICKETS:'تیکت‌های بخش نقش',
    Permission.CONTACT:'شروع مکاتبه',Permission.AUDIT:'رویدادهای مدیریت',
    Permission.VERIFY_COLLECTION:'تأیید تحویل مسئول',
}


def require_user_view(ctx):
    permission = Permission.USERS if allowed(ctx.session,ctx.config,ctx.user,Permission.USERS) else Permission.USERS_EDIT
    require(ctx.session,ctx.config,ctx.user,permission)
    ctx.guard=permission


def user_search(ctx,data):
    require_user_view(ctx)
    from sqlalchemy import or_, cast, String
    term=clean(data['query'],80)
    rows=ctx.session.scalars(select(User).where(or_(User.first_name.contains(term,autoescape=True),
        User.last_name.contains(term,autoescape=True),User.identity_number==term,cast(User.bale_id,String)==term)).limit(20)).all()
    ctx.respond('نتایج جستجو؛ برای نتایج دقیق‌تر شماره دانشگاهی یا شناسه بله را وارد کنید.',keyboard(
        [(f'{u.first_name} {u.last_name} — {u.id}',f'user:{u.id}') for u in rows], 'users:0'))


def edit_submit(ctx,data):
    target=ctx.session.get(User,data['user_id'])
    if not target: raise DomainError('کاربر پیدا نشد.')
    edit_profile(ctx.session,ctx.config,ctx.user,target,data['field'],data['value'])
    ctx.respond('✅ مشخصات اصلاح شد؛ سوابق رزرو و مالی ثابت ماند.',keyboard(back=f'user:{target.id}'))


def edit_fields(ctx):
    from models import Conversation
    data=ctx.session.get(Conversation,ctx.user.id).data['values']
    field=data['field']
    choices={}
    if field=='category': choices={g.code:g.name for g in ctx.session.scalars(select(ReservationGroup).where(ReservationGroup.active))}
    if field=='gender': choices={'MALE':'مرد','FEMALE':'زن','UNDISCLOSED':'عدم اعلام'}
    return (Field('value',PROFILE_FIELDS[field],choices=choices),)


def role_submit(ctx,data):
    row=ctx.session.get(Role,data.get('role_id')) if data.get('role_id') else None
    role=save_role(ctx.session,ctx.config,ctx.user,data['title'],data.get('role_id'),
        data['active']=='true',row.permissions if row else [])
    role_view(ctx,role.name)


def role_view(ctx,key):
    ctx.route = f'roleview:{key}'
    require(ctx.session,ctx.config,ctx.user,Permission.ROLES)
    ctx.guard=Permission.ROLES
    role=ctx.session.get(Role,key)
    if not role or key in {'SUPER_ADMIN','STUDENT','STAFF','FACULTY','OTHER'}: raise DomainError('نقش قابل ویرایش نیست.')
    buttons=[(('✅ ' if p in role.permissions else '▫️ ')+PERMISSION_LABELS[p],f'rperm:{key}:{p}') for p in sorted(DELEGABLE)]
    buttons += [('نام / وضعیت نقش',f'rename:{key}'),('کاربران نقش',f'roleusers:{key}:0')]
    ctx.respond(f'🛡 {role.title} — {"فعال" if role.active else "غیرفعال"}\nهر دکمه مجوز همان عملیات را تغییر می‌دهد.',keyboard(buttons,'roles:0',columns=2))


def group_submit(ctx,data):
    meals=['BREAKFAST','LUNCH','DINNER'] if data['meals']=='all' else [data['meals']]
    g=admin_service.save_group(ctx.session,ctx.config,ctx.user,data['name'],data['active']=='true',
        data['can_reserve']=='true',data['quota'],meals,data.get('group_id'))
    ctx.respond(f'گروه {g.name} ذخیره شد. تعرفه آن را از مدیریت غذاها تعیین کنید.',keyboard(back='groups:0'))


def archive_unused(ctx,data):
    require(ctx.session,ctx.config,ctx.user,Permission.ROLES)
    from migrations import backup
    from permissions import audit
    path=ctx.session.bind.url.database
    if not path or path==':memory:': raise DomainError('پشتیبان فایل پایدار لازم است.')
    backup(path)
    count=0
    for food in ctx.session.scalars(select(Food).where(Food.active)):
        has_history=ctx.session.scalar(select(Reservation.id).join(MealMenu).where(MealMenu.food_id==food.id).limit(1))
        if not has_history:
            food.active=False
            for menu in ctx.session.scalars(select(MealMenu).where(MealMenu.food_id==food.id)): menu.active=False
            count+=1
    audit(ctx.session,ctx.user,'unused_foods_archived',count)
    ctx.respond(f'{count} غذای بدون سابقه با تهیه پشتیبان آرشیو شد. هیچ رکوردی حذف نشد.',keyboard(back='foods:0'))


FORMS['user_search']=Form('جستجوی کاربر',(Field('query','نام، شماره دانشگاهی یا شناسه بله'),),user_search)
FORMS['edit_profile']=Form('اصلاح مشخصات کاربر',edit_fields,edit_submit,Permission.USERS_EDIT)
FORMS['role_definition']=Form('تعریف / ویرایش نقش',(Field('title','نام نقش',lambda v,c:clean(v,80,2)),
    Field('active','فعال باشد؟',choices=('true','false'))),role_submit,Permission.ROLES)
FORMS['group_definition']=Form('گروه رزروکننده',(
    Field('name','نام گروه',lambda v,c:clean(v,80,2)),Field('active','گروه فعال باشد؟',choices=('true','false')),
    Field('can_reserve','اجازه رزرو داشته باشد؟',choices=('true','false')),
    Field('quota','سهمیه روزانه؛ صفر یعنی بدون سهمیه',lambda v,c:number(v,0,100)),
    Field('meals','وعده‌های مجاز',choices={'all':'همه وعده‌ها','BREAKFAST':'صبحانه','LUNCH':'ناهار','DINNER':'شام'})),group_submit,Permission.GROUPS)
FORMS['archive_unused']=Form('آرشیو غذاهای بدون سابقه؛ ابتدا پشتیبان گرفته می‌شود',(),archive_unused,Permission.ROLES)


def extended(ctx,parts):
    if not parts: return False
    action=parts[0]
    if action in {'financial','reports'}:
        options=[(Permission.PAYMENTS,'صف رسیدها','queue:0'),(Permission.CARDS,'کارت‌های بانکی','cards:0'),
            (Permission.FINANCE,'تاریخچه','history:0'),(Permission.FINANCE,'بازپرداخت‌ها','refunds:0'),
            (Permission.FINANCE,'گزارش مالی','finance')] if action=='financial' else [
            (Permission.KITCHEN,'آمار امروز','kitchen'),(Permission.KITCHEN,'تاریخ دیگر','kitchendate')]
        buttons=[(title,target) for permission,title,target in options if allowed(ctx.session,ctx.config,ctx.user,permission)]
        if not buttons: raise DomainError('اجازه دسترسی ندارید.')
        ctx.respond('💳 مدیریت مالی' if action=='financial' else '📊 گزارش‌ها',keyboard(buttons,'admin',columns=2))
    elif action=='usersearch':
        require_user_view(ctx); start(ctx,'user_search')
    elif action=='edituser':
        require(ctx.session,ctx.config,ctx.user,Permission.USERS_EDIT)
        uid=number(parts[1],1)
        ctx.respond('فیلد موردنظر را انتخاب کنید.',keyboard([(v,f'uf:{uid}:{k}') for k,v in PROFILE_FIELDS.items()],f'user:{uid}',columns=2))
    elif action=='uf':
        if parts[2] not in PROFILE_FIELDS: raise DomainError('فیلد معتبر نیست.')
        start(ctx,'edit_profile',{'user_id':number(parts[1],1),'field':parts[2]})
    elif action in {'roles','groups'}:
        role_mode=action=='roles'; require(ctx.session,ctx.config,ctx.user,Permission.ROLES if role_mode else Permission.GROUPS)
        ctx.guard=Permission.ROLES if role_mode else Permission.GROUPS
        offset=number(parts[1]); model=Role if role_mode else ReservationGroup
        query=select(model)
        if role_mode: query=query.where(Role.name.not_in(['SUPER_ADMIN','STUDENT','STAFF','FACULTY','OTHER'])).order_by(Role.name)
        else: query=query.order_by(ReservationGroup.id)
        rows=ctx.session.scalars(query.offset(offset).limit(11)).all()
        buttons=[('➕ افزودن', 'rolenew' if role_mode else 'groupnew')]
        buttons += [(r.title if role_mode else r.name,f'roleview:{r.name}' if role_mode else f'groupedit:{r.id}') for r in rows[:10]]
        ctx.respond('نقش‌ها و مجوزها' if role_mode else 'گروه‌های رزروکننده',keyboard(buttons+page_buttons(rows,action,offset),'admin'))
    elif action in {'rolenew','rename'}:
        start(ctx,'role_definition',{'role_id':parts[1]} if len(parts)>1 else {})
    elif action=='roleview': role_view(ctx,parts[1])
    elif action=='rperm':
        require(ctx.session,ctx.config,ctx.user,Permission.ROLES)
        role=ctx.session.get(Role,parts[1]); permission=Permission(parts[2])
        if not role: raise DomainError('نقش پیدا نشد.')
        perms=set(role.permissions); perms.symmetric_difference_update({permission})
        save_role(ctx.session,ctx.config,ctx.user,role.title,role.name,role.active,perms)
        role_view(ctx,role.name)
    elif action=='roleusers':
        require(ctx.session,ctx.config,ctx.user,Permission.ROLES); ctx.guard=Permission.ROLES
        offset=number(parts[2]); rows=ctx.session.scalars(select(User).join(UserRole).where(UserRole.role==parts[1]).order_by(User.id).offset(offset).limit(11)).all()
        ctx.respond('کاربران نقش',keyboard([(f'{u.first_name} {u.last_name}',f'user:{u.id}') for u in rows[:10]]+page_buttons(rows,f'roleusers:{parts[1]}',offset),f'roleview:{parts[1]}'))
    elif action in {'groupnew','groupedit'}:
        start(ctx,'group_definition',{'group_id':number(parts[1],1)} if len(parts)>1 else {})
    elif action=='archiveunused': start(ctx,'archive_unused',{'summary':'غذاها و منوهای بدون سابقه رزرو غیرفعال خواهند شد.'})
    else: return False
    return True


def dashboard(ctx):
    ctx.route = 'admin'
    require(ctx.session, ctx.config, ctx.user, Permission.ADMIN)
    ctx.guard = Permission.ADMIN
    options = [
        (Permission.MENU,'🍽 غذاها','foods:0'),(Permission.MENU,'📅 منوی هفتگی','weekedit:0'),
        (Permission.RESERVATIONS,'📋 رزروها و تحویل','reservations:0'),
        (Permission.USERS,'👥 کاربران','users:0'), (Permission.USERS_EDIT,'✏️ اصلاح مشخصات','users:0'),
        (Permission.ROLES,'🛡 نقش‌ها','roles:0'),(Permission.GROUPS,'👥 گروه‌های رزروکننده','groups:0'),
        (Permission.PAYMENTS,'💳 مالی','financial'), (Permission.CARDS,'💳 کارت‌ها','cards:0'),
        (Permission.KITCHEN,'📊 آمار غذا','reports'), (Permission.FINANCE,'📊 گزارش مالی','finance'),
        (Permission.TICKETS,'🎫 تیکت‌ها','tickets:assigned:0'),
        (Permission.SETTINGS,'⚙️ تنظیمات','settings'),(Permission.BROADCAST,'📢 اطلاعیه','broadcast'),
        (Permission.AUDIT,'رویدادها','audit:0'), (Permission.AUDIT,'ارسال اعلان‌ها','delivery'),
    ]
    roles = "، ".join(
        (ctx.session.get(Role,r).title or label(r)) for r in sorted(effective_roles(ctx.session, ctx.config, ctx.user))
    )
    ctx.respond(
        "⚙️ مدیریت سلف\nنقش‌ها: " + roles,
        keyboard(
            [
                (title, action)
                for permission, title, action in options
                if allowed(ctx.session, ctx.config, ctx.user, permission)
            ], columns=2
        ),
    )


def kitchen(ctx, day):
    rows = reservation_service.kitchen_report(ctx.session, ctx.config, ctx.user, day)
    ctx.guard = Permission.KITCHEN
    groups = defaultdict(
        lambda: {
            "total": 0,
            "collected": 0,
            "gender": defaultdict(int),
            "category": defaultdict(int),
        }
    )
    total = collected = 0
    for menu_id, name, meal, status, gender, category, count in rows:
        group = groups[(menu_id, name, meal)]
        group["total"] += count
        group["collected"] += count if status == ReservationStatus.COLLECTED else 0
        if count:
            group["gender"][gender] += count
            group["category"][category] += count
        total += count
        collected += count if status == ReservationStatus.COLLECTED else 0
    gender_allowed = allowed(
        ctx.session, ctx.config, ctx.user, Permission.GENDER
    ) and get_setting(ctx.session, ctx.config, "gender_reports")
    heading = (
        f"آمار {fmt(day, ctx.config.tz)}\nکل رزروهای تأییدشده: {total}\nدریافت ثبت‌شده: {collected}\nدریافت ثبت‌نشده: {total - collected}\nاعلام کاربر به معنی اثبات مستقل تحویل نیست."
    )
    lines = []
    for (_, name, meal), values in groups.items():
        lines.append(
            f"{name} | {label(meal)}\nتعداد: {values['total']}، دریافت: {values['collected']}"
        )
        if gender_allowed:
            lines.append(
                "، ".join(f"{label(k)}: {v}" for k, v in values["gender"].items())
            )
        lines.append(
            "، ".join(f"{label(k)}: {v}" for k, v in values["category"].items())
        )
    ctx.respond(heading + '\n\n' + ("\n".join(lines) or "وعده‌ای ثبت نشده است."), keyboard(back="admin"))


def complete_finance(ctx, data):
    result = admin_service.financial_report(
        ctx.session, ctx.config, ctx.user, parse_date(data["day"]), data["period"]
    )
    ctx.guard = Permission.FINANCE
    ctx.respond(
        f"گزارش مالی از {fmt(result['start'], ctx.config.tz)} تا پیش از {fmt(result['end'], ctx.config.tz)}\n"
        f"تعداد تأییدها: {result['count']}\nوصول ثبت‌شده: {money(result['received'])}\n"
        f"بازپرداخت ثبت‌شده: {money(result['refunded'])}\nخالص دوره: {money(result['net'])}\n"
        f"کل بازپرداخت معوق: {money(result['refund_liability'])}\nمبنای گزارش: زمان تأیید دستی، نه زمان انتقال بانکی.",
        keyboard(back="admin"),
    )


def complete_role(ctx, data):
    target = ctx.session.get(User, data["user_id"])
    if not target:
        raise DomainError("کاربر پیدا نشد.")
    assign_role(
        ctx.session,
        ctx.config,
        ctx.user,
        target,
        data["role"],
        data["grant"] == "true",
    )
    ctx.respond("نقش کاربر به‌روزرسانی شد.", keyboard(back=f"user:{target.id}"))


def complete_user(ctx, data):
    target = ctx.session.get(User, data["user_id"])
    if not target:
        raise DomainError("کاربر پیدا نشد.")
    manage_user(ctx.session, ctx.config, ctx.user, target, data["action"])
    ctx.respond("وضعیت کاربر به‌روزرسانی شد.", keyboard(back=f"user:{target.id}"))


def complete_setting(ctx, data):
    admin_service.configure(
        ctx.session, ctx.config, ctx.user, data["key"], data["value"]
    )
    ctx.respond(
        "تنظیم ذخیره شد؛ روی درخواست‌های بعدی اعمال می‌شود.", keyboard(back="settings")
    )


def complete_broadcast(ctx, data):
    count = admin_service.broadcast(
        ctx.session, ctx.config, ctx.user, data["group"], data["body"]
    )
    ctx.respond(
        f"اطلاعیه برای {count} مخاطب در صف ارسال قرار گرفت.", keyboard(back="admin")
    )


def complete_reservation_action(ctx, data):
    if data["action"] == "cancel":
        reservation_service.cancel(
            ctx.session,
            ctx.config,
            ctx.user,
            data["reservation_id"],
            administrative=True,
        )
    else:
        reservation_service.collect(
            ctx.session, ctx.config, ctx.user, data["reservation_id"], staff=True
        )
    ctx.respond("عملیات رزرو ثبت شد.", keyboard(back="reservations:0"))


FORMS["kitchen_date"] = Form(
    "گزارش آشپزخانه",
    (
        Field(
            "day", "تاریخ گزارش؛ شمسی یا میلادی", lambda v, c: parse_date(v).isoformat()
        ),
    ),
    lambda c, d: kitchen(c, parse_date(d["day"])),
    Permission.KITCHEN,
)
FORMS["finance"] = Form(
    "گزارش مالی؛ دوره‌های ماه و سال بر اساس تقویم شمسی",
    (
        Field(
            "day",
            "یک تاریخ در دوره موردنظر؛ شمسی یا میلادی",
            lambda v, c: parse_date(v).isoformat(),
        ),
        Field("period", "دوره گزارش", choices=("day", "month", "year")),
    ),
    complete_finance,
    Permission.FINANCE,
)
FORMS["role"] = Form(
    "تخصیص / لغو نقش مدیریتی",
    (
        Field(
            "role", "نقش", choices=lambda c: {r.name:r.title for r in c.session.scalars(select(Role).where(Role.active)) if r.name not in {"SUPER_ADMIN","STUDENT","STAFF","FACULTY","OTHER"}}
        ),
        Field(
            "grant", "این نقش اعطا شود؟ (خیر یعنی لغو نقش)", choices=("true", "false")
        ),
    ),
    complete_role,
    Permission.ROLES,
)
FORMS["user_action"] = Form("تغییر وضعیت کاربر", (), complete_user, Permission.USERS)
FORMS["setting_bool"] = Form(
    "تغییر تنظیم",
    (Field("value", "فعال باشد؟", choices=("true", "false")),),
    complete_setting,
    Permission.SETTINGS,
)
FORMS["setting_number"] = Form(
    "تغییر مدت نگهداری ظرفیت",
    (Field("value", "تعداد دقیقه (۱ تا ۱۰۰۸۰)", lambda v, c: number(v, 1, 10080)),),
    complete_setting,
    Permission.SETTINGS,
)
FORMS["broadcast"] = Form(
    "اطلاعیه گروهی؛ اطلاعات خصوصی کاربران را در متن وارد نکنید",
    (
        Field(
            "group",
            "گروه مخاطب",
            choices=(
                "all",
                "STUDENT",
                "STAFF",
                "FACULTY",
                "OTHER",
                "MALE",
                "FEMALE",
                "CHEF",
                "CAFETERIA_MANAGER",
                "FINANCIAL_MANAGER",
                "SUPER_ADMIN",
            ),
        ),
        Field("body", "متن اطلاعیه", lambda v, c: clean(v, 2000)),
    ),
    complete_broadcast,
    Permission.BROADCAST,
)
FORMS["admin_cancel"] = Form(
    "لغو رزرو توسط سلف؛ محدود به مهلت لغو",
    (),
    complete_reservation_action,
    Permission.RESERVATIONS,
)
FORMS["staff_collect"] = Form(
    "تأیید تحویل توسط مسئول سلف؛ فقط پس از تحویل واقعی",
    (),
    complete_reservation_action,
    Permission.VERIFY_COLLECTION,
)


def handle(ctx, action, text):
    parts = action.split(":") if action else []
    if extended(ctx, parts):
        return True
    if action == "admin" or text == "/admin":
        dashboard(ctx)
    elif not parts:
        return False
    elif parts[0] == "kitchen":
        kitchen(ctx, utcnow().astimezone(ctx.config.tz).date())
    elif parts[0] in {"kitchendate", "finance", "broadcast"}:
        start(ctx, {"kitchendate": "kitchen_date"}.get(parts[0], parts[0]))
    elif parts[0] == "users":
        require_user_view(ctx)
        offset = number(parts[1])
        rows = ctx.session.scalars(
            select(User).order_by(User.approved, User.id).offset(offset).limit(11)
        ).all()
        buttons = [("🔎 جستجوی کاربر", "usersearch")] + [
            (
                f"{u.id}: {u.first_name or 'کاربر'} {u.last_name} — {'تأیید' if u.approved else 'منتظر تأیید'}",
                f"user:{u.id}",
            )
            for u in rows[:10]
        ]
        ctx.respond(
            "کاربران؛ ثبت‌نام‌های منتظر تأیید در ابتدا",
            keyboard(buttons + page_buttons(rows, "users", offset), "admin"),
        )
    elif parts[0] == "user":
        require_user_view(ctx)
        user = ctx.session.get(User, number(parts[1], 1))
        if not user:
            raise DomainError("کاربر پیدا نشد.")
        roles = "، ".join(
            label(r) for r in effective_roles(ctx.session, ctx.config, user)
        )
        ctx.respond(
            f"{user.first_name} {user.last_name}\nشناسه بله: {user.bale_id}\nشماره: {user.identity_number or 'ثبت نشده'}\n"
            f"همراه: {user.phone or 'ثبت نشده'}\nنقش‌ها: {roles or 'ندارد'}\nحساب: {'غیرفعال' if user.blocked else 'فعال'}",
            keyboard(
                [
                    *([("تأیید ثبت‌نام", f"ua:{user.id}:approve"), (
                        "فعال‌سازی" if user.blocked else "غیرفعال‌سازی",
                        f"ua:{user.id}:{'unblock' if user.blocked else 'block'}",
                    )] if allowed(ctx.session,ctx.config,ctx.user,Permission.USERS) else []),
                    *([("تخصیص / لغو نقش", f"role:{user.id}")] if allowed(ctx.session,ctx.config,ctx.user,Permission.ROLES) else []),
                    *([("✏️ ویرایش مشخصات", f"edituser:{user.id}")] if allowed(ctx.session,ctx.config,ctx.user,Permission.USERS_EDIT) else []),
                ],
                "users:0",
            ),
        )
    elif parts[0] in {"ua", "role"}:
        start(
            ctx,
            "role" if parts[0] == "role" else "user_action",
            {
                "user_id": number(parts[1], 1),
                "action": parts[2] if len(parts) > 2 else "role",
                "summary": f"کاربر شماره {number(parts[1], 1)}",
            },
        )
    elif parts[0] == "settings":
        require(ctx.session, ctx.config, ctx.user, Permission.SETTINGS)
        ctx.guard = Permission.SETTINGS
        buttons = [
            (
                f"{title}: {label(str(get_setting(ctx.session, ctx.config, key)).lower())}",
                f"setting:{key}",
            )
            for key, title in admin_service.EDITABLE_SETTINGS.items()
        ]
        ctx.respond(
            "تنظیمات سامانه؛ مدیر کل و توکن فقط در سرور تغییر می‌کنند.",
            keyboard(buttons, "admin"),
        )
    elif parts[0] == "setting":
        key = parts[1]
        if key not in admin_service.EDITABLE_SETTINGS:
            raise DomainError("تنظیم معتبر نیست.")
        start(
            ctx,
            "setting_number" if key.endswith("minutes") else "setting_bool",
            {"key": key, "summary": admin_service.EDITABLE_SETTINGS[key]},
        )
    elif parts[0] == "reservations":
        require(ctx.session, ctx.config, ctx.user, Permission.RESERVATIONS)
        ctx.guard = Permission.RESERVATIONS
        offset = number(parts[1])
        rows = ctx.session.scalars(
            select(Reservation).order_by(Reservation.id.desc()).offset(offset).limit(11)
        ).all()
        buttons = [
            (f"رزرو {r.id} — {label(r.status)}", f"ar:{r.id}") for r in rows[:10]
        ]
        ctx.respond(
            "رزروها؛ انتخاب برای جزئیات، لغو یا تأیید تحویل",
            keyboard(buttons + page_buttons(rows, "reservations", offset), "admin"),
        )
    elif parts[0] == "ar":
        require(ctx.session, ctx.config, ctx.user, Permission.RESERVATIONS)
        ctx.guard = Permission.RESERVATIONS
        row = ctx.session.get(Reservation, number(parts[1], 1))
        if not row:
            raise DomainError("رزرو پیدا نشد.")
        user = ctx.session.get(User, row.user_id)
        ctx.respond(
            f"{user.first_name} {user.last_name}\n" + reservation_text(ctx, row),
            keyboard(
                [
                    ("لغو رزرو", f"ac:{row.id}"),
                    *([("تأیید تحویل توسط مسئول", f"av:{row.id}")] if allowed(ctx.session,ctx.config,ctx.user,Permission.VERIFY_COLLECTION) else []),
                ],
                "reservations:0",
            ),
        )
    elif parts[0] in {"ac", "av"}:
        start(
            ctx,
            "admin_cancel" if parts[0] == "ac" else "staff_collect",
            {
                "reservation_id": number(parts[1], 1),
                "action": "cancel" if parts[0] == "ac" else "collect",
                "summary": f"رزرو شماره {number(parts[1], 1)}",
            },
        )
    elif parts[0] == "audit":
        require(ctx.session, ctx.config, ctx.user, Permission.AUDIT)
        ctx.guard = Permission.AUDIT
        offset = number(parts[1])
        rows = ctx.session.scalars(
            select(AuditLog).order_by(AuditLog.id.desc()).offset(offset).limit(11)
        ).all()
        from handlers import audit_label, audit_target

        lines = [
            f"{fmt(r.created_at, ctx.config.tz)} | مدیر {r.actor_id}\n{audit_label(r.action)} — مرجع {audit_target(r.target)}"
            for r in rows[:10]
        ]
        ctx.respond(
            "\n\n".join(lines) or "رویدادی ثبت نشده است.",
            keyboard(page_buttons(rows, "audit", offset), "admin"),
        )
    elif parts[0] == "delivery":
        require(ctx.session, ctx.config, ctx.user, Permission.AUDIT)
        pending = ctx.session.scalar(
            select(func.count())
            .select_from(Outbox)
            .where(Outbox.sent_at.is_(None), Outbox.failed.is_(False))
        )
        failed = ctx.session.scalar(
            select(func.count()).select_from(Outbox).where(Outbox.failed)
        )
        ctx.respond(
            f"اعلان‌های منتظر ارسال: {pending}\nارسال‌های ناموفق نهایی: {failed}\nمخاطب مسدودکننده ربات ممکن است اعلان دریافت نکند.",
            keyboard(back="admin"),
        )
    else:
        return False
    return True
