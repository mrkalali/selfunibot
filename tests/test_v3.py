from datetime import UTC, date, datetime, timedelta
from pathlib import Path
import sqlite3

import pytest
from sqlalchemy import select, text, func
from sqlalchemy.exc import IntegrityError

import models
from config import Config
from database import Database
from handlers import Context
from models import (User, Role, RoleName, ReservationGroup, Food, FoodPrice, MealMenu,
                    Reservation, Payment, PaymentCard, Setting, AuditLog, Outbox)
from permissions import DomainError, Permission, allowed, assign_role, save_role
from services import reservation_service as res, payment_service as pay
from services.admin_service import save_group
from services.user_service import register, edit_profile
from services.common import deadline, today, date_label, parse_date, week_start, TEHRAN, future_date
from conftest import actor
from test_handlers import Chat
from test_payments import pending, submitted


def test_registered_profile_locked_at_service_and_database(env):
    with env.db.transaction() as s:
        user=actor(s,env)
        with pytest.raises(DomainError): register(s,env.cfg,user,{})
    with pytest.raises(IntegrityError):
        with env.db.transaction() as s:
            s.execute(text('UPDATE users SET first_name=:name WHERE id=:id'),{'name':'تغییر غیرمجاز','id':env.ids['student']})
    with env.db.transaction() as s:
        assert actor(s,env).first_name=='علی'


def test_authorized_field_edit_logged_and_cannot_escape_guard(env):
    with env.db.transaction() as s:
        user=actor(s,env)
        with pytest.raises(DomainError): edit_profile(s,env.cfg,user,user,'first_name','جدید')
        edit_profile(s,env.cfg,actor(s,env,'super'),user,'first_name','نام جدید')
        assert user.first_name=='نام جدید'
        assert not s.connection().info['profile_edit']
        assert s.scalar(select(AuditLog).where(AuditLog.action=='profile_edited'))
    env.db.initialize()
    with env.db.transaction() as s: assert actor(s,env).first_name=='نام جدید'


@pytest.mark.parametrize('jalali,gregorian,weekday',[
    ('۱۴۰۵/۰۸/۱۲',date(2026,11,3),'سه‌شنبه'),
    ('1403/12/30',date(2025,3,20),'پنجشنبه'),
    ('1404/01/01',date(2025,3,21),'جمعه')])
def test_jalali_dates_and_weekdays(jalali,gregorian,weekday):
    assert parse_date(jalali)==gregorian
    assert date_label(gregorian).startswith(weekday)
    assert week_start(gregorian).weekday()==5


def test_tehran_midnight_and_past_date(monkeypatch):
    monkeypatch.setattr(models,'_clock',lambda:datetime(2026,11,3,21,tzinfo=UTC))
    assert today()==date(2026,11,4)
    with pytest.raises(DomainError): future_date('2026-11-03')
    assert future_date('2026-11-05')==date(2026,11,5)


@pytest.mark.parametrize('offset,permitted',[(-1,True),(0,False),(1,False),(3600,False),(12*3600,False)])
def test_reservation_cutoff_exactly_23(env,offset,permitted):
    with env.db.transaction() as s:
        menu=s.get(MealMenu,env.menu_id)
        now=deadline(menu.meal_date)+timedelta(seconds=offset)
        if permitted:
            row=res.reserve(s,env.cfg,actor(s,env),menu.id,now=now)
            assert row.hold_expires_at<=deadline(menu.meal_date)
        else:
            with pytest.raises(DomainError): res.reserve(s,env.cfg,actor(s,env),menu.id,now=now)


def test_no_receipt_after_cutoff_even_with_forged_long_hold(env):
    with env.db.transaction() as s:
        row,p=pending(s,env)
        menu=s.get(MealMenu,row.menu_id)
        row.hold_expires_at=menu.collection_end
        with pytest.raises(DomainError): pay.submit_receipt(s,env.cfg,actor(s,env),p.id,'img','a'*64,now=deadline(menu.meal_date))


def test_no_expired_capacity_reacquisition_after_cutoff(env):
    with env.db.transaction() as s:
        row,p=submitted(s,env)
        menu=s.get(MealMenu,row.menu_id)
        now=deadline(menu.meal_date)+timedelta(minutes=1)
        res.expire_holds(s,now)
        with pytest.raises(DomainError): pay.review(s,env.cfg,actor(s,env,'finance'),p.id,'approve',now=now)
        assert row.status==models.ReservationStatus.EXPIRED


@pytest.mark.parametrize('category,amount',[('STUDENT',300000),('STAFF',600000),('FACULTY',700000)])
def test_tariff_independent_of_admin_role_and_snapshotted(env,category,amount):
    with env.db.transaction() as s:
        root=actor(s,env,'super'); user=actor(s,env,'finance')
        edit_profile(s,env.cfg,root,user,'category',category)
        res.set_price(s,env.cfg,root,env.food_id,user.group_id,amount)
        row=res.reserve(s,env.cfg,user,env.menu_id)
        assert row.amount==amount and allowed(s,env.cfg,user,Permission.PAYMENTS)
        res.set_price(s,env.cfg,root,env.food_id,user.group_id,amount+100)
        assert row.amount==amount


def test_custom_group_missing_tariff_quota_and_active(env):
    with env.db.transaction() as s:
        root=actor(s,env,'super'); user=actor(s,env)
        group=save_group(s,env.cfg,root,'استاد مدعو',daily_quota=0)
        edit_profile(s,env.cfg,root,user,'category',group.code)
        with pytest.raises(DomainError): res.reserve(s,env.cfg,user,env.menu_id)
        res.set_price(s,env.cfg,root,env.food_id,group.id,123000)
        with pytest.raises(DomainError): res.reserve(s,env.cfg,user,env.menu_id)
        group.daily_quota=1
        row=res.reserve(s,env.cfg,user,env.menu_id)
        assert row.group_name=='استاد مدعو' and row.amount==123000
        res.cancel(s,env.cfg,user,row.id)
        group.active=False
        with pytest.raises(DomainError): res.reserve(s,env.cfg,user,env.menu_id)


def test_custom_role_cannot_grant_root_power_and_revocation(env):
    with env.db.transaction() as s:
        root=actor(s,env,'super'); user=actor(s,env)
        role=save_role(s,env.cfg,root,'مسئول توزیع',permissions=[Permission.RESERVATIONS,Permission.VERIFY_COLLECTION])
        s.flush(); assign_role(s,env.cfg,root,user,role.name)
        s.flush()
        assert allowed(s,env.cfg,user,Permission.VERIFY_COLLECTION)
        assert not allowed(s,env.cfg,user,Permission.CARDS)
        with pytest.raises(DomainError): save_role(s,env.cfg,user,'نقش غیرمجاز')
        with pytest.raises(DomainError): save_role(s,env.cfg,root,'تلاش عبور',permissions=[Permission.ROLES])
        with pytest.raises(DomainError): save_role(s,env.cfg,root,'حذف مدیر','SUPER_ADMIN',active=False)
        role.active=False; s.flush()
        assert not allowed(s,env.cfg,user,Permission.ADMIN)


def test_role_permission_profile_editor_ui(env):
    chat=Chat(env)
    with env.db.transaction() as s:
        root=actor(s,env,'super'); role=save_role(s,env.cfg,root,'اصلاح مشخصات',permissions=[Permission.USERS_EDIT])
        s.flush(); assign_role(s,env.cfg,root,actor(s,env,'other'),role.name)
    chat.send(104,action=f'edituser:{env.ids["student"]}')
    chat.send(104,action=f'uf:{env.ids["student"]}:first_name')
    chat.form(104,value='نام اصلاح‌شده');chat.confirm(104)
    with env.db.transaction() as s: assert actor(s,env).first_name=='نام اصلاح‌شده'


def test_valid_card_edit_duplicate_and_payment_destination_snapshot(env):
    with env.db.transaction() as s:
        row,p=pending(s,env); card=s.get(PaymentCard,p.card_id)
        number=card.number
        with pytest.raises(DomainError): pay.configure_card(s,env.cfg,actor(s,env,'finance'),number,'نام','بانک')
        pay.configure_card(s,env.cfg,actor(s,env,'finance'),number,'نام جدید','بانک',card_id=card.id,title='اصلی')
        assert p.card_snapshot['holder']=='دانشگاه'
        assert card.holder=='نام جدید'
        persian=number.translate(str.maketrans('0123456789','۰۱۲۳۴۵۶۷۸۹'))
        assert pay.normalize_card(' '.join([persian[:4],persian[4:8],persian[8:12],persian[12:]]))==number


@pytest.mark.parametrize('card',['123','0000000000000000','6037991234567890','abcd'*4])
def test_invalid_cards_rejected(card):
    with pytest.raises(DomainError): pay.normalize_card(card)


def test_history_cannot_be_deleted_or_silently_changed(env):
    with env.db.transaction() as s:
        row,p=submitted(s,env)
        menu=s.get(MealMenu,row.menu_id)
        food=res.save_food(s,env.cfg,actor(s,env,'cafe'),'غذای دیگر',1000)
        with pytest.raises(DomainError): res.save_menu(s,env.cfg,actor(s,env,'cafe'),food_id=food.id,
            meal_date=menu.meal_date,meal=menu.meal,menu_id=menu.id)
        old=row.food_name
        with pytest.raises(DomainError):
            res.save_food(s,env.cfg,actor(s,env,'cafe'),'نام تازه',food_id=env.food_id,active=False)
        res.save_food(s,env.cfg,actor(s,env,'cafe'),'نام تازه',food_id=env.food_id)
        assert row.food_name==old and p.expected_amount==100000
    with pytest.raises(IntegrityError):
        with env.db.transaction() as s: s.execute(text('DELETE FROM foods WHERE id=:id'),{'id':env.food_id})


def test_calendar_navigation_copy_and_cancel(env):
    chat=Chat(env)
    chat.send(106,action='weekedit:1')
    with env.db.transaction() as s:
        last=s.scalar(select(Outbox).order_by(Outbox.id.desc()))
        assert 'بدون غذا' in last.payload['text']
    chat.send(106,action='menunew')
    with env.db.transaction() as s:
        state=s.get(models.Conversation,env.ids['cafe']); nonce=state.data['nonce']
    chat.send(106,action=f'fp:{nonce}:0:week,1')
    with env.db.transaction() as s: assert s.get(models.Conversation,env.ids['cafe']).data['date_week']==1
    chat.form(106,day='2026-11-10',food_id=str(env.food_id))
    chat.send(106,action=f'fb:{nonce}')
    with env.db.transaction() as s: assert s.get(models.Conversation,env.ids['cafe']).data['step']==1
    chat.send(106,action='cancel')
    with env.db.transaction() as s: assert not s.get(models.Conversation,env.ids['cafe'])
    with env.db.transaction() as s:
        menu=s.get(MealMenu,env.menu_id)
        assert res.copy_menus(s,env.cfg,actor(s,env,'cafe'),menu.meal_date,menu.meal_date+timedelta(days=7),7)==1
        assert s.scalar(select(func.count()).select_from(MealMenu))==2


def test_changed_price_requires_new_user_confirmation(env):
    chat=Chat(env);chat.send(103,action=f'item:{env.menu_id}')
    with env.db.transaction() as s: res.set_price(s,env.cfg,actor(s,env,'cafe'),env.food_id,actor(s,env).group_id,999999)
    chat.confirm(103)
    with env.db.transaction() as s: assert s.scalar(select(func.count()).select_from(Reservation))==0


def old_database(path):
    c=sqlite3.connect(path)
    c.executescript(Path(__file__).with_name('schema_v1.sql').read_text(encoding='utf-8'))
    def insert(table,**data):
        c.execute(f'INSERT INTO {table} ({",".join(data)}) VALUES ({",".join("?" for _ in data)})',list(data.values()))
    insert('settings',key='schema_version',value='1')
    for name in RoleName:
        if name != RoleName.GENERAL_MANAGER: insert('roles',name=name)  # Not defined in schema v1.
    insert('users',id=1,bale_id=1001,chat_id=1001,first_name='نام قدیمی',last_name='خانوادگی',identity_number='9988',phone='09123456789',gender='MALE',category='STUDENT',registered=1,approved=1,blocked=0,created_at='2026-11-01 00:00:00')
    insert('user_roles',user_id=1,role='CHEF')
    insert('foods',id=1,name='غذای قدیمی',price=1000,active=1)
    insert('meal_menus',id=1,food_id=1,meal_date='2026-11-05',meal='LUNCH',price=777,capacity=5,reserved_count=1,reserve_until='2026-11-04 19:30:00',cancel_until='2026-11-04 19:30:00',collection_start='2026-11-05 08:30:00',collection_end='2026-11-05 10:30:00',active=1)
    insert('reservations',id=1,user_id=1,menu_id=1,status='CONFIRMED',active_slot='1:2026-11-05:LUNCH',amount=777,gender='MALE',category='STUDENT',created_at='2026-11-01 00:00:00')
    insert('payment_cards',id=1,number='6037991234567890',holder='صاحب قدیمی',bank='بانک',instructions='واریز',active=1,created_at='2026-11-01 00:00:00')
    insert('payments',id=1,user_id=1,reservation_id=1,card_id=1,expected_amount=777,status='APPROVED',receipt_file_id='old-image',submitted_at='2026-11-01 00:00:00',reviewed_by=1,reviewed_at='2026-11-01 01:00:00',needs_refund=0)
    c.commit();c.close()


def test_migration_preserves_records_and_backup_and_rerun(tmp_path):
    path=tmp_path/'old.db';old_database(path)
    db=Database(Config(database_url=f'sqlite:///{path}'))
    db.initialize();db.initialize()
    with db.transaction() as s:
        assert s.get(Setting,'schema_version').value==7
        assert s.get(User,1).registered and s.get(User,1).group_id
        assert s.get(Reservation,1).amount==777 and s.get(Reservation,1).food_name=='غذای قدیمی'
        assert s.get(Payment,1).receipt_file_id=='old-image' and s.get(Payment,1).card_snapshot['holder']=='صاحب قدیمی'
        assert s.get(models.UserRole,(1,'CHEF'))
        assert not s.execute(text('PRAGMA foreign_key_check')).all()
    backups=list((tmp_path/'backups').glob('*.db'));assert len(backups)==1
    with sqlite3.connect(backups[0]) as c: assert c.execute("SELECT value FROM settings WHERE key='schema_version'").fetchone()[0]==1
    db.engine.dispose()


def test_failed_migration_rolls_back_all_ddl(tmp_path,monkeypatch):
    import database
    path=tmp_path/'old.db';old_database(path)
    db=Database(Config(database_url=f'sqlite:///{path}'))
    def fail(*args): raise RuntimeError('injected failure')
    monkeypatch.setattr(database,'seed',fail)
    with pytest.raises(RuntimeError): db.initialize()
    with sqlite3.connect(path) as c:
        assert c.execute("SELECT value FROM settings WHERE key='schema_version'").fetchone()[0]==1
        assert 'group_id' not in [r[1] for r in c.execute('PRAGMA table_info(users)')]
        assert c.execute('SELECT expected_amount FROM payments').fetchone()[0]==777
    db.engine.dispose()
