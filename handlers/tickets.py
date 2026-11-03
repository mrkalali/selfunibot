from sqlalchemy import select

from handlers.food import page_buttons
from keyboards import keyboard
from models import Role, RoleName, TicketMessage, TicketStatus, User
from permissions import DomainError, Permission, allowed
from services import ticket_service as service
from services.common import clean, fmt, label, number
from states import FORMS, Field, Form, start


def complete_new(ctx, data):
    target = None
    if "bale_id" in data:
        user = ctx.session.scalar(select(User).where(User.bale_id == data["bale_id"]))
        if not user:
            raise DomainError(
                "کاربر پیدا نشد؛ مخاطب باید ابتدا ربات را شروع کرده باشد."
            )
        target = user.id
    ticket = service.create_ticket(
        ctx.session,
        ctx.config,
        ctx.user,
        data["department"],
        data["subject"],
        data["body"],
        data["priority"],
        target,
    )
    ctx.respond(
        f"تیکت {ticket.id} ثبت شد.",
        keyboard([("مشاهده تیکت", f"ticket:{ticket.id}:0")]),
    )


def complete_reply(ctx, data):
    service.reply(ctx.session, ctx.config, ctx.user, data["ticket_id"], data["body"])
    ctx.respond(
        "پاسخ ثبت شد.", keyboard([("مشاهده تیکت", f"ticket:{data['ticket_id']}:0")])
    )


def complete_status(ctx, data):
    service.set_status(
        ctx.session,
        ctx.config,
        ctx.user,
        data["ticket_id"],
        TicketStatus(data["status"]),
    )
    ctx.respond(
        "وضعیت تیکت به‌روزرسانی شد.",
        keyboard([("مشاهده تیکت", f"ticket:{data['ticket_id']}:0")]),
    )


TICKET_FIELDS = (
    Field("subject", "موضوع تیکت", lambda v, c: clean(v, 150, 3)),
    Field("priority", "اولویت", choices=("NORMAL", "HIGH")),
    Field("body", "متن پیام؛ حداکثر ۲۰۰۰ نویسه", lambda v, c: clean(v, 2000, 3)),
)
FORMS["ticket_new"] = Form(
    "تیکت جدید",
    (
        Field(
            "department",
            "بخش مقصد",
            choices=lambda c:{r.name:r.title for r in c.session.scalars(select(Role).where(Role.active)) if Permission.TICKETS in r.permissions or r.name=='SUPER_ADMIN'},
        ),
    )
    + TICKET_FIELDS,
    complete_new,
)
FORMS["ticket_contact"] = Form(
    "شروع مکاتبه با کاربر",
    (
        Field(
            "bale_id",
            "شناسه بله مخاطب؛ مخاطب با دستور /myid آن را دریافت می‌کند",
            lambda v, c: number(v, 1, 2**52),
        ),
        Field(
            "department",
            "ارسال از طرف بخش",
            choices=lambda c: tuple(
                sorted(service.departments(c.session, c.config, c.user))
            ),
        ),
    )
    + TICKET_FIELDS,
    complete_new,
    Permission.CONTACT,
)
FORMS["ticket_reply"] = Form(
    "پاسخ تیکت",
    (Field("body", "متن پاسخ", lambda v, c: clean(v, 2000)),),
    complete_reply,
)
FORMS["ticket_status"] = Form("تغییر وضعیت تیکت", (), complete_status)


def handle(ctx, action, text):
    parts = action.split(":") if action else []
    if not parts:
        return False
    if parts[0] == "tickets":
        assigned, offset = parts[1] == "assigned", number(parts[2])
        rows = service.list_tickets(ctx.session, ctx.config, ctx.user, assigned, offset)
        if assigned:
            ctx.guard = Permission.TICKETS
        buttons = [("تیکت جدید", "ticketnew")]
        if allowed(ctx.session, ctx.config, ctx.user, Permission.TICKETS):
            buttons.append(
                (
                    "تیکت‌های بخش من" if not assigned else "تیکت‌های شخصی من",
                    "tickets:assigned:0" if not assigned else "tickets:own:0",
                )
            )
        if allowed(ctx.session, ctx.config, ctx.user, Permission.CONTACT):
            buttons.append(("شروع مکاتبه با کاربر", "contact"))
        buttons += [
            (f"{t.id}: {t.subject} — {label(t.status)}", f"ticket:{t.id}:0")
            for t in rows[:10]
        ]
        ctx.respond(
            "تیکت‌های بخش" if assigned else "تیکت‌های شما",
            keyboard(buttons + page_buttons(rows, f"tickets:{parts[1]}", offset)),
        )
    elif parts[0] == "ticket":
        ticket = service.accessible(
            ctx.session, ctx.config, ctx.user, number(parts[1], 1)
        )
        # Deferred delivery re-checks this exact ticket, including department.
        ctx.ticket_guard = ticket.id
        offset = number(parts[2])
        messages = ctx.session.scalars(
            select(TicketMessage)
            .where(TicketMessage.ticket_id == ticket.id)
            .order_by(TicketMessage.id)
            .offset(offset)
            .limit(4)
        ).all()
        ctx.respond(
            f"تیکت {ticket.id} — {ticket.subject}\nبخش: {label(ticket.department)}\nوضعیت: {label(ticket.status)} | اولویت: {label(ticket.priority)}"
        )
        for m in messages[:3]:
            author = (
                "شما"
                if m.sender_id == ctx.user.id
                else ("کاربر" if m.sender_id == ticket.user_id else "مسئول بخش")
            )
            ctx.respond(f"{author} | {fmt(m.created_at, ctx.config.tz)}\n{m.body}")
        buttons = []
        if offset:
            buttons.append(("پیام‌های قبل", f"ticket:{ticket.id}:{max(0, offset - 3)}"))
        if len(messages) > 3:
            buttons.append(("پیام‌های بعد", f"ticket:{ticket.id}:{offset + 3}"))
        if ticket.status == TicketStatus.CLOSED:
            buttons.append(("بازگشایی", f"ts:{ticket.id}:OPEN"))
        else:
            buttons += [
                ("پاسخ", f"tr:{ticket.id}"),
                ("بستن تیکت", f"ts:{ticket.id}:CLOSED"),
            ]
            if ticket.department in service.departments(
                ctx.session, ctx.config, ctx.user
            ):
                buttons.append(("در حال پیگیری", f"ts:{ticket.id}:IN_PROGRESS"))
        ctx.respond("عملیات تیکت", keyboard(buttons, "tickets:own:0"))
    elif parts[0] in {"ticketnew", "contact"}:
        start(ctx, "ticket_new" if parts[0] == "ticketnew" else "ticket_contact")
    elif parts[0] in {"tr", "ts"}:
        ticket = service.accessible(
            ctx.session, ctx.config, ctx.user, number(parts[1], 1)
        )
        data = {
            "ticket_id": ticket.id,
            "summary": f"تیکت {ticket.id} — {ticket.subject}",
        }
        if parts[0] == "ts":
            data.update(status=parts[2], summary=f"تیکت {ticket.id}: {label(parts[2])}")
        start(ctx, "ticket_reply" if parts[0] == "tr" else "ticket_status", data)
    else:
        return False
    return True
