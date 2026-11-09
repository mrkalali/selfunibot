from datetime import timedelta

from sqlalchemy import select

from keyboards import keyboard
from models import Food, Meal, MealMenu, Payment, PaymentStatus, Reservation, utcnow, ReservationGroup, FoodPrice
from models import ReservationStatus as RS
from permissions import DomainError, Permission, allowed, require, require_registered
from services import reservation_service as service
from services.common import clean, fmt, label, money, number, parse_date, future_date, date_label, week_start, today, deadline, first_bookable_day
from states import FORMS, Field, Form, start


def reservation_text(ctx, row):
    menu = ctx.session.get(MealMenu, row.menu_id)
    food = ctx.session.get(Food, menu.food_id)
    text = (
        f"رزرو {row.id} | {row.food_name or food.name}\n{fmt(menu.meal_date, ctx.config.tz)} — {label(menu.meal)}\n"
        f"مبلغ: {money(row.amount)}\nوضعیت: {label(row.status)}\n"
        f"روز دریافت: {date_label(menu.meal_date)}"
    )
    if row.hold_expires_at:
        text += f"\nمهلت نگهداری ظرفیت: {fmt(row.hold_expires_at, ctx.config.tz)}"
    if row.staff_verified_at:
        text += "\nتحویل توسط مسئول سلف تأیید شده است."
    return text


def show_reservation(ctx, reservation_id):
    row = service.owned(ctx.session, ctx.user, reservation_id)
    buttons = []
    if row.status == RS.PENDING_PAYMENT:
        p = ctx.session.scalar(
            select(Payment)
            .where(
                Payment.reservation_id == row.id,
                Payment.status == PaymentStatus.PENDING,
            )
            .order_by(Payment.id.desc())
        )
        if p:
            buttons.append(("اطلاعات پرداخت و ارسال رسید", f"pay:{p.id}"))
    if row.status in (*service.HELD, RS.CONFIRMED):
        buttons.append(("لغو رزرو", f"rcancel:{row.id}"))
    if row.status == RS.CONFIRMED:
        buttons.append(("✅ غذا را دریافت کردم", f"collect:{row.id}"))
    ctx.respond(reservation_text(ctx, row), keyboard(buttons, "mine:0"))


def complete_reserve(ctx, data):
    row = service.reserve(ctx.session, ctx.config, ctx.user, data["menu_id"], expected_amount=data["expected_amount"])
    ctx.session.flush()
    show_reservation(ctx, row.id)


def complete_cancel(ctx, data):
    row=service.cancel(ctx.session, ctx.config, ctx.user, data["reservation_id"],notify=False)
    ctx.respond('✅ رزرو شما لغو شد.\nواریزهای قبلی و سوابق مالی حفظ شده‌اند؛ بازپرداخت خودکار نیست.\n'
        +reservation_text(ctx,row),keyboard([('🍽 رزرو غذا','menu:dates:0'),('📋 رزروهای من','mine:0')]))


def complete_collect(ctx, data):
    service.collect(ctx.session, ctx.config, ctx.user, data["reservation_id"])
    ctx.respond("اعلام دریافت شما ثبت شد. آمار در پنل سلف به‌روزرسانی شد.", keyboard())


def food_choices(ctx):
    return {str(f.id):f.name for f in ctx.session.scalars(select(Food).where(Food.active).order_by(Food.name))}


def food_fields(ctx):
    groups = ctx.session.scalars(select(ReservationGroup).where(ReservationGroup.active).order_by(ReservationGroup.id)).all()
    return (Field('name','نام غذا',lambda v,c:clean(v,120,2)),) + tuple(
        Field(f'price_{g.id}', f'قیمت {g.name} به ریال؛ صفر یعنی رایگان',lambda v,c:number(v)) for g in groups
    ) + (Field('active','غذا فعال باشد؟',choices=('true','false')),)


def tariffs(ctx, food_id):
    rows = ctx.session.execute(select(ReservationGroup.name, FoodPrice.amount).outerjoin(FoodPrice,
        (FoodPrice.group_id == ReservationGroup.id) & (FoodPrice.food_id == food_id)).where(ReservationGroup.active)).all()
    return '\n'.join(f'{name}: {money(amount) if amount is not None else "تعرفه تعیین نشده؛ رزرو مسدود"}' for name,amount in rows)


def complete_food(ctx, data):
    row = service.save_food(ctx.session,ctx.config,ctx.user,data['name'],food_id=data.get('food_id'),active=data['active']=='true')
    for key,value in data.items():
        if key.startswith('price_'):
            service.set_price(ctx.session,ctx.config,ctx.user,row.id,int(key[6:]),value)
    ctx.error_text = '✅ غذا و تعرفه‌ها ذخیره شد.'
    show_foods(ctx)


def complete_food_delete(ctx, data):
    operation = service.remove_food(ctx.session, ctx.config, ctx.user, data['food_id'], data['fingerprint'])
    ctx.error_text = '✅ غذا بایگانی شد؛ سوابق رزرو و پرداخت حفظ شدند.' if operation == 'archive' else '✅ غذا حذف شد.'
    show_foods(ctx)


def menu_preview(ctx, data):
    food = ctx.session.get(Food,int(data['food_id']))
    return f"{date_label(parse_date(data['day']))} — {label(data.get('meal','LUNCH'))}\n{food.name}\n" + tariffs(ctx,food.id) + f"\nظرفیت: {data.get('capacity',100)}\n⏰ مهلت رزرو تا ساعت ۲۳ روز قبل است."


def complete_menu(ctx,data):
    day = future_date(data['day'])
    row = service.save_menu(ctx.session,ctx.config,ctx.user,food_id=int(data['food_id']),meal_date=day,
        meal=Meal(data.get('meal','LUNCH')),capacity=data.get('capacity',100),menu_id=data.get('menu_id'))
    ctx.respond('✅ منو ذخیره شد.',keyboard([('ثبت روز بعد',f'mday:{day+timedelta(days=1)}'),
        ('مشاهده هفته',f'weekedit:{(week_start(day)-week_start(today())).days//7}')]))


def complete_copy(ctx,data):
    count = service.copy_menus(ctx.session,ctx.config,ctx.user,parse_date(data['source']),future_date(data['target']),data.get('days',1))
    ctx.respond(f'✅ {count} منو کپی شد.',keyboard(back='weekedit:0'))


def complete_capacity(ctx,data):
    m=ctx.session.get(MealMenu,data['menu_id'])
    service.save_menu(ctx.session,ctx.config,ctx.user,food_id=m.food_id,meal_date=m.meal_date,meal=m.meal,
        capacity=data['capacity'],menu_id=m.id,active=data['active']=='true')
    ctx.respond('ظرفیت و وضعیت به‌روزرسانی شد.',keyboard(back=f'mday:{m.meal_date}'))


FORMS['reserve']=Form('تأیید درخواست رزرو',(),complete_reserve)
FORMS['cancel_reservation']=Form('تأیید لغو رزرو',(),complete_cancel)
FORMS['collect']=Form('ثبت اعلام دریافت غذا',(),complete_collect)
FORMS['food']=Form('ثبت غذا و تعرفه گروه‌ها',food_fields,complete_food,Permission.MENU)
FORMS['food_delete']=Form('⚠️ حذف یا بایگانی غذا تأیید می‌شود؟', (), complete_food_delete, Permission.MENU, confirm_label='✅ بله، انجام بده')
DATE_FIELD=Field('day','📅 انتخاب تاریخ',lambda v,c:future_date(v).isoformat(),kind='date')
FOOD_FIELD=Field('food_id','🍽 انتخاب غذا از فهرست',choices=food_choices)
FORMS['menu_new']=Form('افزودن منو', (DATE_FIELD, FOOD_FIELD),complete_menu,Permission.MENU,preview=menu_preview)
FORMS['menu_edit']=Form('انتخاب غذا', (FOOD_FIELD,),complete_menu,Permission.MENU,preview=menu_preview)
FORMS['copy_menu']=Form('کپی منو', (Field('target','روز مقصد',lambda v,c:future_date(v).isoformat(),kind='date'),),complete_copy,Permission.MENU)
FORMS['copy_week']=Form('کپی هفته؛ منوهای مقصد نباید تکراری باشند',(),complete_copy,Permission.MENU)
FORMS['capacity']=Form('ظرفیت و وضعیت منو',(
    Field('capacity','تعداد غذا',lambda v,c:number(v,0,1000000)),Field('active','منو فعال باشد؟',choices=('true','false'))),complete_capacity,Permission.MENU)
FORMS['food_search']=Form('جستجوی غذا',(Field('query','بخشی از نام غذا'),),lambda c,d:show_foods(c,0,d['query']),Permission.MENU)


def show_foods(ctx, offset=0, query=''):
    ctx.route = f'foods:{offset}'
    require(ctx.session,ctx.config,ctx.user,Permission.MENU)
    ctx.guard=Permission.MENU
    rows=ctx.session.scalars(select(Food).where(Food.name.contains(query,autoescape=True)).order_by(Food.id).offset(offset).limit(11)).all()
    buttons=[('➕ افزودن غذا','foodnew'),('🔎 جستجو','foodsearch')]+[(f'{f.name} — {"فعال" if f.active else "آرشیو"}',f'foodedit:{f.id}') for f in rows[:10]]
    buttons += [(f'🗑 حذف / بایگانی {f.name}', f'fooddelete:{f.id}') for f in rows[:10]]
    if allowed(ctx.session,ctx.config,ctx.user,Permission.ROLES): buttons.append(('آرشیو غذاهای بدون سابقه','archiveunused'))
    ctx.respond('🍽 غذاها و تعرفه‌ها',keyboard(buttons+page_buttons(rows,'foods',offset),'admin',columns=2))


def weekly(ctx, offset=0, management=False):
    if management:
        require(ctx.session,ctx.config,ctx.user,Permission.MENU)
        ctx.guard=Permission.MENU
    first=week_start(today())+timedelta(weeks=offset)
    rows=ctx.session.execute(select(MealMenu,Food.name).join(Food).where(MealMenu.meal_date>=first,
        MealMenu.meal_date<first+timedelta(days=7),MealMenu.active,Food.active)).all()
    buttons=[]; lines=['📅 برنامه هفتگی']
    for i in range(7):
        day=first+timedelta(days=i)
        names=[f'{label(m.meal)}: {name}' for m,name in rows if m.meal_date==day]
        lines.append(date_label(day)+' — '+('، '.join(names) if names else 'بدون غذا'))
        buttons.append((date_label(day),f'{"mday" if management else "day"}:{day}'))
    prefix='weekedit' if management else 'week'
    if offset>0: buttons.append(('هفته قبل',f'{prefix}:{offset-1}'))
    buttons.append(('هفته بعد',f'{prefix}:{offset+1}'))
    if management:
        buttons.append(('➕ افزودن منو','menunew'))
        if first>=today(): buttons.append(('کپی هفته قبل به این هفته',f'copyweek:{first}'))
    ctx.respond('\n'.join(lines),keyboard(buttons,'admin' if management else 'home',columns=2))


def management_day(ctx, day):
    require(ctx.session,ctx.config,ctx.user,Permission.MENU)
    ctx.guard=Permission.MENU
    rows=ctx.session.scalars(select(MealMenu).where(MealMenu.meal_date==day).order_by(MealMenu.id)).all()
    buttons=[(f'{label(m.meal)}: {ctx.session.get(Food,m.food_id).name}',f'menuedit:{m.id}') for m in rows]
    if day>=today():
        buttons += [(f'افزودن {label(meal)}',f'addmeal:{day}:{meal}') for meal in Meal]
    buttons += [('کپی این روز',f'copyday:{day}'),('➕ افزودن غذا','foodnew')]
    ctx.respond(date_label(day),keyboard(buttons,'weekedit:0',columns=2))


def page_buttons(rows, prefix, offset):
    buttons = []
    if offset:
        buttons.append(("صفحه قبل", f"{prefix}:{max(0, offset - 10)}"))
    if len(rows) > 10:
        buttons.append(("صفحه بعد", f"{prefix}:{offset + 10}"))
    return buttons


def handle(ctx, action, text):
    parts = action.split(":") if action else []
    if not parts:
        return False
    if parts[:2] == ["menu", "dates"]:
        require_registered(ctx.user)
        offset = number(parts[2])
        rows = ctx.session.scalars(
            select(MealMenu.meal_date)
            .join(Food)
            .where(MealMenu.active, Food.active, MealMenu.meal_date >= first_bookable_day())
            .distinct()
            .order_by(MealMenu.meal_date)
            .offset(offset)
            .limit(11)
        ).all()
        buttons = [(date_label(day), f"day:{day}") for day in rows[:10]]
        ctx.respond(
            "🍽 رزرو غذا\n\n📅 لطفاً تاریخ موردنظر را انتخاب کنید." if rows else "منوی قابل رزروی وجود ندارد.",
            keyboard(buttons + page_buttons(rows, "menu:dates", offset) + [('❌ انصراف', 'cancel')]),
        )
    elif parts[0] == "day":
        require_registered(ctx.user)
        day = parse_date(parts[1])
        meals = ctx.session.scalars(
            select(MealMenu.meal)
            .join(Food)
            .where(
                MealMenu.meal_date == day,
                MealMenu.active,
                Food.active,
                MealMenu.meal_date >= first_bookable_day(),
            )
            .distinct()
        ).all()
        ctx.respond(
            fmt(day, ctx.config.tz) + " — انتخاب وعده",
            keyboard(
                [(label(meal), f"meal:{day}:{meal}:0") for meal in meals],
                "menu:dates:0",
            ),
        )
    elif parts[0] == "meal":
        require_registered(ctx.user)
        day, meal, offset = parse_date(parts[1]), Meal(parts[2]), number(parts[3])
        rows = ctx.session.scalars(
            select(MealMenu)
            .join(Food)
            .where(
                MealMenu.meal_date == day,
                MealMenu.meal == meal,
                MealMenu.active,
                Food.active,
                MealMenu.meal_date >= first_bookable_day(),
            )
            .order_by(MealMenu.id)
            .offset(offset)
            .limit(11)
        ).all()
        buttons = [
            (
                f"{ctx.session.get(Food, m.food_id).name}",
                f"item:{m.id}",
            )
            for m in rows[:10]
        ]
        ctx.respond(
            "غذا را انتخاب کنید.",
            keyboard(
                buttons + page_buttons(rows, f"meal:{day}:{meal}", offset), f"day:{day}"
            ),
        )
    elif parts[0] == "item":
        require_registered(ctx.user)
        m = ctx.session.get(MealMenu, number(parts[1], 1))
        if not m or not m.active or not ctx.session.get(Food, m.food_id).active:
            raise DomainError("منو پیدا نشد.")
        summary = (
            f"{ctx.session.get(Food, m.food_id).name}\n{fmt(m.meal_date, ctx.config.tz)} — {label(m.meal)}\n"
            f"قیمت گروه شما: {money(service.quote(ctx.session, ctx.user, m))}\nظرفیت باقی‌مانده: {m.capacity - m.reserved_count}\n"
            f"⏰ مهلت رزرو این غذا تا ساعت ۲۳:۰۰ روز قبل است.\n{fmt(deadline(m.meal_date),ctx.config.tz)}"
        )
        start(ctx, "reserve", {"menu_id": m.id, "expected_amount": service.quote(ctx.session,ctx.user,m), "summary": summary})
    elif parts[0] == "mine":
        offset = number(parts[1])
        rows = ctx.session.scalars(
            select(Reservation)
            .where(Reservation.user_id == ctx.user.id)
            .order_by(Reservation.id.desc())
            .offset(offset)
            .limit(11)
        ).all()
        buttons = [
            (f"رزرو {r.id} — {label(r.status)}", f"rv:{r.id}") for r in rows[:10]
        ]
        ctx.respond(
            "رزروهای شما" if rows else "هنوز رزروی ندارید.",
            keyboard(buttons + page_buttons(rows, "mine", offset)),
        )
    elif parts[0] == "rv":
        show_reservation(ctx, number(parts[1], 1))
    elif parts[0] in {"rcancel", "collect"}:
        row = service.owned(ctx.session, ctx.user, number(parts[1], 1))
        summary = reservation_text(ctx, row)
        if parts[0] == "collect":
            summary += "\nاین ثبت صرفاً اعلام دریافت توسط شماست و به معنی تأیید مستقل تحویل نیست."
        start(
            ctx,
            "collect" if parts[0] == "collect" else "cancel_reservation",
            {"reservation_id": row.id, "summary": summary},
        )
    elif parts[0] == 'foods':
        show_foods(ctx,number(parts[1]))
    elif parts[0] == 'foodsearch':
        start(ctx,'food_search')
    elif parts[0] in {'foodnew','foodedit'}:
        start(ctx,'food',{'food_id':number(parts[1],1)} if len(parts)>1 else {})
    elif parts[0] == 'fooddelete':
        food, counts, operation, stamp = service.food_removal_plan(ctx.session, ctx.config, ctx.user, number(parts[1], 1))
        start(ctx, 'food_delete', {'food_id':food.id, 'fingerprint':stamp,
              'summary':food.name + '\n' + tariffs(ctx, food.id)
                        + f'\nمنوها: {counts["menus"]} | رزروها: {counts["reservations"]} | پرداخت‌ها: {counts["payments"]}\n'
                        + ('غذا و منوها بایگانی می‌شوند؛ اطلاعات گذشته حفظ می‌شوند.' if operation == 'archive' else 'این غذا سابقهٔ منو و رزرو ندارد و حذف می‌شود.')})
    elif parts[0] in {'menus','weekedit','week'}:
        weekly(ctx,number(parts[1],0,52),parts[0]!='week')
    elif parts[0] == 'menunew':
        start(ctx,'menu_new')
    elif parts[0] == 'mday':
        management_day(ctx,parse_date(parts[1]))
    elif parts[0] == 'addmeal':
        start(ctx,'menu_edit',{'day':future_date(parts[1]).isoformat(),'meal':Meal(parts[2]).value})
    elif parts[0] == 'menuedit':
        require(ctx.session,ctx.config,ctx.user,Permission.MENU)
        m=ctx.session.get(MealMenu,number(parts[1],1))
        if not m: raise DomainError('منو پیدا نشد.')
        ctx.respond(f'{date_label(m.meal_date)} — {label(m.meal)}\n'+ctx.session.get(Food,m.food_id).name+'\n'+tariffs(ctx,m.food_id),
            keyboard([('تغییر غذا',f'changefood:{m.id}'),('ظرفیت / غیرفعال‌سازی',f'capacity:{m.id}')],f'mday:{m.meal_date}'))
    elif parts[0] in {'changefood','capacity'}:
        require(ctx.session,ctx.config,ctx.user,Permission.MENU)
        m=ctx.session.get(MealMenu,number(parts[1],1))
        if not m: raise DomainError('منو پیدا نشد.')
        start(ctx,'menu_edit' if parts[0]=='changefood' else 'capacity',{'menu_id':m.id,'day':m.meal_date.isoformat(),'meal':m.meal.value,'capacity':m.capacity})
    elif parts[0] == 'copyday':
        start(ctx,'copy_menu',{'source':parts[1]})
    elif parts[0] == 'copyweek':
        target=future_date(parts[1])
        start(ctx,'copy_week',{'source':(target-timedelta(days=7)).isoformat(),'target':target.isoformat(),'days':7,'summary':date_label(target)})
    else:
        return False
    return True
