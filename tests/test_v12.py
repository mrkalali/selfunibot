import asyncio
from datetime import timedelta
from io import BytesIO
from pathlib import Path

import httpx
import pytest
from PIL import Image, ImageDraw, ImageFont
from sqlalchemy import func, select, text

from bale_api import BaleClient, ReceiptDigest
from conftest import actor
from handlers import Context
from handlers.users import home
from models import MealMenu, Navigation, Outbox, Payment, Receipt, Reservation, Setting, utcnow
from permissions import DomainError
from services import payment_service as pay, reservation_service as res
from services.receipt_ocr import assess, extract_amount, read_image
from test_api import jpeg
from test_handlers import Chat
from test_navigation import UI, reserve
from test_payments import pending, submitted
from test_v10 import upload_ui


@pytest.mark.parametrize('path',[
    'photos/receipt.jpg','photos/my receipt.png','photos/رسید.png',
    'photos/my%20receipt.png?signature=abc%2B123',
    'https://tapi.bale.ai/file/bot123:test/photos/receipt.png?signature=abc',
])
def test_remote_path_download_accepts_safe_bale_references(path,monkeypatch):
    monkeypatch.setattr('services.receipt_ocr.read_image',lambda _:extract_amount([('700000 ریال',98)]))
    urls=[]
    def mock(request):
        urls.append(str(request.url))
        return httpx.Response(200,json={'ok':True,'result':{'file_path':path}}) if request.url.path.endswith('getFile') else httpx.Response(200,content=jpeg())
    async def run():
        api=BaleClient('123:test',transport=httpx.MockTransport(mock))
        try:
            result=await api.receipt('file',100000)
            assert result.analysis['amount']==700000 and len(result)==64
        finally: await api.close()
    asyncio.run(run())
    assert len(urls)==2 and urls[1].startswith('https://tapi.bale.ai/file/bot123:test/')


@pytest.mark.parametrize('path',[None,'','../private','x/%2e%2e/private','x/%252e%252e/private',
    'https://evil.test/image','//evil.test/image','file:///etc/passwd',
    'https://tapi.bale.ai.evil.test/x','https://tapi.bale.ai/file/bot999:other/image',
    '/etc/passwd','x\\..\\image','a\nimage'])
def test_unsafe_paths_never_download_or_leak_token(path):
    calls=[]
    def mock(request):
        calls.append(request)
        return httpx.Response(200,json={'ok':True,'result':{'file_path':path}})
    async def run():
        api=BaleClient('123:private_token',transport=httpx.MockTransport(mock))
        try:
            with pytest.raises(DomainError) as error: await api.receipt('image',100000)
            assert 'private_token' not in str(error.value)
        finally: await api.close()
    asyncio.run(run());assert len(calls)==1


def test_download_redirect_is_not_followed():
    from bale_api import BaleError
    requests=[]
    def mock(request):
        requests.append(request)
        return httpx.Response(200,json={'ok':True,'result':{'file_path':'image'}}) if len(requests)==1 else httpx.Response(302,headers={'location':'https://evil.test'})
    async def run():
        api=BaleClient('123:test',transport=httpx.MockTransport(mock))
        try:
            with pytest.raises(BaleError): await api.receipt('file',10000)
        finally: await api.close()
    asyncio.run(run());assert len(requests)==2


@pytest.mark.parametrize('value,expected',[
    ('1.500.000 ریال',1500000),('۱٬۵۰۰٬۰۰۰ ریال',1500000),('١٬٥٠٠٬٠٠٠ ريال',1500000),
    ('150,000 تومان',1500000),('۱۵۰ هزار تومان',1500000),('150 000 IRT',1500000),
    ('1,550,000 IRR',1550000),('700,000 IRR',700000),
])
def test_amount_units_exact_integers(value,expected):
    result=extract_amount([(value,99)])
    assert result['status']=='detected' and type(result['amount']) is int and result['amount']==expected
    assert assess(result,1550000,None)['status']==('match' if expected==1550000 else 'mismatch')


@pytest.mark.parametrize('lines,status',[
    ([('1,550,000',99)],'unreadable'),([('700000 ریال',50)],'low_confidence'),
    ([('700000 ریال',99),('1550000 ریال',99)],'ambiguous'),
    ([('150000 تومان / ریال',99)],'ambiguous'),([('مانده 1550000 ریال',99)],'unreadable'),
    ([('1,55 ریال',99)],'unreadable'),
])
def test_uncertain_ocr_never_reports_match(lines,status):
    result=extract_amount(lines)
    assert result['status']==status
    assert assess(result,1550000,None)['status']==status


def test_real_local_ocr_synthetic_receipt():
    # Actual local engine, not a mock; model data is provisioned separately.
    model_dir=Path(__file__).resolve().parents[1]/'.ocr-models'
    if not all((model_dir/(lang+'.traineddata')).is_file() for lang in ('eng','fas','ara')):
        pytest.skip('Local OCR models not installed')
    pytest.importorskip('tesserocr')
    font_path=Path('C:/Windows/Fonts/arial.ttf')
    if not font_path.exists():
        font_path=Path('/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf')
    if not font_path.exists(): pytest.skip('No test font')
    im=Image.new('RGB',(1400,300),'white')
    ImageDraw.Draw(im).text((60,90),'Amount: 700,000 IRR',font=ImageFont.truetype(str(font_path),64),fill='black')
    output=BytesIO();im.save(output,'PNG')
    result=read_image(output.getvalue())
    assert result['amount']==700000 and result['status']=='detected'
    assert assess(result,1550000,None)['status']=='mismatch'


def test_missing_ocr_models_falls_back_to_review(monkeypatch,tmp_path):
    monkeypatch.setenv('OCR_DATA_DIR',str(tmp_path))
    assert read_image(jpeg())['status']=='unavailable'


@pytest.mark.parametrize('amount,status',[(100000,'match'),(700000,'mismatch'),(None,'unreadable')])
def test_receipt_stored_under_review_with_exact_ocr_admin_visibility(env,amount,status):
    ui,pid=upload_ui(env);ui.send(action=f'upload:{pid}')
    result=extract_amount([(f'{amount} ریال',99)]) if amount else extract_amount([])
    async def receipt(*args): return ReceiptDigest('a'*64,result)
    ui.api.receipt=receipt
    update=ui.send(photo=[{'file_id':'receipt-id','width':50,'height':50}]);ui.process(update)
    with env.db.transaction() as s:
        p=s.get(Payment,pid)
        assert p.status=='SUBMITTED' and p.reviewed_at is None and p.submitted_at
        assert s.get(Reservation,p.reservation_id).status=='PAYMENT_REVIEW'
        assert s.get(Receipt,pid).analysis['status']==status
        assert s.scalar(select(func.count()).select_from(Receipt))==1
        assert p.receipt_file_id=='receipt-id'
    assert 'پرداخت شما تأیید شد' not in ui.text()
    ui.sender=102;ui.send('/start');ui.send(action='admin');ui.send(action='financial');ui.send(action='queue:0');ui.send(action=f'review:{pid}')
    assert 'مبلغ OCR' in ui.text() and f'رسید {pid} | رزرو' in ui.text()
    assert any(m=='sendPhoto' and p['photo']=='receipt-id' for m,p in ui.api.calls)


def test_duplicate_and_wrong_card_flag_not_fraud_or_autoapproval(env):
    with env.db.transaction() as s:
        r,p=submitted(s,env)
        r2,p2=pending(s,env,'other')
        analysis=extract_amount([('مبلغ 100000 ریال',99),('کارت مقصد 1234-5678-1234-5678',99)])
        pay.submit_receipt(s,env.cfg,actor(s,env,'other'),p2.id,'another-file','a'*64,analysis=analysis)
        result=s.get(Receipt,p2.id).analysis
        assert {'destination_mismatch','duplicate_evidence'} <= set(result['flags'])
        assert p.status==p2.status=='SUBMITTED' and 'cards' not in result


def test_payment_status_explains_submitted_expired_cancelled(env):
    with env.db.transaction() as s:
        r,p=submitted(s,env)
        pid,rid=p.id,r.id
        with pytest.raises(DomainError,match='رسید شما ثبت شده'): pay.eligible_payment(s,actor(s,env),pid)
        res.cancel(s,env.cfg,actor(s,env),rid)
        with pytest.raises(DomainError,match='لغو شده'): pay.eligible_payment(s,actor(s,env),pid)
        assert p.status=='SUBMITTED' and p.receipt_file_id
        with pytest.raises(DomainError): pay.review(s,env.cfg,actor(s,env,'finance'),pid,'approve')
        assert r.status=='CANCELLED'
    chat=Chat(env);chat.send(103,action=f'pay:{pid}')
    with env.db.transaction() as s:
        view=s.get(Navigation,env.ids['student']).view
        assert 'لغو شده' in view['text'] and 'mine:0' in view['actions'].values()


def test_expired_pending_and_cancelled_declaration_cannot_submit(env):
    with env.db.transaction() as s:
        r,p=pending(s,env)
        with pytest.raises(DomainError,match='نگهداری ظرفیت'):
            pay.eligible_payment(s,actor(s,env),p.id,now=r.hold_expires_at)
    ui=UI(env);ui.send('/start');ui.send(action='mypayments:0');ui.send(action=f'rv:{r.id}');ui.send(action=f'pay:{p.id}');ui.send(action=f'textreceipt:{p.id}')
    with env.db.transaction() as s:
        res.cancel(s,env.cfg,actor(s,env),r.id)
    ui.confirm()
    with env.db.transaction() as s:
        assert s.get(Reservation,r.id).status=='CANCELLED'
        assert s.get(Payment,p.id).status=='CANCELLED' and not s.get(Receipt,p.id)


def test_user_cancel_has_one_menu_no_duplicate_notice_and_replay_safe(env):
    ui=reserve(UI(env));ui.confirm()
    with env.db.transaction() as s: rid=s.scalar(select(Reservation.id))
    ui.send(action=f'rcancel:{rid}')
    update=ui.send(action=next(v for v in ui.view().view['actions'].values() if v.startswith('fo:')))
    ui.process(update)
    assert '✅ رزرو شما لغو شد' in ui.text()
    assert {'menu:dates:0','mine:0','home'} <= set(ui.view().view['actions'].values())
    with env.db.transaction() as s:
        assert s.get(MealMenu,env.menu_id).reserved_count==0
        assert not s.scalar(select(Outbox.id).where(Outbox.payload['_dedupe'].as_string()==f'cancel:{rid}'))
        assert res.cancel(s,env.cfg,actor(s,env),rid).status=='CANCELLED'
        assert s.get(MealMenu,env.menu_id).reserved_count==0


def test_personalized_welcome_safe_fallback_and_registration_unchanged(env):
    ui=UI(env);ui.send('/start');assert 'خوش آمدید، علی' in ui.text()
    with env.db.transaction() as s:
        user=actor(s,env)
        # Transient name for rendering only; never persist changes to registration.
        from types import SimpleNamespace
        copy=SimpleNamespace(registration_status=user.registration_status,
                             **{k:v for k,v in user.__dict__.items() if not k.startswith('_')})
        copy.first_name='[نام](https://evil.test)'
        home(Context(s,env.cfg,copy))
        assert '[نام]' not in s.get(Navigation,user.id).view['text']
        copy.first_name='\n'
        home(Context(s,env.cfg,copy))
        assert 'خوش آمدید،' not in s.get(Navigation,user.id).view['text']
        assert user.first_name=='علی'


def test_v4_upgrade_preserves_receipt_and_financial_history(env):
    with env.db.transaction() as s: r,p=submitted(s,env);pid=p.id
    with env.db.engine.begin() as conn:
        conn.exec_driver_sql('ALTER TABLE receipts DROP COLUMN analysis')
        conn.exec_driver_sql("UPDATE settings SET value='4' WHERE key='schema_version'")
    env.db.initialize();env.db.initialize()
    with env.db.transaction() as s:
        assert s.get(Setting,'schema_version').value==7
        assert s.get(Payment,pid).receipt_file_id=='bale-file' and s.get(Receipt,pid).analysis is None
        assert not s.execute(text('PRAGMA foreign_key_check')).all()
    assert len(list((Path(env.db.engine.url.database).parent/'backups').glob('*.db')))==1
