"""V11 receipts, button calendars, notification authorization and dormant AI."""
import ast
import asyncio
import hashlib
import sys
from datetime import timedelta
from io import BytesIO
from pathlib import Path

import httpx
import pytest
from PIL import Image
from sqlalchemy import func, select

from bale_api import BaleClient, BaleError, receipt_attachment
from conftest import actor
from database import enqueue, put_setting
from handlers import Context
from main import Application
from models import Conversation, Outbox, Payment, Receipt, ReservationGroup, Role, Ticket, TicketMessage, User, UserRole, utcnow
from permissions import DomainError
from services import admin_service as admin, ticket_service as tickets
from services.common import today, parse_date
from states import FORMS, start
from test_handlers import FakeAPI, callback
from test_navigation import UI
from test_v10 import upload_ui


def image_bytes(fmt):
    stream=BytesIO()
    Image.new('RGB',(32,24),'white').save(stream,fmt)
    return stream.getvalue()


def receipt_api(content):
    def mock(request):
        if request.url.path.endswith('getFile'):
            return httpx.Response(200,json={'ok':True,'result':{'file_path':'files/opaque','file_size':len(content)}})
        return httpx.Response(200,content=content)
    return BaleClient('123:test',transport=httpx.MockTransport(mock))


@pytest.mark.parametrize('fmt',['JPEG','PNG','WEBP','BMP','TIFF','GIF','AVIF'])
def test_supported_actual_image_content(fmt):
    content=image_bytes(fmt)
    ref=receipt_attachment({'document':{'file_id':'downloadable','file_name':'not-an-image.bin','mime_type':'application/octet-stream'}},500000)
    assert ref['file_id']=='downloadable'
    async def run():
        api=receipt_api(content)
        try: assert await api.receipt(ref['file_id'],500000)==hashlib.sha256(content).hexdigest()
        finally: await api.close()
    asyncio.run(run())


@pytest.mark.parametrize('content',[b'%PDF-1.5 not a photo',b'\x00\x00\x00\x18ftypheic\x00\x00\x00\x00',b'not an image'])
def test_fake_filename_or_unsupported_content_rejected(content):
    async def run():
        api=receipt_api(content)
        try:
            with pytest.raises(DomainError): await api.receipt('named.jpg',500000)
        finally: await api.close()
    asyncio.run(run())


def test_animated_image_and_oversize_rejected():
    stream=BytesIO()
    Image.new('RGB',(10,10),'white').save(stream,'GIF',save_all=True,append_images=[Image.new('RGB',(10,10),'black')])
    async def run():
        for content,limit in [(stream.getvalue(),500000),(image_bytes('PNG'),10)]:
            api=receipt_api(content)
            try:
                with pytest.raises(DomainError): await api.receipt('photo',limit)
            finally: await api.close()
    asyncio.run(run())


@pytest.mark.parametrize('kind',['photo','document'])
def test_upload_caption_not_required_to_be_tracking_number(env,kind):
    ui,pid=upload_ui(env);ui.send(action=f'upload:{pid}')
    api=receipt_api(image_bytes('WEBP'));ui.api.receipt=api.receipt
    field={'file_id':'ref','file_name':'web.heic','mime_type':'image/heic'}
    fields={'photo':[dict(field,width=32,height=24)]} if kind=='photo' else {'document':field}
    update=ui.send(caption='این رسید پرداخت غذای من است',**fields)
    asyncio.run(api.close())
    with env.db.transaction() as s:
        p=s.get(Payment,pid)
        assert p.status=='SUBMITTED' and p.tracking_number is None
        assert s.get(Receipt,pid).description=='این رسید پرداخت غذای من است'
    assert 'صف بررسی' in ui.text()
    assert not any(m=='deleteMessage' and p['message_id']==update['message']['message_id'] for m,p in ui.api.calls)


def choose(ui, value):
    ui.send(action=next(v for v in ui.view().view['actions'].values() if v.startswith('fv:') and v.endswith(':'+value)))


def test_declaration_today_one_confirmation_and_other_day_calendar(env):
    ui,pid=upload_ui(env);ui.send(action=f'textreceipt:{pid}')
    assert ui.state().data['step']==1 and '100,000' in ui.text() and '6037991234567893' in ui.text()
    ui.send(action=next(v for v in ui.view().view['actions'].values() if v.startswith('fb:')))
    assert all(not v.endswith(':'+(today()+timedelta(days=1)).isoformat()) for v in ui.view().view['actions'].values())
    choose(ui,(today()-timedelta(days=1)).isoformat())
    update=ui.send(action=next(v for v in ui.view().view['actions'].values() if v.startswith('fo:')))
    ui.process(update)
    with env.db.transaction() as s:
        assert s.get(Payment,pid).status=='SUBMITTED'
        receipt=s.get(Receipt,pid)
        assert receipt.paid_amount==100000 and receipt.paid_on==today()-timedelta(days=1)
        assert s.scalar(select(func.count()).select_from(Receipt))==1


def test_month_and_week_buttons_real_routes_and_no_manual_dates(env):
    ui=UI(env,106);ui.send('/start');ui.send(action='admin');ui.send(action='reportdates:reservations:0');ui.send(action='reportcustom:reservations')
    ui.send('1405/08/12')
    assert ui.state().data['step']==0
    ui.send(action=next(v for v in ui.view().view['actions'].values() if v.endswith('week,-1')))
    assert ui.state().data['date_week']==-1
    ui.send(action=next(v for v in ui.view().view['actions'].values() if ':month,' in v))
    assert ui.state().data['date_month']=='1405-8'
    ui.send(action=next(v for v in ui.view().view['actions'].values() if v.endswith('month,1405,7')))
    expected=parse_date('1405/07/01')
    choose(ui,expected.isoformat())
    assert ui.state() is None and '1405/07/01' in ui.text()  # date-only report opens automatically


def test_leap_month_calendar_and_all_date_forms(env):
    from states import calendar, Field
    heading,buttons=calendar(Field('day','date',kind='date'),{'nonce':'test','step':0,'date_month':'1403-12'})
    assert any(action.endswith(':2025-03-20') for _,action in buttons)
    _,buttons=calendar(Field('day','date',kind='date'),{'nonce':'test','step':0,'date_month':'1404-12'})
    choices=[value for _,value in buttons if value.startswith('fv:test:0:2026-03')]
    assert not any(value.endswith('2026-03-21') for value in choices)
    for name in ('kitchen_date','finance','copy_menu','menu_new','file_filter','cleanup_before','cleanup_range','report_food','report_reservations','text_receipt'):
        fields=FORMS[name].fields
        assert any(field.kind=='date' for field in fields)


def test_ticket_notice_dedupe_private_route_and_revocation(env):
    with env.db.transaction() as s:
        t=tickets.create_ticket(s,env.cfg,actor(s,env),'FINANCIAL_MANAGER','مشکل پرداخت','پیام خصوصی کاربر')
        tickets.notify(s,env.cfg,t,actor(s,env))
        notices=s.scalars(select(Outbox).where(Outbox.method=='sendMessage')).all()
        assert len(notices)==2 and all('پیام خصوصی' not in n.payload['text'] for n in notices)
        finance_job=next(n.id for n in notices if n.payload['chat_id']==102)
        tid=t.id
    api=FakeAPI();app=Application(env.cfg,env.db,api);asyncio.run(app.deliver())
    asyncio.run(app.process_update(callback(1,102,f'notice:{finance_job}')));asyncio.run(app.deliver())
    with env.db.transaction() as s:
        from models import Navigation
        assert 'پیام خصوصی کاربر' in s.get(Navigation,env.ids['finance']).view['text']
        assert s.scalar(select(func.count()).select_from(Ticket))==1
        assert s.scalar(select(func.count()).select_from(TicketMessage))==1
    # Another authenticated account cannot open a notice intended for finance.
    asyncio.run(app.process_update(callback(2,104,f'notice:{finance_job}')))
    with env.db.transaction() as s:
        assert not s.get(Conversation,env.ids['other'])
        tickets.reply(s,env.cfg,actor(s,env),tid,'پیام دوم')
        s.delete(s.get(UserRole,(env.ids['finance'],'FINANCIAL_MANAGER')))
    api.calls.clear();asyncio.run(app.deliver())
    assert not any(m=='sendMessage' and p['chat_id']==102 for m,p in api.calls)


def test_announcements_targeting_callback_replay_and_group_revocation(env):
    ui=UI(env,101);ui.send('/start');ui.send(action='admin');ui.send(action='broadcast')
    choose(ui,'STUDENT');ui.send('منوی هفته آماده است')
    update=ui.send(action=next(v for v in ui.view().view['actions'].values() if v.startswith('fo:')),deliver=False)
    ui.process(update,deliver=False)
    with env.db.transaction() as s:
        jobs=s.scalars(select(Outbox).where(Outbox.method=='sendMessage')).all()
        assert len(jobs)==6
        actor(s,env,'other').blocked=True
    asyncio.run(ui.app.deliver(100))
    notices=[p for m,p in ui.api.calls if m=='sendMessage' and 'اطلاعیه دانشگاه' in p.get('text','')]
    assert len(notices)==5 and all(p['chat_id']!=104 and 'reply_markup' in p for p in notices)
    with env.db.transaction() as s:
        group=s.get(ReservationGroup,actor(s,env).group_id)
        assert admin.broadcast(s,env.cfg,actor(s,env,'super'),f'group:{group.id}','اطلاعیه برای گروه رزرو')==5
        group.active=False
    ui.api.calls.clear();asyncio.run(ui.app.deliver(100))
    assert not any(m=='sendMessage' for m,p in ui.api.calls)


def test_rate_limit_pauses_outbox_and_unknown_delivery_not_repeated(env):
    with env.db.transaction() as s:
        for i in range(2): enqueue(s,103,f'پیام {i}',open_action='home',dedupe=f'event:{i}')
    api=FakeAPI();api.fail=BaleError(429,retry_after=30)
    app=Application(env.cfg,env.db,api);asyncio.run(app.deliver(100))
    assert len(api.calls)==1
    asyncio.run(app.deliver(100));assert len(api.calls)==1
    with env.db.transaction() as s:
        put_setting(s,'bale_delivery_after',0)
        for row in s.scalars(select(Outbox)): row.available_at=utcnow()-timedelta(seconds=1)
    api.fail=None;asyncio.run(app.deliver(100))
    with env.db.transaction() as s:
        assert all(row.sent_at for row in s.scalars(select(Outbox)))
        enqueue(s,103,'ارسال نامشخص',open_action='home')
    api.fail=BaleError(0);asyncio.run(app.deliver(100));count=len(api.calls)
    api.fail=None;asyncio.run(app.deliver(100));assert len(api.calls)==count
    with env.db.transaction() as s:
        row=s.scalar(select(Outbox).order_by(Outbox.id.desc()))
        assert row.failed and not row.sent_at and row.payload['_sending_notice']


def test_payment_notification_opens_own_reservation(env):
    from test_payments import submitted
    from services.payment_service import review
    with env.db.transaction() as s:
        r,p=submitted(s,env)
        review(s,env.cfg,actor(s,env,'finance'),p.id,'approve')
        job=s.scalar(select(Outbox).where(Outbox.method=='sendMessage'))
        jid,rid=job.id,r.id
    api=FakeAPI();app=Application(env.cfg,env.db,api);asyncio.run(app.deliver())
    asyncio.run(app.process_update(callback(1,103,f'notice:{jid}')))
    with env.db.transaction() as s:
        from models import Navigation
        assert s.get(Navigation,env.ids['student']).view['route']==f'rv:{rid}'


def test_ai_is_only_disabled_documented_skeleton(env):
    root=Path(__file__).resolve().parents[1]
    tree=ast.parse((root/'ai_agent.py').read_text(encoding='utf-8'))
    assert all(isinstance(node,(ast.Expr,ast.Assign)) for node in tree.body)
    flag=next(node for node in tree.body if isinstance(node,ast.Assign))
    assert flag.targets[0].id=='AI_AGENT_ENABLED' and ast.literal_eval(flag.value) is False
    for path in [root/'main.py',*root.glob('handlers/*.py'),root/'config.py']:
        assert 'ai_agent' not in path.read_text(encoding='utf-8')
    ui=UI(env);ui.send('/start');ui.send(voice={'file_id':'voice-ref'})
    assert 'ai_agent' not in sys.modules
    assert not any('voice' in p or 'audio' in p for _,p in ui.api.calls)
