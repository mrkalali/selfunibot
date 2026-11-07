"""Receipt/file selection and two-stage cleanup using the existing forms and menus."""
from datetime import timedelta

from database import put_setting
from handlers.food import page_buttons
from keyboards import keyboard
from models import PaymentStatus, Setting
from permissions import DomainError, Permission, require
from services import storage_service as service
from services.common import date_label, fmt, label, number, parse_date
from states import FORMS, Field, Form, start


def selection(ctx):
    require(ctx.session, ctx.config, ctx.user, Permission.PAYMENTS)
    row = ctx.session.get(Setting, f'files_selection:{ctx.user.id}')
    return dict(row.value) if row else {'filters':{}, 'ids':[]}


def save_selection(ctx, data):
    put_setting(ctx.session, f'files_selection:{ctx.user.id}', data)


def listing(ctx, offset=0):
    ctx.guard = Permission.PAYMENTS
    data = selection(ctx)
    rows = service.receipts(ctx.session, ctx.config, ctx.user, data['filters'], offset, 11)
    selected = set(data['ids'])
    mode = data['filters'].get('mode', 'receipts')
    buttons = [('🔎 فیلترها', 'filefilter'), ('انتخاب همهٔ نتایج', 'fileselectall'), ('پاک کردن انتخاب', 'fileclear')]
    lines = ['📁 فایل‌های کاربران' if mode == 'files' else '🧾 مدیریت رسیدها',
             f'انتخاب‌شده: {len(selected)}',
             'فقط مرجع فایل در بله نگهداری می‌شود؛ نسخهٔ محلی نداریم.']
    filters = data['filters']
    lines.append(f"فیلتر: کاربر بله {filters.get('user') or 'همه'} | وضعیت {label(filters.get('status') or 'همه')} | نوع {filters.get('kind') or 'همه'}")
    if filters.get('since') or filters.get('until'):
        lines.append('بازه: ' + ' تا '.join(date_label(parse_date(filters[k])) if filters.get(k) else 'بدون محدودیت' for k in ('since','until')))
    for receipt, payment, user in rows[:10]:
        locked = service.protected_receipt(ctx.session, payment)
        lines.append(f"\n#{payment.id} — {user.first_name} {user.last_name} | بله: {user.bale_id}\n"
            f"{fmt(payment.submitted_at, ctx.config.tz)} | {label(payment.status)}\n"
            f"نوع: {receipt.kind} | فایل: {receipt.file_name or 'بدون نام'} | حجم: {str(receipt.file_size)+' بایت' if receipt.file_size is not None else 'نامشخص'}"
            + ('\nمحافظت‌شده تا پایان بررسی/رزرو/بازپرداخت' if locked else ''))
        if not locked:
            buttons.append((('✅ ' if payment.id in selected else '▫️ ') + f'انتخاب {payment.id}', f'filetoggle:{payment.id}:{offset}'))
        buttons.append((f'مشاهدهٔ رسید {payment.id}', f'review:{payment.id}'))
    if selected:
        buttons.append((f'حذف {len(selected)} انتخاب', 'filedelete'))
    ctx.respond('\n'.join(lines) + ('\nنتیجه‌ای ندارد.' if not rows else ''),
                keyboard(buttons + page_buttons(rows, 'filelist', offset)))


def filter_done(ctx, data):
    filters = {k:v for k,v in data.items() if k in {'since','until','user','kind','status','mode'} and v and v != 'all'}
    service.receipts(ctx.session, ctx.config, ctx.user, filters, limit=1)
    save_selection(ctx, {'filters':filters, 'ids':[]})
    listing(ctx)


def receipt_delete_done(ctx, data):
    count = service.delete_receipts(ctx.session, ctx.config, ctx.user, data['ids'], data['fingerprint'])
    save_selection(ctx, {'filters':selection(ctx)['filters'], 'ids':[]})
    ctx.respond(f'✅ {count} رسید/مرجع حذف شد؛ سابقهٔ مالی و حسابرسی حفظ شد.\n'
                'فضای محلی آزادشده: ۰ بایت. پیام‌ها و فایل‌های سرور بله حذف نشده‌اند.',
                keyboard([('بازگشت به فهرست', 'filelist:0')]))


def cleanup_preview(ctx, data):
    if data.get('until'):
        data = {**data, 'before':(parse_date(data['until']) + timedelta(days=1)).isoformat()}
    plan, stamp = service.cleanup_plan(ctx.session, ctx.config, ctx.user, data['before'], data.get('since'))
    if not plan:
        raise DomainError('در این بازه رزرو پایان‌یافتهٔ قابل پاک‌سازی وجود ندارد.')
    deletes = sum(op == 'delete' for _,op in plan)
    start(ctx, 'cleanup_confirm', {**data, 'fingerprint':stamp,
        'summary':f'حذف دائمی: {deletes}\nآرشیو با حفظ سابقهٔ مالی/حسابرسی: {len(plan)-deletes}\n'
                  'رزرو فعال، آینده و پروندهٔ مالی باز کنار گذاشته شده است. پشتیبان پیش از اجرا گرفته می‌شود.'})


def cleanup_done(ctx, data):
    deleted, archived = service.cleanup_reservations(ctx.session, ctx.config, ctx.user,
        data['before'], data.get('since'), data['fingerprint'])
    ctx.respond(f'✅ حذف واقعی: {deleted} | آرشیو: {archived}\nپشتیبان تهیه شد؛ سوابق مالی محفوظ است.\n'
                'حذف رکورد لزوماً اندازهٔ فایل SQLite را کاهش نمی‌دهد.', keyboard([('وضعیت پایگاه داده', 'storage')]))


optional_date = lambda v,c: None if v.strip() == '-' else parse_date(v).isoformat()
date_field = lambda key,title: Field(key,title,lambda v,c:parse_date(v).isoformat())
FORMS['file_filter'] = Form('فیلتر رسیدها / فایل‌ها', (
    Field('since','از تاریخ (شمسی)؛ «-» برای همه',optional_date),
    Field('until','تا تاریخ (شامل این روز)؛ «-» برای همه',optional_date),
    Field('user','شناسهٔ بلهٔ صاحب فایل؛ «-» برای همه',lambda v,c:None if v.strip()=='-' else number(v,1,2**52-1)),
    Field('status','وضعیت پرداخت',choices={'all':'همه', **{s.value:label(s) for s in PaymentStatus}}),
    Field('kind','نوع فایل / رسید',choices={'all':'همه','photo':'عکس','document':'فایل تصویری','text':'متنی'}),
), filter_done, Permission.PAYMENTS)
FORMS['receipt_delete'] = Form('تأیید حذف دائمی پیوست / توضیحات رسید؛ برگشت‌پذیر نیست', (), receipt_delete_done, Permission.PAYMENTS)
FORMS['cleanup_before'] = Form('مرحلهٔ اول: پاک‌سازی رزروهای پیش از تاریخ انتخابی', (
    date_field('before','همهٔ رزروهای پایان‌یافته پیش از این تاریخ؛ شمسی یا میلادی'),
), cleanup_preview, Permission.SETTINGS)
FORMS['cleanup_range'] = Form('مرحلهٔ اول: پاک‌سازی رزروها در بازهٔ تاریخ', (
    date_field('since','از تاریخ؛ شمسی یا میلادی'), date_field('until','تا تاریخ (شامل این روز)'),
), cleanup_preview, Permission.SETTINGS)
FORMS['cleanup_confirm'] = Form('مرحلهٔ دوم: تأیید نهایی پاک‌سازی', (), cleanup_done, Permission.SETTINGS)


def handle(ctx, action, text):
    parts = action.split(':') if action else []
    if not parts:
        return False
    route = parts[0]
    if route == 'storage':
        info = service.storage_info(ctx.session, ctx.config, ctx.user)
        ctx.guard = Permission.SETTINGS
        ctx.respond(f"🗄 پایگاه داده\nحجم DB و WAL: {info['bytes'] if info['bytes'] is not None else 'نامشخص'} بایت\n"
            f"رزروها: {info['reservations']} | آرشیوشده: {info['archived']}\nرسیدها: {info['receipts']} | مراجع فایل: {info['files']}\n"
            'فایل محلی کاربران: ۰ | تیکت‌ها فقط متن دارند. پشتیبان‌ها جداگانه حفظ می‌شوند.',
            keyboard([('پاک‌سازی پیش از تاریخ', 'cleanupbefore'), ('پاک‌سازی بازهٔ تاریخ', 'cleanuprange')]))
    elif route in {'cleanupbefore','cleanuprange'}:
        start(ctx, 'cleanup_before' if route == 'cleanupbefore' else 'cleanup_range')
    elif route in {'receipts', 'files'}:
        require(ctx.session, ctx.config, ctx.user, Permission.PAYMENTS)
        save_selection(ctx, {'filters':{'mode':route}, 'ids':[]})
        listing(ctx)
    elif route.startswith('file') and route in {'filelist','filefilter','filetoggle','fileselectall','fileclear','filedelete'}:
        data = selection(ctx)
        ctx.guard = Permission.PAYMENTS
        if route == 'filefilter':
            start(ctx, 'file_filter', {'mode':data['filters'].get('mode','receipts')})
        elif route == 'filedelete':
            rows, stamp, size = service.receipt_plan(ctx.session, ctx.config, ctx.user, data['ids'])
            start(ctx, 'receipt_delete', {'ids':data['ids'], 'fingerprint':stamp,
                'summary':f'انتخاب‌شده: {len(rows)}\nحجم اعلام‌شدهٔ پیوست‌ها در بله: {size} بایت (موارد نامشخص محاسبه نشده)\n'
                          'فضای محلی قابل آزادسازی: ۰ بایت. فقط مرجع و جزئیات پیوست حذف می‌شود؛ اطلاعات تراکنش حفظ می‌شود.'})
        else:
            if route == 'filetoggle':
                pid = number(parts[1],1)
                service.receipt_plan(ctx.session, ctx.config, ctx.user, [pid])
                chosen = set(data['ids']); chosen.symmetric_difference_update({pid})
                data['ids'] = sorted(chosen)
            elif route == 'fileselectall':
                data['ids'] = [p.id for _,p,_ in service.receipts(ctx.session,ctx.config,ctx.user,data['filters'])
                               if not service.protected_receipt(ctx.session,p)]
            elif route == 'fileclear':
                data['ids'] = []
            save_selection(ctx,data)
            listing(ctx, number(parts[-1]) if route in {'filelist','filetoggle'} else 0)
    else:
        return False
    return True
