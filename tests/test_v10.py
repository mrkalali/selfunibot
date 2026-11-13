import asyncio
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest
from sqlalchemy import func, select, text

from bale_api import BaleClient, BaleError
from conftest import actor
from models import (AuditLog, Conversation, MealMenu, Navigation, Outbox, Payment,
                    Receipt, Reservation, ReservationArchive, Setting, User, utcnow)
from models import PaymentStatus as PS, ReservationStatus as RS
from permissions import DomainError
from services import payment_service as pay, storage_service as storage, admin_service as reports
from services.common import date_label, parse_date, today
from test_api import jpeg
from test_handlers import FakeAPI, callback
from test_navigation import UI, reserve
from test_payments import pending, submitted


def age_menu(s, env, days=3):
    menu = s.get(MealMenu, env.menu_id)
    menu.meal_date = today()-timedelta(days=days)
    menu.collection_start = utcnow()-timedelta(days=days)
    menu.collection_end = menu.collection_start+timedelta(hours=1)
    menu.reserve_until = menu.cancel_until = menu.collection_start-timedelta(hours=2)
    return menu


def old_receipts(env, count=2):
    ids=[]
    with env.db.transaction() as s:
        for name in ('student','other')[:count]:
            r,p = submitted(s,env,name)
            pay.review(s,env.cfg,actor(s,env,'finance'),p.id,'approve')
            r.status, r.collected_at = RS.COLLECTED, utcnow()-timedelta(days=3)
            s.get(Receipt,p.id).file_size=120
            ids.append(p.id)
        age_menu(s,env)
    return ids


@pytest.mark.parametrize('count',[1,2])
def test_single_bulk_receipt_deletion_preserves_finance_backup_and_shared_file(env,count):
    ids=old_receipts(env)
    with env.db.transaction() as s:
        finance=actor(s,env,'finance')
        payments=s.scalars(select(Payment).order_by(Payment.id)).all()
        before=[(p.id,p.status,p.expected_amount,p.receipt_hash,p.submitted_at,p.reviewed_at) for p in payments]
        _,stamp,size=storage.receipt_plan(s,env.cfg,finance,ids[:count])
        assert size==120*count
        assert storage.delete_receipts(s,env.cfg,finance,ids[:count],stamp)==count
        assert [(p.id,p.status,p.expected_amount,p.receipt_hash,p.submitted_at,p.reviewed_at) for p in payments]==before
        assert s.scalar(select(func.count()).select_from(Reservation))==2
        assert s.scalar(select(func.count()).select_from(AuditLog).where(AuditLog.action=='receipt_deleted'))==count
        assert all(s.get(Receipt,pid).deleted_at for pid in ids[:count])
        if count==1:
            assert s.get(Payment,ids[1]).receipt_file_id=='bale-file'  # shared file remains
        assert not s.execute(text('PRAGMA foreign_key_check')).all()
    backups=list((Path(env.db.engine.url.database).parent/'backups').glob('*.db'))
    assert len(backups)==1
    with sqlite3.connect(backups[0]) as conn:
        assert conn.execute('SELECT count(*) FROM payments WHERE receipt_file_id IS NOT NULL').fetchone()[0]==2


@pytest.mark.parametrize('name',['student','chef','cafe'])
def test_unauthorized_deletion_and_cleanup(env,name):
    ids=old_receipts(env,1)
    with env.db.transaction() as s:
        with pytest.raises(DomainError): storage.receipt_plan(s,env.cfg,actor(s,env,name),ids)
        with pytest.raises(DomainError): storage.cleanup_plan(s,env.cfg,actor(s,env,name),today().isoformat())


@pytest.mark.parametrize('condition',['review','future','refund'])
def test_receipts_with_required_evidence_are_protected(env,condition):
    ids=old_receipts(env,1)
    with env.db.transaction() as s:
        p=s.get(Payment,ids[0])
        if condition=='review': p.status=PS.SUBMITTED
        if condition=='future': s.get(MealMenu,env.menu_id).meal_date=today()+timedelta(days=1)
        if condition=='refund': p.needs_refund=True
        with pytest.raises(DomainError): storage.receipt_plan(s,env.cfg,actor(s,env,'finance'),ids)
        assert p.receipt_file_id


def test_delete_backup_failure_and_transaction_rollback(env,monkeypatch):
    ids=old_receipts(env)
    def fail(*args): raise OSError('disk unavailable')
    monkeypatch.setattr(storage,'backup',fail)
    with pytest.raises(DomainError):
        with env.db.transaction() as s:
            a=actor(s,env,'finance');_,stamp,_=storage.receipt_plan(s,env.cfg,a,ids)
            storage.delete_receipts(s,env.cfg,a,ids,stamp)
    monkeypatch.undo()
    with pytest.raises(RuntimeError):
        with env.db.transaction() as s:
            a=actor(s,env,'finance');_,stamp,_=storage.receipt_plan(s,env.cfg,a,ids)
            storage.delete_receipts(s,env.cfg,a,ids,stamp)
            raise RuntimeError('transaction failed after mutation')
    with env.db.transaction() as s:
        assert all(s.get(Payment,i).receipt_file_id for i in ids)
        assert all(s.get(Receipt,i).deleted_at is None for i in ids)


def free_reservation(s,env,rid,status=RS.CANCELLED,menu_id=None, *, legacy=False):
    if legacy:
        s.execute(text('DROP TRIGGER reservation_daily_insert'))
    r=Reservation(id=rid,user_id=env.ids['student'],menu_id=menu_id or env.menu_id,status=status,
        amount=0,gender='MALE',category='STUDENT',group_name='گروه آزمایشی',food_name='غذای آزمایشی')
    s.add(r);s.flush()
    if legacy:
        from migrations import install_daily_guards
        install_daily_guards(s.connection())
    return r


def test_cleanup_date_filter_future_active_payment_audit_preserved(env):
    ids=old_receipts(env,1)
    with env.db.transaction() as s:
        admin=actor(s,env,'super')
        old=age_menu(s,env)
        future=MealMenu(food_id=env.food_id,meal_date=today()+timedelta(days=1),meal='LUNCH',price=0,capacity=20,
            reserve_until=utcnow(),cancel_until=utcnow(),collection_start=utcnow()+timedelta(days=1),collection_end=utcnow()+timedelta(days=1,hours=2))
        s.add(future);s.flush()
        free_reservation(s,env,1000)
        free_reservation(s,env,1001,RS.CONFIRMED,legacy=True)  # Historical duplicate remains protected.
        free_reservation(s,env,1002,menu_id=future.id)
        free_reservation(s,env,1003)
        s.add(AuditLog(actor_id=admin.id,action='reservation_cancelled',target='1003'))
        plan,stamp=storage.cleanup_plan(s,env.cfg,admin,today().isoformat(),old.meal_date.isoformat())
        assert (1000,'delete') in plan and (1003,'archive') in plan
        assert 1001 not in dict(plan) and 1002 not in dict(plan)
        assert storage.cleanup_reservations(s,env.cfg,admin,today().isoformat(),old.meal_date.isoformat(),stamp)==(1,2)
        assert s.get(Reservation,1000) is None
        assert s.get(Reservation,1001) and s.get(Reservation,1002)
        assert s.get(Payment,ids[0]).status==PS.APPROVED
        assert s.get(ReservationArchive,1003)
        assert not s.execute(text('PRAGMA foreign_key_check')).all()
        with pytest.raises(DomainError): storage.cleanup_reservations(s,env.cfg,admin,today().isoformat(),None,stamp)
        assert storage.cleanup_plan(s,env.cfg,admin,(old.meal_date-timedelta(days=1)).isoformat())[0]==[]


def test_cleanup_changed_selection_and_backup_failure(env,monkeypatch):
    with env.db.transaction() as s:
        age_menu(s,env);free_reservation(s,env,1000)
        a=actor(s,env,'super');_,stamp=storage.cleanup_plan(s,env.cfg,a,today().isoformat())
        free_reservation(s,env,1001)
        with pytest.raises(DomainError): storage.cleanup_reservations(s,env.cfg,a,today().isoformat(),None,stamp)
        _,stamp=storage.cleanup_plan(s,env.cfg,a,today().isoformat())
        monkeypatch.setattr(storage,'backup',lambda p: (_ for _ in ()).throw(OSError()))
        with pytest.raises(DomainError): storage.cleanup_reservations(s,env.cfg,a,today().isoformat(),None,stamp)
        assert s.get(Reservation,1000) and s.get(Reservation,1001)


def upload_ui(env):
    ui=reserve(UI(env));ui.confirm()
    with env.db.transaction() as s: pid=s.scalar(select(Payment.id))
    ui.send(action=f'pay:{pid}')
    return ui,pid


@pytest.mark.parametrize('kind',['photo','document'])
def test_mobile_and_web_receipt_full_download_submission(env,kind):
    ui,pid=upload_ui(env)
    ui.send(action=f'upload:{pid}')
    content=jpeg();requests=[]
    def mock(request):
        requests.append(request.url.path)
        if request.url.path.endswith('getFile'):
            return httpx.Response(200,json={'ok':True,'result':{'file_path':'photos/receipt.jpg','file_size':len(content)}})
        return httpx.Response(200,content=content)
    api=BaleClient('123:test',transport=httpx.MockTransport(mock))
    ui.api.receipt=api.receipt
    item={'file_id':'real-reference','file_unique_id':'not-downloadable','file_size':len(content)}
    fields={'photo':[{**item,'width':4,'height':4}]} if kind=='photo' else {'document':{**item,'mime_type':'image/jpeg','file_name':'web.jpg'}}
    update=ui.send(**fields)
    asyncio.run(api.close())
    with env.db.transaction() as s:
        p=s.get(Payment,pid);r=s.get(Receipt,pid)
        assert p.status==PS.SUBMITTED and p.receipt_file_id=='real-reference' and p.submitted_at
        assert r.kind==kind and r.file_size==len(content)
        assert s.get(Reservation,p.reservation_id).status==RS.PAYMENT_REVIEW
    assert ui.state() is None and 'صف بررسی' in ui.text()
    assert not any(m=='deleteMessage' and p['message_id']==update['message']['message_id'] for m,p in ui.api.calls)
    assert requests==['/bot123:test/getFile','/file/bot123:test/photos/receipt.jpg']
    ui.sender=102;ui.send('/start');ui.send(action='admin');ui.send(action='financial');ui.send(action='queue:0');ui.send(action=f'review:{pid}')
    method = 'sendPhoto' if kind=='photo' else 'sendDocument'
    sent = next(p for m,p in ui.api.calls if m==method)
    assert sent['photo' if kind=='photo' else 'document']=='real-reference'
    assert '_receipt_payment_id' not in sent


@pytest.mark.parametrize('attachment',[
    {'file_id':'file','mime_type':'application/pdf','file_name':'bad.pdf'},
    {'file_unique_id':'unique','mime_type':'image/jpeg','file_name':'bad.jpg'},
    {'file_id':'file','mime_type':'image/png','file_size':6*1024*1024},
])
def test_unsupported_web_upload_preserves_state(env,attachment):
    ui,pid=upload_ui(env);ui.send(action=f'upload:{pid}')
    async def reject(*args):
        raise DomainError('محتوای فایل تصویر معتبر نیست.')
    ui.api.receipt=reject
    ui.send(document=attachment)
    assert ui.state().flow=='receipt'
    with env.db.transaction() as s:
        assert s.get(Payment,pid).status==PS.PENDING and not s.get(Receipt,pid)


def test_receipt_network_failure_retry_and_duplicate_update(env):
    ui,pid=upload_ui(env);ui.send(action=f'upload:{pid}')
    async def fail(*args): raise BaleError(503)
    ui.api.receipt=fail
    fields={'document':{'file_id':'web','file_name':'web.png','mime_type':'application/octet-stream'}}
    ui.send(**fields)
    assert ui.state().flow=='receipt' and 'ناموفق' in ui.text()
    ui.api.receipt=FakeAPI().receipt
    update=ui.send(**fields);ui.process(update)
    with env.db.transaction() as s:
        assert s.get(Payment,pid).status==PS.SUBMITTED
        assert s.scalar(select(func.count()).select_from(Receipt))==1


def test_text_receipt_complete_ui_and_validation(env):
    ui,pid=upload_ui(env);ui.send(action=f'textreceipt:{pid}')
    ui.confirm()
    assert 'اعلام پرداخت' in ui.text() and ui.state() is None
    with env.db.transaction() as s:
        p=s.get(Payment,pid);r=s.get(Receipt,pid)
        assert p.status==PS.SUBMITTED and not p.receipt_file_id
        assert r.kind=='text' and r.paid_amount==100000 and r.paid_on==today()
        assert p.tracking_number is None
    ui.send(action='home')
    assert 'خوش آمدید' in ui.text()
    ui.sender=102;ui.send('/start');ui.send(action='admin');ui.send(action='financial');ui.send(action='queue:0');ui.send(action=f'review:{pid}')
    assert 'رسید متنی' in ui.text() and 'تأیید بانک' in ui.text() and '100,000' in ui.text()
    ui.send(action=f'pa:{pid}');ui.confirm()
    with env.db.transaction() as s: assert s.get(Payment,pid).status==PS.APPROVED


@pytest.mark.parametrize('amount,day,tracking',[(0,'2026-11-03','ABC'),(100,'2026-11-04','ABC'),(100,'2026-11-03','!')])
def test_text_receipt_rejects_invalid_data(env,amount,day,tracking):
    with env.db.transaction() as s:
        _,p=pending(s,env)
        with pytest.raises(DomainError):
            pay.submit_receipt(s,env.cfg,actor(s,env),p.id,None,None,tracking,kind='text',paid_amount=amount,paid_on=day)
        assert p.status==PS.PENDING


def test_file_filters_bulk_select_confirm_stale_callback(env):
    ids=old_receipts(env)
    ui=UI(env,102);ui.send('/start');ui.send(action='admin');ui.send(action='filemanager');ui.send(action='files')
    ui.send(action='filefilter')
    for _ in range(2):
        ui.send(action=next(v for v in ui.view().view['actions'].values() if v.startswith('fv:') and v.endswith(':-')))
    ui.send(action=next(v for v in ui.view().view['actions'].values() if v.startswith('fv:') and v.endswith(':-')))
    for value in ('APPROVED','photo'):
        choice=next(v for v in ui.view().view['actions'].values() if v.startswith('fv:') and v.endswith(':'+value))
        ui.send(action=choice)
    ui.confirm();ui.send(action='fileselectall')
    assert 'انتخاب‌شده: 2' in ui.text()
    ui.send(action='filedelete')
    view=ui.view();code=next(k for k,v in view.view['actions'].items() if v.startswith('fo:'))
    assert 'فضای محلی قابل آزادسازی: ۰' in ui.text()
    with env.db.transaction() as s: assert all(s.get(Payment,i).receipt_file_id for i in ids)
    ui.confirm()
    assert '2 رسید/مرجع حذف' in ui.text()
    ui.seq+=1;stale=callback(ui.seq,102,code);stale['callback_query']['message']['message_id']=view.message_id
    ui.process(stale)
    with env.db.transaction() as s:
        assert s.scalar(select(func.count()).select_from(AuditLog).where(AuditLog.action=='receipt_deleted'))==2


def test_database_period_selection_and_confirmation_ui(env):
    with env.db.transaction() as s: age_menu(s,env);free_reservation(s,env,1000)
    ui=UI(env,101);ui.send('/start');ui.send(action='admin');ui.send(action='database');ui.send(action='cleanperiods:day:0')
    ui.send(action=next(v for v in ui.view().view['actions'].values() if v.startswith('cleantoggle:')))
    ui.send(action='cleanpreview')
    assert 'تعداد: 1 مورد' in ui.text() and 'حذف: 1' in ui.text()
    with env.db.transaction() as s: assert s.get(Reservation,1000)
    ui.confirm()
    assert '1 مورد قدیمی پاک' in ui.text()
    with env.db.transaction() as s: assert s.get(Reservation,1000) is None


def test_food_and_reservation_date_reports_counts_permissions_pagination(env):
    with env.db.transaction() as s:
        statuses=[RS.CONFIRMED,RS.COLLECTED,RS.PENDING_PAYMENT,RS.PAYMENT_REVIEW,RS.CANCELLED,RS.EXPIRED]
        for i in range(13): free_reservation(s,env,1000+i,statuses[i%6],legacy=True)
        day=s.get(MealMenu,env.menu_id).meal_date
        counts=reports.reservation_counts(s,day)
        assert counts=={'total':13,'confirmed':5,'pending':4,'cancelled':2,'expired':2,'collected':2,'uncollected':3}
        rows=reports.reservation_report(s,env.cfg,actor(s,env,'cafe'),day)
        assert len(rows)==11 and len(reports.reservation_report(s,env.cfg,actor(s,env,'cafe'),day,10))==3
        assert reports.reservation_report(s,env.cfg,actor(s,env,'cafe'),day+timedelta(days=1))==[]
        with pytest.raises(DomainError): reports.reservation_report(s,env.cfg,actor(s,env,'chef'),day)
        with pytest.raises(DomainError): reports.food_statistics(s,env.cfg,actor(s,env),day)
    ui=UI(env,106);ui.send('/start');ui.send(action='admin');ui.send(action='reportdates:reservations:0')
    ui.send(action=f'reservationreport:{day}')
    assert 'کل: 13' in ui.text() and 'شناسه دانشجویی/پرسنلی' in ui.text()
    ui.send(action=f'reservationreport:{day}:10')
    assert '#1012' in ui.text() and '#1000' not in ui.text()
    ui.send(action=f'reservationreport:{day+timedelta(days=1)}');assert 'کل: 0' in ui.text()
    ui.send(action='home');ui.send(action='admin');ui.send(action='reports');ui.send(action='reportdates:food:0')
    ui.send(action=f'foodreport:{day}')
    assert 'لغوشده: 2' in ui.text() and 'گروه آزمایشی: 13' in ui.text()


def test_jalali_and_tehran_boundaries():
    assert parse_date('۱۴۰۵/۰۸/۱۲').isoformat()=='2026-11-03'
    assert date_label(parse_date('۱۴۰۵/۰۸/۱۲'))=='سه‌شنبه 1405/08/12'
    assert today(datetime(2026,11,3,21,tzinfo=UTC)).isoformat()=='2026-11-04'


def test_v3_migration_backfills_receipts_without_changing_history(env):
    ids=old_receipts(env,1)
    with env.db.engine.begin() as conn:
        conn.exec_driver_sql('DROP TABLE receipts')
        conn.exec_driver_sql('DROP TABLE reservation_archives')
        conn.exec_driver_sql("UPDATE settings SET value='3' WHERE key='schema_version'")
    env.db.initialize();env.db.initialize()
    with env.db.transaction() as s:
        assert s.get(Receipt,ids[0]).kind=='photo'
        assert s.get(Payment,ids[0]).receipt_file_id=='bale-file'
        assert s.get(Setting,'schema_version').value==7
        assert not s.execute(text('PRAGMA foreign_key_check')).all()


def test_deleted_receipt_is_not_delivered_from_old_outbox(env):
    ids=old_receipts(env,1)
    with env.db.transaction() as s:
        s.add(Outbox(method='sendPhoto',actor_id=env.ids['finance'],permission='PAYMENTS',
            payload={'chat_id':102,'photo':'bale-file','_receipt_payment_id':ids[0]}))
        a=actor(s,env,'finance');_,stamp,_=storage.receipt_plan(s,env.cfg,a,ids)
        storage.delete_receipts(s,env.cfg,a,ids,stamp)
    ui=UI(env,102);asyncio.run(ui.app.deliver(100))
    assert not any(m=='sendPhoto' for m,_ in ui.api.calls)


def test_csv_export_api_multipart_and_reauthorized_delivery(env):
    with env.db.transaction() as s:
        r=free_reservation(s,env,1000);r.food_name='=HYPERLINK("evil")'
        day=s.get(MealMenu,env.menu_id).meal_date
    ui=UI(env,106);ui.send('/start');ui.send(action='admin');ui.send(action='reportdates:reservations:0');ui.send(action=f'reservationreport:{day}')
    ui.send(action=f'reservationcsv:{day}',deliver=False)
    with env.db.transaction() as s:
        job=s.scalar(select(Outbox).where(Outbox.method=='sendDocument'))
        assert "'=HYPERLINK" in job.payload['_csv_text']
        assert job.permission=='RESERVATIONS'
        payload=dict(job.payload)
    requests=[]
    def mock(request):
        requests.append(request)
        return httpx.Response(200,json={'ok':True,'result':{'message_id':10}})
    async def run():
        api=BaleClient('123:test',transport=httpx.MockTransport(mock))
        await api.call('sendDocument',**payload);await api.close()
    asyncio.run(run())
    assert 'multipart/form-data' in requests[0].headers['content-type'] and b'\xef\xbb\xbf' in requests[0].content
    with env.db.transaction() as s: actor(s,env,'cafe').blocked=True
    asyncio.run(ui.app.deliver(100))
    assert not any(m=='sendDocument' for m,_ in ui.api.calls)


def test_receipt_filters_timezone_user_type_and_status(env):
    ids=old_receipts(env)
    with env.db.transaction() as s:
        p=s.get(Payment,ids[0]);p.submitted_at=datetime(2026,11,2,21,tzinfo=UTC)  # Nov 3 in Tehran
        p2=s.get(Payment,ids[1]);p2.submitted_at=datetime(2026,11,2,19,tzinfo=UTC)
        s.get(Receipt,p2.id).kind='document'
        a=actor(s,env,'finance')
        filters={'mode':'files','since':'۱۴۰۵/۰۸/۱۲','until':'۱۴۰۵/۰۸/۱۲','user':103,'kind':'photo','status':'APPROVED'}
        assert [r.payment_id for r,_,_ in storage.receipts(s,env.cfg,a,filters)]==[ids[0]]
        assert storage.receipts(s,env.cfg,a,{**filters,'user':104})==[]
        assert storage.receipts(s,env.cfg,a,{**filters,'kind':'document'})==[]
        assert storage.receipts(s,env.cfg,a,{**filters,'status':'REJECTED'})==[]


def test_repeated_text_tracking_number_and_wrong_owner_rejected(env):
    with env.db.transaction() as s:
        r,p=pending(s,env)
        with pytest.raises(DomainError):
            pay.submit_receipt(s,env.cfg,actor(s,env,'other'),p.id,None,None,'ABC123',kind='text',paid_amount=100000,paid_on=today().isoformat())
        pay.submit_receipt(s,env.cfg,actor(s,env),p.id,None,None,'ABC123',kind='text',paid_amount=100000,paid_on=today().isoformat())
        r.status=RS.PENDING_PAYMENT
        other=Payment(user_id=p.user_id,reservation_id=r.id,card_id=p.card_id,expected_amount=100000,status=PS.PENDING)
        s.add(other);s.flush()
        with pytest.raises(DomainError):
            pay.submit_receipt(s,env.cfg,actor(s,env),other.id,None,None,'ABC123',kind='text',paid_amount=100000,paid_on=today().isoformat())


def test_cleanup_transaction_failure_restores_deleted_records(env):
    with env.db.transaction() as s:
        age_menu(s,env);free_reservation(s,env,1000)
    with pytest.raises(RuntimeError):
        with env.db.transaction() as s:
            a=actor(s,env,'super');_,stamp=storage.cleanup_plan(s,env.cfg,a,today().isoformat())
            storage.cleanup_reservations(s,env.cfg,a,today().isoformat(),None,stamp)
            raise RuntimeError('simulated commit failure')
    with env.db.transaction() as s: assert s.get(Reservation,1000)


def test_v4_migration_failure_rolls_back_new_tables(env,monkeypatch):
    import migrations
    with env.db.engine.begin() as conn:
        conn.exec_driver_sql('DROP TABLE receipts');conn.exec_driver_sql('DROP TABLE reservation_archives')
        conn.exec_driver_sql("UPDATE settings SET value='3' WHERE key='schema_version'")
    original=migrations.Base.metadata.create_all
    def fail(conn):
        original(conn)
        raise RuntimeError('injected failure')
    monkeypatch.setattr(migrations.Base.metadata,'create_all',fail)
    with pytest.raises(RuntimeError): env.db.initialize()
    with env.db.engine.connect() as conn:
        assert conn.exec_driver_sql("SELECT value FROM settings WHERE key='schema_version'").scalar()==3
        assert not conn.exec_driver_sql("SELECT name FROM sqlite_master WHERE name='receipts'").first()
