"""Durable single-message navigation, using the existing transactional outbox."""

import secrets
import logging
from copy import deepcopy
from datetime import datetime, timedelta
from sqlalchemy import select

from bale_api import BaleError
from keyboards import keyboard
from models import Conversation, Navigation, Outbox, Setting, utcnow
from database import put_setting
from permissions import DomainError, require

STALE = '⚠️ این منو دیگر فعال نیست. لطفاً از منوی جدید استفاده کنید.'
TTL = timedelta(minutes=30)
log = logging.getLogger('selfunibot.navigation')
COMMANDS = frozenset({'/start', '/myid', '/admin', '/cancel'})
READ_ROUTES = frozenset({'home', 'admin', 'profile', 'menu', 'day', 'meal', 'mine',
    'rv', 'foods', 'menus', 'weekedit', 'week', 'mday', 'menuedit', 'pay', 'queue',
    'review', 'cards', 'mypayments', 'history', 'refunds', 'tickets', 'ticket',
    'financial', 'reports', 'edituser', 'roles', 'groups', 'roleview', 'roleusers', 'managerusers',
    'kitchen', 'users', 'pendingusers', 'user', 'legacyusers', 'settings', 'reservations', 'ar', 'audit', 'delivery', 'reservationrangeview',
    'filelist', 'filemanager', 'filedates', 'storage', 'database', 'cleanperiods',
    'reportdates', 'foodreport', 'reservationreport'})


def cleanup_candidate(event):
    text = event.get('text')
    message = event['message']
    # Text is disposable only AFTER processing commits. Preserve media evidence.
    return (not event.get('callback_id') and isinstance(text, str)
            and type(message.get('message_id')) is int
            and not any(message.get(k) for k in ('photo', 'document', 'video', 'audio', 'voice', 'animation', 'sticker')))


def set_tail(session, user_id, value):
    put_setting(session, f'nav_tail:{user_id}', value)


def at_tail(session, user_id):
    row = session.get(Setting, f'nav_tail:{user_id}')
    return row is not None and row.value is True


def unavailable(session, method, chat_id):
    return session.get(Setting, f'nav_disabled:{method}:{chat_id}') is not None


def record_limitation(db, method, chat_id, error):
    # Store only capability flags, never API descriptions or token-bearing URLs.
    log.warning('navigation_api_failure method=%s code=%s', method, error.code)
    if error.unsupported or error.code in {403, 405, 501}:
        with db.transaction() as s:
            put_setting(s, f'nav_disabled:{method}:{chat_id}', True)


async def delete_once(api, db, chat_id, message_id):
    with db.transaction() as s:
        if unavailable(s, 'deleteMessage', chat_id):
            return False
    try:
        result = await api.call('deleteMessage', chat_id=chat_id, message_id=message_id)
        if result is True:
            return True
        log.warning('navigation_delete_unconfirmed')
        return False
    except BaleError as error:
        record_limitation(db, 'deleteMessage', chat_id, error)
        return False


async def cleanup_user_message(api, db, chat_id, message_id):
    """Called from committed outbox jobs only, never before input persistence."""
    return await delete_once(api, db, chat_id, message_id)


async def retire(api, db, chat_id, message_id):
    if await delete_once(api, db, chat_id, message_id):
        return
    with db.transaction() as s:
        if unavailable(s, 'editMessageReplyMarkup', chat_id):
            return
    try:
        await api.call('editMessageReplyMarkup', chat_id=chat_id, message_id=message_id,
                       reply_markup={'inline_keyboard': []})
    except BaleError as error:
        if not error.unchanged:
            record_limitation(db, 'editMessageReplyMarkup', chat_id, error)


def get(ctx):
    row = ctx.session.get(Navigation, ctx.user.id)
    if row is None:
        row = Navigation(user_id=ctx.user.id, view={}, history=[])
        ctx.session.add(row)
        ctx.session.flush()
    return row


def check_access(ctx, view):
    if view.get('permission'):
        require(ctx.session, ctx.config, ctx.user, view['permission'])
    if view.get('ticket_id'):
        from services.ticket_service import accessible
        accessible(ctx.session, ctx.config, ctx.user, view['ticket_id'])


def resolve(ctx, data):
    """Only buttons actually issued for this user and this message are executable."""
    if data.startswith('notice:'):
        from services.common import number
        job = ctx.session.get(Outbox,number(data.split(':')[1],1))
        if (not job or job.method!='sendMessage' or not job.sent_at or job.failed
            or job.payload.get('chat_id')!=ctx.user.chat_id or not ctx.can_edit
            or job.payload.get('_delivered_message_id')!=ctx.message_id):
            raise DomainError(STALE)
        if job.ticket_id:
            from services.ticket_service import accessible
            accessible(ctx.session,ctx.config,ctx.user,job.ticket_id)
        action = job.payload.get('_open')
        if not action or action.split(':')[0] not in {'ticket','rv','mine','home','storage','pendingusers'}:
            raise DomainError(STALE)
        if action == 'storage':
            from permissions import Permission
            require(ctx.session, ctx.config, ctx.user, Permission.SETTINGS)
        if action == 'pendingusers:0':
            from permissions import Permission
            require(ctx.session, ctx.config, ctx.user, Permission.USERS)
        return action
    row = get(ctx)
    if row.updated_at + TTL <= utcnow():
        raise DomainError(STALE)
    action = row.view.get('actions', {}).get(data)
    if action is None:
        raise DomainError(STALE)
    # A response may be lost after Bale accepted sendMessage. An authenticated
    # click on its unguessable current token recovers the otherwise unknown ID.
    if row.message_id is None and ctx.can_edit:
        row.message_id = ctx.message_id
    if row.message_id != ctx.message_id or not ctx.can_edit:
        raise DomainError(STALE)
    check_access(ctx, row.view)
    return action


def form_snapshot(ctx):
    state = ctx.session.get(Conversation, ctx.user.id)
    if not state or state.expires_at <= utcnow():
        return None
    return {'flow': state.flow, 'data': deepcopy(state.data),
            'expires_at': state.expires_at.isoformat()}


def show(ctx, text, markup=None, *, remember=True, page=0):
    row = get(ctx)
    form = form_snapshot(ctx)
    history = list(row.history)
    if row.updated_at + TTL <= utcnow():
        history = []
    if not form:
        # Completed/cancelled confirmations can never be resurrected with Back.
        history = [v for v in history if not v.get('form')]
    if remember and row.view.get('text') and (form or not row.view.get('form')) and not (
        ctx.route and ctx.route == row.view.get('route') and not form
    ):
        history.append(deepcopy(row.view))
    row.history = history[-25:]
    markup = deepcopy(markup or keyboard())
    pages = [text[i:i+3300] for i in range(0, len(text), 3300)] or ['خانه']
    page = min(max(0, page), len(pages)-1)
    shown_markup = deepcopy(markup)
    if len(pages) > 1:
        paging = []
        if page:
            paging.append({'text': 'متن قبلی', 'callback_data': f'np:{page-1}'})
        if page+1 < len(pages):
            paging.append({'text': 'ادامه متن', 'callback_data': f'np:{page+1}'})
        shown_markup['inline_keyboard'].insert(0, paging)
    token = secrets.token_hex(8)
    actions = {}
    for buttons in shown_markup['inline_keyboard']:
        for button in buttons:
            if 'callback_data' in button:
                code = f'n:{token}:{len(actions)}'
                actions[code] = button['callback_data']
                button['callback_data'] = code
    row.view = {'text': text, 'markup': markup, 'actions': actions, 'token': token,
                'page': page, 'form': form, 'permission': ctx.guard,
                'ticket_id': ctx.ticket_guard, 'route': ctx.route if not form else None}
    row.updated_at = utcnow()
    pending = Outbox(method='navigation', actor_id=ctx.user.id,
        permission=ctx.guard, ticket_id=ctx.ticket_guard,
        payload={'chat_id': ctx.user.chat_id, 'text': pages[page] +
                 (f'\n\n{page+1} / {len(pages)}' if len(pages)>1 else ''),
                 'reply_markup': shown_markup, 'token': token})
    # Keep legacy metadata names for queued jobs; they now cover all plain text.
    if ctx.command_id is not None:
        pending.payload = {**pending.payload, '_command_id': ctx.command_id}
    # A superseded /start must also wait for a successfully displayed page.
    start_ids = []
    for previous in ctx.session.scalars(select(Outbox).where(
        Outbox.actor_id == ctx.user.id, Outbox.method == 'navigation',
        Outbox.sent_at.is_(None), Outbox.failed.is_(False)
    ).order_by(Outbox.id)):
        start_ids.extend(previous.payload.get('_start_ids', []))
    if ctx.start_command and ctx.command_id is not None:
        start_ids.append(ctx.command_id)
        pending.payload = {**pending.payload, '_start': True}
    if start_ids:
        pending.payload = {**pending.payload, '_start_ids': list(dict.fromkeys(start_ids))}
    if ctx.media_job_id is not None:
        pending.payload = {**pending.payload, '_after_media':ctx.media_job_id, '_force_bottom':True}
        media = ctx.session.get(Outbox, ctx.media_job_id)
        media.payload = {**media.payload, '_navigation_token':token}
        ctx.media_job_id = None
    ctx.session.add(pending)


def reset(ctx):
    row = get(ctx)
    row.history, row.view = [], {}


def move(ctx, *, cancel=False):
    from states import clear, prompt
    from handlers.users import home
    row = get(ctx)
    history = list(row.history) if row.updated_at + TTL > utcnow() else []
    if cancel:
        while history and history[-1].get('form'):
            history.pop()
    clear(ctx)
    if not history:
        home(ctx)
        return
    view = history.pop()
    check_access(ctx, view)
    row.history = history
    ctx.guard, ctx.ticket_guard = view.get('permission'), view.get('ticket_id')
    ctx.remember = False
    if view.get('route'):
        from handlers import dispatch
        dispatch(ctx, action=view['route'])
        return
    state = view.get('form')
    if state:
        expires = datetime.fromisoformat(state['expires_at'])
        if expires <= utcnow():
            home(ctx)
            return
        conversation = Conversation(user_id=ctx.user.id, flow=state['flow'],
                                    data=deepcopy(state['data']), expires_at=expires)
        if conversation.flow == 'register':
            conversation.data.pop('contact_keyboard', None)
        ctx.session.add(conversation)
        ctx.session.flush()
        # Restore values, but issue fresh callbacks and current choices/prompts.
        ctx.remember = False
        if conversation.flow != 'receipt':
            prompt(ctx, conversation)
            return
    show(ctx, view['text'], view['markup'], remember=False, page=view.get('page', 0))


def handle(ctx, action):
    if action in {'back', 'cancel'}:
        move(ctx, cancel=action == 'cancel')
        return True
    if action and action.startswith('np:'):
        view = get(ctx).view
        check_access(ctx, view)
        ctx.guard, ctx.ticket_guard = view.get('permission'), view.get('ticket_id')
        ctx.route = view.get('route')
        show(ctx, view['text'], view['markup'], remember=False, page=int(action[3:]))
        return True
    return False


def error(ctx, message):
    """Validation errors replace the active page, retaining its controls and input."""
    from states import current, prompt
    from handlers.users import home
    ctx.remember = False
    state = current(ctx)
    if state and state.flow != 'receipt':
        try:
            ctx.error_text = message
            prompt(ctx, state)
            return
        except DomainError:
            ctx.error_text = message
            ctx.guard, ctx.ticket_guard = None, None
            # A changed form definition must not be restored from stale history.
            home(ctx)
            return
    row = get(ctx)
    if row.view.get('text'):
        try:
            check_access(ctx, row.view)
            ctx.guard, ctx.ticket_guard = row.view.get('permission'), row.view.get('ticket_id')
            ctx.route = row.view.get('route')
            # Avoid accumulating error prefixes after repeated invalid inputs.
            text = row.view['text'].split('\n\n────────\n\n')[-1]
            show(ctx, message+'\n\n────────\n\n'+text, row.view['markup'], remember=False)
            return
        except DomainError:
            pass
    ctx.guard, ctx.ticket_guard = None, None
    ctx.error_text = message
    home(ctx)


async def deliver(api, db, row_id, user_id, payload):
    """Edit first; on definitive rejection delete, then disable, then replace.

    Network/429/5xx errors during edits are retried by the outbox, never converted
    into new messages. Persist fallback progress so retries cannot delete the new UI.
    """
    command_id = payload.get('_command_id')
    start = payload.get('_start', False)
    after_media = payload.get('_after_media')
    payload = {k: v for k, v in payload.items() if k != 'token' and not k.startswith('_')}
    with db.transaction() as s:
        nav = s.get(Navigation, user_id)
        message_id = nav.message_id
        row = s.get(Outbox, row_id)
        replacing = row.payload.get('_replace', False)
        sending = row.payload.get('_sending', False)
        command_done = row.payload.get('_command_done', False)
        force_bottom = row.payload.get('_force_bottom', False)
        edit_disabled = unavailable(s, 'editMessageText', payload['chat_id'])
        if start:
            # Opening the bot must produce a new visible message. A successful
            # edit of cached history does not establish a fresh startup screen.
            force_bottom = True
            if type(message_id) is not int or message_id == command_id:
                message_id = None
    if sending:
        raise BaleError(0, ambiguous=True)
    if command_id is not None and not command_done and not start:
        removed = await cleanup_user_message(api, db, payload['chat_id'], command_id)
        with db.transaction() as s:
            force_bottom = force_bottom or not removed or not at_tail(s, user_id)
            row = s.get(Outbox, row_id)
            row.payload = {**row.payload, '_command_done': True, '_force_bottom': force_bottom}
    if message_id is not None and not replacing:
        if not force_bottom and not edit_disabled:
            try:
                result = await api.call('editMessageText', message_id=message_id, **payload)
                if start and (result is None or result is False):
                    raise BaleError(400)
                return message_id
            except BaleError as exc:
                if exc.unchanged:
                    return message_id
                if exc.code not in {400, 403, 404, 405, 501} and not exc.unsupported:
                    raise
                record_limitation(db, 'editMessageText', payload['chat_id'], exc)
        if start or after_media:
            # Keep the old menu until the replacement is confirmed and tracked.
            with db.transaction() as s:
                row = s.get(Outbox, row_id)
                row.payload = {**row.payload, '_start_retire_id': message_id}
        else:
            await retire(api, db, payload['chat_id'], message_id)
            with db.transaction() as s:
                row = s.get(Outbox, row_id)
                row.payload = {**row.payload, '_replace': True}
                s.get(Navigation, user_id).message_id = None
    with db.transaction() as s:
        row = s.get(Outbox, row_id)
        row.payload = {**row.payload, '_sending': True}
    try:
        result = await api.call('sendMessage', **payload)
    except BaleError as exc:
        # Unknown send outcome: blind retries could create duplicate menus.
        if exc.code == 0 or 500 <= exc.code < 600:
            exc.ambiguous = True
        else:
            with db.transaction() as s:
                row = s.get(Outbox, row_id)
                row.payload = {**row.payload, '_sending': False}
        raise
    if not isinstance(result, dict) or type(result.get('message_id')) is not int:
        raise BaleError(0, ambiguous=True)
    with db.transaction() as s:
        set_tail(s, user_id, True)
    return result['message_id']


async def finish_start(api, db, row_id, user_id, message_id):
    """Only called after successful menu delivery and active-ID persistence."""
    with db.transaction() as s:
        payload = dict(s.get(Outbox, row_id).payload)
    for command_id in payload.get('_start_ids', []):
        if command_id == message_id:
            continue  # Never delete the active menu, even with corrupt old IDs.
        removed = await cleanup_user_message(api, db, payload['chat_id'], command_id)
        if not removed and not payload.get('_sending'):
            with db.transaction() as s:
                set_tail(s, user_id, False)
    old_id = payload.get('_start_retire_id')
    if old_id is not None and old_id != message_id:
        await retire(api, db, payload['chat_id'], old_id)
