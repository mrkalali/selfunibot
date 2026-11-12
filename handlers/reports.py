"""Date-first reports; all dates and weekdays use Asia/Tehran."""
import csv
from collections import Counter, defaultdict
from datetime import timedelta
from io import StringIO

from sqlalchemy import select

from database import get_setting
from handlers.food import page_buttons
from keyboards import keyboard
from models import MealMenu, Outbox, ReservationStatus as RS
from permissions import DomainError, Permission, allowed, require
from services import admin_service as service
from services.common import date_label, label, number, parse_date, today
from states import FORMS, Field, Form, start


def permission(kind):
    if kind not in {'food','reservations'}:
        raise DomainError('نوع گزارش معتبر نیست.')
    return Permission.KITCHEN if kind == 'food' else Permission.RESERVATIONS


def dates(ctx, kind, offset=0):
    require(ctx.session,ctx.config,ctx.user,permission(kind))
    ctx.guard = permission(kind)
    ctx.route = f'reportdates:{kind}:{offset}'
    route = 'foodreport' if kind == 'food' else 'reservationreport'
    dates = ctx.session.scalars(select(MealMenu.meal_date).distinct().order_by(MealMenu.meal_date.desc()).offset(offset).limit(11)).all()
    shortcuts = [(title, today()+timedelta(days=days)) for title,days in [('امروز',0),('دیروز',-1),('فردا',1),('دو روز قبل',-2),('سه روز قبل',-3)]]
    buttons = [(f'{title} — {date_label(day)}', f'{route}:{day}') for title,day in shortcuts]
    buttons += [(f'تاریخ موجود: {date_label(day)}',f'{route}:{day}') for day in dates[:10] if day not in [d for _,d in shortcuts]]
    buttons += [('تاریخ دلخواه', f'reportcustom:{kind}')]
    buttons += page_buttons(dates, f'reportdates:{kind}', offset)
    ctx.respond('📅 تاریخ آمار غذا را انتخاب کنید.' if kind=='food' else '📅 تاریخ گزارش رزرو را انتخاب کنید.', keyboard(buttons))


def day_buttons(kind, day):
    route = 'foodreport' if kind == 'food' else 'reservationreport'
    return [('روز قبل',f'{route}:{day-timedelta(days=1)}'), ('روز بعد',f'{route}:{day+timedelta(days=1)}'),
            ('انتخاب تاریخ دیگر',f'reportdates:{kind}:0')]


def summary(counts):
    return (f"کل: {counts['total']} | تأییدشده (شامل تحویل): {counts['confirmed']}\n"
            f"منتظر: {counts['pending']} | لغوشده: {counts['cancelled']} | منقضی: {counts['expired']}\n"
            f"تحویل‌شده: {counts['collected']} | تحویل‌نشدهٔ تأییدشده: {counts['uncollected']}")


def food(ctx, day):
    rows = service.food_statistics(ctx.session,ctx.config,ctx.user,day)
    ctx.guard, ctx.route = Permission.KITCHEN, f'foodreport:{day}'
    groups = defaultdict(lambda:{'statuses':Counter(), 'groups':Counter(), 'gender':Counter()})
    for mid,name,meal,status,group,category,gender,count in rows:
        entry = groups[(mid,name,meal)]
        entry['statuses'][status] += count
        if count:
            entry['groups'][group or label(category)] += count
            entry['gender'][gender] += count
    lines = [f'📊 آمار غذا — {date_label(day)}', summary(service.reservation_counts(ctx.session,day))]
    gender_allowed = allowed(ctx.session,ctx.config,ctx.user,Permission.GENDER) and get_setting(ctx.session,ctx.config,'gender_reports')
    for (_,name,meal),entry in groups.items():
        c = entry['statuses']
        lines.append(f"\n{name} | {label(meal)}\n" + summary({'total':sum(c.values()),
            'confirmed':c[RS.CONFIRMED]+c[RS.COLLECTED], 'pending':c[RS.PENDING_PAYMENT]+c[RS.PAYMENT_REVIEW],
            'cancelled':c[RS.CANCELLED], 'expired':c[RS.EXPIRED], 'collected':c[RS.COLLECTED], 'uncollected':c[RS.CONFIRMED]}))
        lines.append('گروه‌ها (کل رزرو): ' + '، '.join(f'{k}: {v}' for k,v in entry['groups'].items()))
        if gender_allowed:
            lines.append('، '.join(f'{label(k)}: {v}' for k,v in entry['gender'].items()))
    lines.append('تحویل بر اساس اعلام کاربر/ثبت مسئول است. سوابق آرشیوی نیز در آمار حفظ می‌شوند.')
    ctx.respond('\n'.join(lines), keyboard(day_buttons('food',day)))


def reservations(ctx, day, offset=0):
    rows = service.reservation_report(ctx.session,ctx.config,ctx.user,day,offset)
    ctx.guard, ctx.route = Permission.RESERVATIONS, f'reservationreport:{day}:{offset}'
    lines = [f'📋 گزارش رزرو — {date_label(day)}', summary(service.reservation_counts(ctx.session,day))]
    for r,u,m,p,name in rows[:10]:
        lines.append(f'\n#{r.id} — {u.first_name} {u.last_name}\nشناسه دانشجویی/پرسنلی: {u.identity_number or "ثبت نشده"}\n'
            f'گروه: {r.group_name or label(r.category)} | {r.food_name or name} | {label(m.meal)}\n'
            f'رزرو: {label(r.status)} | پرداخت: {label(p.status) if p else "بدون تراکنش / رایگان"}\n'
            f'تحویل: {"ثبت‌شده" if r.status == RS.COLLECTED else "ثبت نشده"}')
    if not rows:
        lines.append('رزروی در این صفحه وجود ندارد.')
    buttons = [(f'جزئیات رزرو {r.id}',f'ar:{r.id}') for r,*_ in rows[:10]]
    buttons += page_buttons(rows,f'reservationreport:{day}',offset)
    buttons += [('دریافت CSV', f'reservationcsv:{day}')] + day_buttons('reservations',day)
    ctx.respond('\n'.join(lines),keyboard(buttons))


def export(ctx, day):
    rows = service.reservation_report(ctx.session,ctx.config,ctx.user,day,limit=5001)
    if len(rows)>5000:
        raise DomainError('خروجی این روز بیش از ۵۰۰۰ ردیف است؛ از گزارش صفحه‌بندی‌شده استفاده کنید.')
    stream = StringIO(newline='')
    writer = csv.writer(stream)
    writer.writerow(['شماره رزرو','تاریخ','نام','شماره دانشگاهی','گروه','غذا','وضعیت رزرو','وضعیت پرداخت','تحویل'])
    for r,u,m,p,name in rows:
        values = [r.id,date_label(day),f'{u.first_name} {u.last_name}',u.identity_number or '',r.group_name or label(r.category),
                  r.food_name or name,label(r.status),label(p.status) if p else 'بدون تراکنش',r.status==RS.COLLECTED]
        # Treat user-controlled spreadsheet values as text, never formulas.
        writer.writerow(["'"+v if isinstance(v,str) and v.lstrip().startswith(('=','+','-','@')) else v for v in values])
    ctx.session.add(Outbox(method='sendDocument', payload={'chat_id':ctx.user.chat_id,
        '_csv_text':stream.getvalue(), '_csv_name':f'reservations-{day}.csv'},
        actor_id=ctx.user.id, permission=Permission.RESERVATIONS))
    ctx.guard = Permission.RESERVATIONS
    ctx.respond(f'خروجی {len(rows)} رزرو در صف ارسال قرار گرفت.', keyboard(day_buttons('reservations',day)))


def range_report(ctx, first, last):
    users, count = service.reservation_range(ctx.session, ctx.config, ctx.user, first, last)
    ctx.guard, ctx.route = Permission.RESERVATIONS, f'reservationrangeview:{first}:{last}'
    ctx.respond(f'📊 گزارش رزرو در بازه زمانی\nاز {date_label(parse_date(first))} تا {date_label(parse_date(last))}\n'
                f'کاربران یکتا: {users}\nرزروهای معتبر: {count}\nرزرو لغوشده و منقضی‌شده محاسبه نشده است.'
                + ('\nدر این بازه رزرو معتبری وجود ندارد.' if not count else ''),
                keyboard([('انتخاب بازه دیگر', 'reservationrange')]))


FORMS['reservation_range'] = Form('📊 گزارش رزرو در بازه زمانی', (
    Field('first', '📅 تاریخ شروع', lambda v,c:parse_date(v).isoformat(), kind='date'),
    Field('last', '📅 تاریخ پایان', lambda v,c:parse_date(v).isoformat(), kind='date'),
), lambda c,d:range_report(c,d['first'],d['last']), Permission.RESERVATIONS)


for kind in ('food','reservations'):
    FORMS[f'report_{kind}'] = Form('تاریخ گزارش',
        (Field('day','📅 انتخاب تاریخ',lambda v,c:parse_date(v).isoformat(),kind='date'),),
        lambda c,d: food(c,parse_date(d['day'])) if d['kind']=='food' else reservations(c,parse_date(d['day'])), permission(kind), confirm=False)


def handle(ctx, action, text):
    parts = action.split(':') if action else []
    if not parts:
        return False
    if parts[0] == 'reservationrange':
        start(ctx, 'reservation_range')
    elif parts[0] == 'reservationrangeview':
        range_report(ctx, parts[1], parts[2])
    elif parts[0] == 'reportdates':
        dates(ctx,parts[1],number(parts[2]))
    elif parts[0] == 'reportcustom':
        permission(parts[1])
        start(ctx,f'report_{parts[1]}',{'kind':parts[1]})
    elif parts[0] == 'foodreport':
        food(ctx,parse_date(parts[1]))
    elif parts[0] == 'reservationreport':
        reservations(ctx,parse_date(parts[1]),number(parts[2]) if len(parts)>2 else 0)
    elif parts[0] == 'reservationcsv':
        export(ctx,parse_date(parts[1]))
    else:
        return False
    return True
