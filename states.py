"""Persistent, expiring forms with nonce-bound confirmation and Back/Cancel."""

import secrets
from dataclasses import dataclass
from datetime import timedelta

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


@dataclass
class Form:
    title: str
    fields: tuple
    submit: object
    permission: object = None
    preview: object = None


FORMS = {}


def fields_for(form, ctx):
    return form.fields(ctx) if callable(form.fields) else form.fields


def choice_map(field, ctx):
    values = field.choices(ctx) if callable(field.choices) else field.choices
    return values if isinstance(values, dict) else {str(v):label(v) for v in values}


def clear(ctx):
    row = ctx.session.get(Conversation, ctx.user.id)
    if row:
        ctx.session.delete(row)
        ctx.session.flush()


def current(ctx):
    row = ctx.session.get(Conversation, ctx.user.id)
    if row and row.expires_at <= utcnow():
        clear(ctx)
        return None
    return row


def start(ctx, name, initial=None):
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
    prompt(ctx, row)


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
    buttons = []
    if step < len(fields):
        field = fields[step]
        text = form.title + "\n\n" + field.prompt
        choices = choice_map(field, ctx)
        page = data.get('page', 0)
        if field.kind == 'date':
            from services.common import today, date_label
            choices = {(today()+timedelta(days=i)).isoformat(): date_label(today()+timedelta(days=i)) for i in range(page*7, page*7+7)}
            text += '\nامروز و روزهای آینده؛ تاریخ دیگر را می‌توانید شمسی بنویسید.'
            buttons = [(v, f'fv:{nonce}:{step}:{k}') for k,v in choices.items()]
            buttons += [('هفته بعد', f'fp:{nonce}:{step}:{page+1}')]
        else:
            pairs = list(choices.items())
            buttons = [(v, f"fv:{nonce}:{step}:{k}") for k,v in pairs[page*10:page*10+10]]
            if len(pairs) > page*10+10:
                buttons.append(('گزینه‌های بعد', f'fp:{nonce}:{step}:{page+1}'))
        if page:
            buttons.append(('گزینه‌های قبل', f'fp:{nonce}:{step}:{page-1}'))
    else:
        lines = [form.title, "اطلاعات را بررسی و تأیید کنید:"]
        for f in fields:
            value = data['values'][f.key]
            display = choice_map(f, ctx).get(str(value), label(value))
            if f.kind == 'date':
                from services.common import parse_date, date_label
                display = date_label(parse_date(value))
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
        buttons.append(("تأیید", f"fo:{nonce}"))
    buttons.append(("❌ انصراف", "cancel"))
    ctx.respond(text, keyboard(buttons))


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
        data['page'] = number(callback.rsplit(':',1)[1], 0, 52)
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
        if choices or (field.kind == 'date' and callback):
            prefix = f"fv:{nonce}:{step}:"
            if not callback or not callback.startswith(prefix):
                return False
            value = callback[len(prefix) :]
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
    row.data = data
    row.expires_at = utcnow() + timedelta(minutes=30)
    prompt(ctx, row)
    return True
