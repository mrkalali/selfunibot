"""Persistent, expiring forms with nonce-bound confirmation and Back/Cancel."""

import secrets
from dataclasses import dataclass
from datetime import timedelta
import jdatetime

from keyboards import keyboard
from models import Conversation, utcnow
from permissions import DomainError, require
from services.common import clean, label


@dataclass
class Field:
    key: str
    prompt: str
    parser: object = None
    choices: tuple = ()
    kind: str = ''
    optional: bool = False
    past_only: bool = False


@dataclass
class Form:
    title: str
    fields: tuple
    submit: object
    permission: object = None
    preview: object = None
    confirm: bool = True
    confirm_label: str = 'تأیید'


FORMS = {}


def fields_for(form, ctx):
    return form.fields(ctx) if callable(form.fields) else form.fields


def choice_map(field, ctx):
    values = field.choices(ctx) if callable(field.choices) else field.choices
    return values if isinstance(values, dict) else {str(v):label(v) for v in values}


def clear(ctx):
    row = ctx.session.get(Conversation, ctx.user.id)
    if row:
        remove_contact_keyboard(ctx, row)
        ctx.session.delete(row)
        ctx.session.flush()


def remove_contact_keyboard(ctx, row):
    if row.flow == 'register' and row.data.get('contact_keyboard'):
        from database import enqueue
        enqueue(ctx.session, ctx.user.chat_id, 'ادامه با دکمه‌های فرم؛ صفحه‌کلید اشتراک شماره بسته شد.',
                {'remove_keyboard':True}, actor_id=ctx.user.id)
        row.data = {**row.data, 'contact_keyboard':False}


def current(ctx):
    row = ctx.session.get(Conversation, ctx.user.id)
    if row and row.expires_at <= utcnow():
        clear(ctx)
        return None
    return row


def start(ctx, name, initial=None, *, ready=False):
    form = FORMS[name]
    if form.permission:
        require(ctx.session, ctx.config, ctx.user, form.permission)
    clear(ctx)
    row = Conversation(
        user_id=ctx.user.id,
        flow=name,
        data={"values": initial or {}, "step": 0, "nonce": secrets.token_hex(5), 'version':2},
        expires_at=utcnow() + timedelta(minutes=30),
    )
    ctx.session.add(row)
    ctx.session.flush()
    row.data = {**row.data, 'fields':[f.key for f in fields_for(form,ctx)]}
    if ready:
        row.data = {**row.data, 'step':len(fields_for(form,ctx))}
    prompt(ctx, row)


def calendar(field, data):
    from services.common import today, date_label, week_start
    current_day = today()
    prefix = f"fp:{data['nonce']}:{data['step']}:"
    choose = f"fv:{data['nonce']}:{data['step']}:"
    def permitted(day):
        return not field.past_only or day <= current_day
    def button(day, title=''):
        return (title + date_label(day), choose+day.isoformat())
    buttons = [button(current_day,'امروز: ')]
    if field.past_only:
        buttons.append(button(current_day-timedelta(days=1),'دیروز: '))
    else:
        buttons += [button(current_day+timedelta(days=i),title) for i,title in ((1,'فردا: '),(2,'پس‌فردا: '))]
    month = data.get('date_month')
    if month:
        year, month_number = map(int, month.split('-'))
        first = jdatetime.date(year,month_number,1)
        next_month = jdatetime.date(year+(month_number==12),month_number%12+1,1)
        length = (next_month.togregorian()-first.togregorian()).days
        days = [first.togregorian()+timedelta(days=i) for i in range(length)]
        month_names = ('فروردین','اردیبهشت','خرداد','تیر','مرداد','شهریور','مهر','آبان','آذر','دی','بهمن','اسفند')
        heading = f'{month_names[month_number-1]} {year}'
        for delta,title in ((-1,'ماه قبل'),(1,'ماه بعد')):
            index = year*12+month_number-1+delta
            if 1 <= index//12 <= 3000:
                buttons.append((title,prefix+f'month,{index//12},{index%12+1}'))
        buttons.append(('نمایش هفته',prefix+'week,0'))
    else:
        page = data.get('date_week',0)
        first = week_start(current_day)+timedelta(weeks=page)
        days = [first+timedelta(days=i) for i in range(7)]
        heading = 'هفتهٔ ' + date_label(first)
        buttons += [('هفته قبل',prefix+f'week,{page-1}'),('هفته بعد',prefix+f'week,{page+1}')]
        jalali = jdatetime.date.fromgregorian(date=first)
        buttons.append(('🗓 انتخاب ماه',prefix+f'month,{jalali.year},{jalali.month}'))
    buttons += [button(day) for day in days if permitted(day)]
    if field.optional:
        buttons.append(('بدون محدودیت تاریخ',choose+'-'))
    return heading, buttons


def prompt(ctx, row):
    if row.flow not in FORMS:
        raise DomainError('این فرم منقضی شده است؛ دوباره از خانه شروع کنید.')
    form, data = FORMS[row.flow], row.data
    fields = fields_for(form, ctx)
    if data.get('version') != 2 or data.get('fields') != [f.key for f in fields]:
        raise DomainError('فرم تغییر کرده است؛ دوباره از خانه شروع کنید.')
    if form.permission:
        require(ctx.session, ctx.config, ctx.user, form.permission)
        ctx.guard = form.permission
    if "ticket_id" in data["values"]:
        from services.ticket_service import accessible

        accessible(ctx.session, ctx.config, ctx.user, data["values"]["ticket_id"])
        ctx.ticket_guard = data["values"]["ticket_id"]
    step, nonce = data["step"], data["nonce"]
    contact_step = row.flow == 'register' and step < len(fields) and fields[step].key == 'phone'
    if not contact_step:
        remove_contact_keyboard(ctx, row)
    buttons = []
    if step < len(fields):
        field = fields[step]
        text = form.title + "\n\n" + field.prompt
        choices = choice_map(field, ctx)
        page = data.get('page', 0)
        if field.kind == 'date':
            heading, buttons = calendar(field,data)
            text += '\n' + heading + '\nتاریخ را با دکمه انتخاب کنید.'
        else:
            pairs = list(choices.items())
            buttons = [(v, f"fv:{nonce}:{step}:{k}") for k,v in pairs[page*10:page*10+10]]
            if len(pairs) > page*10+10:
                buttons.append(('گزینه‌های بعد', f'fp:{nonce}:{step}:{page+1}'))
        if page and field.kind != 'date':
            buttons.append(('گزینه‌های قبل', f'fp:{nonce}:{step}:{page-1}'))
    else:
        lines = [form.title, "اطلاعات را بررسی و تأیید کنید:"]
        for f in fields:
            value = data['values'][f.key]
            display = choice_map(f, ctx).get(str(value), label(value))
            if f.kind == 'date':
                from services.common import parse_date, date_label
                display = date_label(parse_date(value)) if value else 'بدون محدودیت'
            if f.key == 'number':
                display = 'XXXX-XXXX-XXXX-' + str(value)[-4:]
            lines.append(
                f"{f.prompt.split(chr(10))[0]}: {display}"
            )
        if "summary" in data["values"]:
            lines.append(data["values"]["summary"])
        if form.preview:
            lines.append(form.preview(ctx, data['values']))
        text = "\n".join(lines)
        buttons.append((form.confirm_label, f"fo:{nonce}"))
        if len(fields)==1 and fields[0].kind=='date':
            buttons.append(('📅 انتخاب تاریخ دیگر',f'fb:{nonce}'))
    if row.flow == 'register':
        buttons.append(('🔄 ثبت‌نام از ابتدا', 'registerrestart'))
    buttons.append(("❌ انصراف", "cancel"))
    ctx.respond(text, keyboard(buttons, columns=2 if step<len(fields) and fields[step].kind=='date' else 1))
    if contact_step and not row.data.get('contact_keyboard'):
        from database import enqueue
        enqueue(ctx.session, ctx.user.chat_id, 'شماره را دستی بنویسید یا دکمهٔ اشتراک شمارهٔ خود را بزنید.',
                {'keyboard':[[{'text':'📱 اشتراک شمارهٔ من', 'request_contact':True}]]}, actor_id=ctx.user.id)
        row.data = {**row.data, 'contact_keyboard':True}


def handle(ctx, text, callback):
    row = current(ctx)
    if row is None or row.flow not in FORMS:
        return False
    form, data = FORMS[row.flow], dict(row.data)
    fields = fields_for(form, ctx)
    if data.get('version') != 2 or data.get('fields') != [f.key for f in fields]:
        raise DomainError('فرم یا فهرست گروه‌ها تغییر کرده است؛ انصراف را بزنید و دوباره وارد شوید.')
    if form.permission:
        require(ctx.session, ctx.config, ctx.user, form.permission)
    nonce, step = data["nonce"], data["step"]
    if callback and callback.startswith(f'fp:{nonce}:{step}:'):
        from services.common import number
        control = callback.rsplit(':',1)[1].split(',')
        if step < len(fields) and fields[step].kind=='date':
            if control[0]=='week' and len(control)==2 and control[1].lstrip('-').isdigit():
                page = int(control[1])
                if not -5200 <= page <= 5200:
                    raise DomainError('بازهٔ تقویم معتبر نیست.')
                data['date_week'],data['date_month'] = page,None
            elif control[0]=='month' and len(control)==3:
                year,month = number(control[1],1,3000),number(control[2],1,12)
                data['date_month'] = f'{year}-{month}'
            else:
                raise DomainError('دکمهٔ تقویم معتبر نیست.')
        else:
            data['page'] = number(control[0], 0, 52)
        row.data = data
        prompt(ctx,row)
        return True
    if callback == f"fb:{nonce}" and step:
        data["step"] -= 1
    elif callback == f"fo:{nonce}" and step == len(fields):
        # Clear first so submit may open a follow-on form without deleting it.
        clear(ctx)
        form.submit(ctx, data["values"])
        return True
    elif step < len(fields):
        field = fields[step]
        choices = choice_map(field, ctx)
        if choices or field.kind == 'date':
            prefix = f"fv:{nonce}:{step}:"
            if not callback or not callback.startswith(prefix):
                return False
            value = callback[len(prefix) :]
            if field.kind == 'date':
                from services.common import parse_date, today
                if value == '-' and not field.optional:
                    raise DomainError('انتخاب تاریخ الزامی است.')
                if value != '-' and field.past_only and parse_date(value)>today():
                    raise DomainError('تاریخ آینده برای پرداخت مجاز نیست.')
            if field.kind != 'date' and value not in choices:
                raise DomainError("گزینه معتبر نیست.")
        else:
            if callback or text is None:
                return False
            value = text
        value = field.parser(value, ctx) if field.parser else clean(value)
        data["values"] = {**data["values"], field.key: value}
        data["step"] += 1
    else:
        return False
    data['page'] = 0
    data.pop('date_month',None)
    data.pop('date_week',None)
    row.data = data
    row.expires_at = utcnow() + timedelta(minutes=30)
    if data['step']==len(fields) and not form.confirm:
        clear(ctx)
        form.submit(ctx,data['values'])
        return True
    prompt(ctx, row)
    return True
