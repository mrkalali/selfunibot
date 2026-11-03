"""Durable single-message navigation, using the existing transactional outbox."""

import secrets
from copy import deepcopy
from datetime import datetime, timedelta

from bale_api import BaleError
from keyboards import keyboard
from models import Conversation, Navigation, Outbox, utcnow
from permissions import DomainError, require

STALE = '⚠️ این منو دیگر فعال نیست. لطفاً از منوی جدید استفاده کنید.'
TTL = timedelta(minutes=30)
READ_ROUTES = frozenset({'home', 'admin', 'profile', 'menu', 'day', 'meal', 'mine',
    'rv', 'foods', 'menus', 'weekedit', 'week', 'mday', 'menuedit', 'pay', 'queue',
    'review', 'cards', 'mypayments', 'history', 'refunds', 'tickets', 'ticket',
    'financial', 'reports', 'edituser', 'roles', 'groups', 'roleview', 'roleusers',
    'kitchen', 'users', 'user', 'settings', 'reservations', 'ar', 'audit', 'delivery'})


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
    ctx.session.add(Outbox(method='navigation', actor_id=ctx.user.id,
        permission=ctx.guard, ticket_id=ctx.ticket_guard,
        payload={'chat_id': ctx.user.chat_id, 'text': pages[page] +
                 (f'\n\n{page+1} / {len(pages)}' if len(pages)>1 else ''),
                 'reply_markup': shown_markup, 'token': token}))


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
    payload = dict(payload)
    payload.pop('token')
    with db.transaction() as s:
        nav = s.get(Navigation, user_id)
        message_id = nav.message_id
        row = s.get(Outbox, row_id)
        replacing = row.payload.get('_replace', False)
        sending = row.payload.get('_sending', False)
    payload.pop('_replace', None)
    payload.pop('_sending', None)
    if sending:
        raise BaleError(0, ambiguous=True)
    if message_id is not None and not replacing:
        try:
            await api.call('editMessageText', message_id=message_id, **payload)
            return message_id
        except BaleError as exc:
            if exc.unchanged:
                return message_id
            if exc.code not in {400, 404, 405, 501}:
                raise
        try:
            await api.call('deleteMessage', chat_id=payload['chat_id'], message_id=message_id)
        except BaleError as exc:
            if exc.code not in {400, 403, 404, 405, 501}:
                raise
            try:
                await api.call('editMessageReplyMarkup', chat_id=payload['chat_id'],
                               message_id=message_id, reply_markup={'inline_keyboard': []})
            except BaleError as exc:
                if exc.code not in {400, 403, 404, 405, 501} and not exc.unchanged:
                    raise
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
    return result['message_id']
