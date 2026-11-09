"""Receipt/file selection and two-stage cleanup using the existing forms and menus."""
from datetime import timedelta

from database import put_setting
from handlers.food import page_buttons
from keyboards import keyboard
from models import PaymentStatus, Setting
from permissions import DomainError, Permission, allowed, require
from services import storage_service as service
from services.common import date_label, fmt, label, number, parse_date
from states import FORMS, Field, Form, start


def size_label(value):
    if value is None:
        return 'نامشخص'
    for unit in ('بایت', 'کیلوبایت', 'مگابایت', 'گیگابایت', 'ترابایت'):
        if value < 1024 or unit == 'ترابایت':
            return f'{value:.1f} {unit}'
        value /= 1024


def period_label(item):
    first, last = parse_date(item['since']), parse_date(item['before']) - timedelta(days=1)
    return date_label(first) if first == last else f'{date_label(first)} تا {date_label(last)}'


def period_buttons(prefix):
    return [(title, f'{prefix}:{unit}:0') for title, unit in
            (('📅 روزانه', 'day'), ('📆 هفتگی', 'week'), ('🗓 ماهانه', 'month'))]


def file_dates(ctx, unit, offset=0):
    ctx.route = f'filedates:{unit}:{offset}'
    ctx.guard = Permission.PAYMENTS
    data = selection(ctx)
    filters = {k:v for k,v in data['filters'].items() if k not in {'since','until'}}
    rows = service.periods(ctx.session, ctx.config, ctx.user, unit, filters)
    buttons = period_buttons('filedates')
    for item in rows[offset:offset+10]:
        name = period_label(item)
        buttons += [(f'{name} — {item["count"]} رسید', f'filedateview:{unit}:{item["since"]}'),
                    ('انتخاب / برداشتن فایل‌های قابل حذف این بازه', f'fileperiod:{unit}:{item["since"]}:{offset}')]
    buttons += [('🗑 حذف انتخاب‌ها', 'filedelete'), ('پاک کردن انتخاب', 'fileclear')]
    ctx.respond(f'📅 تاریخ بارگذاری\nانتخاب‌شده: {len(data["ids"])}\nابتدا بازه را مشاهده یا فایل‌های قابل حذف آن را انتخاب کنید.'
                + ('\nفایلی در این فیلتر وجود ندارد.' if not rows else ''),
                keyboard(buttons + page_buttons(rows[offset:offset+11], f'filedates:{unit}', offset)))


def cleanup_selection(ctx):
    require(ctx.session, ctx.config, ctx.user, Permission.SETTINGS)
    row = ctx.session.get(Setting, f'cleanup_selection:{ctx.user.id}')
    return dict(row.value) if row else {'unit':'day', 'starts':[]}


def clean_periods(ctx, unit, offset=0):
    ctx.route, ctx.guard = f'cleanperiods:{unit}:{offset}', Permission.SETTINGS
    rows = service.periods(ctx.session, ctx.config, ctx.user, unit)
    data = cleanup_selection(ctx)
    selected = set(data['starts']) if data['unit'] == unit else set()
    selected &= {r['since'] for r in rows}
    put_setting(ctx.session, f'cleanup_selection:{ctx.user.id}', {'unit':unit, 'starts':sorted(selected)})
    count = sum(r['count'] for r in rows if r['since'] in selected)
    buttons = [(('✅ ' if r['since'] in selected else '▫️ ') + period_label(r) + f' — {r["count"]} مورد',
                f'cleantoggle:{unit}:{r["since"]}:{offset}') for r in rows[offset:offset+10]]
    if selected:
        buttons += [('🗑 بررسی انتخاب‌ها', 'cleanpreview'), ('پاک کردن انتخاب', f'cleanreset:{unit}')]
    ctx.respond(f'🗄 بازه‌های دارای اطلاعات قدیمی قابل پاک‌سازی\nانتخاب‌شده: {len(selected)} بازه، {count} مورد\n'
                'روز یا بازه‌های موردنظر را با دکمه انتخاب کنید.' + ('\nموردی برای پاک‌سازی وجود ندارد.' if not rows else ''),
                keyboard(buttons + page_buttons(rows[offset:offset+11], f'cleanperiods:{unit}', offset)))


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
    buttons = [('🔎 فیلتر کاربر و نوع رسید', 'filefilter'), ('📅 انتخاب تاریخ', 'filedates:day:0'),
               ('انتخاب همهٔ موارد قابل حذف', 'fileselectall'), ('پاک کردن انتخاب', 'fileclear')]
    lines = ['📁 فایل‌های کاربران' if mode == 'files' else '🧾 مدیریت رسیدها',
             f'انتخاب‌شده: {len(selected)}',
             'فقط مرجع فایل در بله نگهداری می‌شود؛ نسخهٔ محلی نداریم.']
    filters = data['filters']
    kinds = {'photo':'عکس', 'document':'فایل تصویری', 'text':'متنی'}
    lines.append(f"فیلتر: کاربر بله {filters.get('user') or 'همه'} | وضعیت {label(filters.get('status') or 'همه')} | نوع {kinds.get(filters.get('kind'), 'همه')}")
    if filters.get('since') or filters.get('until'):
        lines.append('بازه: ' + ' تا '.join(date_label(parse_date(filters[k])) if filters.get(k) else 'بدون محدودیت' for k in ('since','until')))
    for receipt, payment, user in rows[:10]:
        locked = service.protected_receipt(ctx.session, payment)
        lines.append(f"\n#{payment.id} — {user.first_name} {user.last_name} | بله: {user.bale_id}\n"
            f"{fmt(payment.submitted_at, ctx.config.tz)} | {label(payment.status)}\n"
            f"نوع: {kinds.get(receipt.kind, 'نامشخص')} | فایل: {receipt.file_name or 'بدون نام'} | حجم: {size_label(receipt.file_size)}"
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
    ctx.error_text = (f'✅ {count} رسید/مرجع حذف شد؛ سابقهٔ مالی و حسابرسی حفظ شد.\n'
                      'فضای محلی آزادشده: ۰ بایت. پیام‌ها و فایل‌های سرور بله حذف نشده‌اند.')
    ctx.route = 'filelist:0'
    listing(ctx)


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
    if 'periods' in data:
        deleted, archived = service.cleanup_periods(ctx.session, ctx.config, ctx.user, data['periods'], data['fingerprint'])
        put_setting(ctx.session, f'cleanup_selection:{ctx.user.id}', {'unit':'day', 'starts':[]})
    else:
        deleted, archived = service.cleanup_reservations(ctx.session, ctx.config, ctx.user,
            data['before'], data.get('since'), data['fingerprint'])
    ctx.error_text = (f'✅ پاک‌سازی انجام شد. {deleted} مورد قدیمی پاک و {archived} مورد بایگانی شدند؛ اطلاعات مهم حفظ شدند.\n'
                      'نسخهٔ پشتیبان تهیه شد. کاهش حجم فایل پایگاه داده تضمین نمی‌شود.')
    ctx.route = 'database'
    handle(ctx, 'database', None)


def owner_choices(ctx):
    return {'-':'همهٔ کاربران', **{str(u.bale_id):f'{u.first_name} {u.last_name} — {u.bale_id}'
            for _, _, u in service.receipts(ctx.session, ctx.config, ctx.user, {})}}


optional_date = lambda v,c: None if v.strip() == '-' else parse_date(v).isoformat()
date_field = lambda key,title: Field(key,title,lambda v,c:parse_date(v).isoformat(),kind='date')
FORMS['file_filter'] = Form('فیلتر رسیدها / فایل‌ها', (
    Field('since','از تاریخ',optional_date,kind='date',optional=True),
    Field('until','تا تاریخ (شامل این روز)',optional_date,kind='date',optional=True),
    Field('user','صاحب فایل را انتخاب کنید',lambda v,c:None if v.strip()=='-' else number(v,1,2**52-1), choices=owner_choices),
    Field('status','وضعیت پرداخت',choices={'all':'همه', **{s.value:label(s) for s in PaymentStatus}}),
    Field('kind','نوع فایل / رسید',choices={'all':'همه','photo':'عکس','document':'فایل تصویری','text':'متنی'}),
), filter_done, Permission.PAYMENTS)
FORMS['receipt_delete'] = Form('⚠️ آیا این فایل‌ها پاک شوند؟', (), receipt_delete_done, Permission.PAYMENTS, confirm_label='✅ بله، پاک کن')
FORMS['cleanup_before'] = Form('مرحلهٔ اول: پاک‌سازی رزروهای پیش از تاریخ انتخابی', (
    date_field('before','📅 رزروهای پایان‌یافته پیش از تاریخ انتخابی'),
), cleanup_preview, Permission.SETTINGS)
FORMS['cleanup_range'] = Form('مرحلهٔ اول: پاک‌سازی رزروها در بازهٔ تاریخ', (
    date_field('since','📅 از تاریخ'), date_field('until','تا تاریخ (شامل این روز)'),
), cleanup_preview, Permission.SETTINGS)
FORMS['cleanup_confirm'] = Form('⚠️ آیا اطلاعات قدیمی انتخاب‌شده پاک‌سازی شوند؟', (), cleanup_done, Permission.SETTINGS, confirm_label='✅ بله، پاک کن')


def handle(ctx, action, text):
    parts = action.split(':') if action else []
    if not parts:
        return False
    route = parts[0]
    if route == 'filemanager':
        selection(ctx)
        ctx.guard = Permission.PAYMENTS
        buttons = [('📂 فایل‌های کاربران', 'files'), ('🧾 رسیدهای پرداخت', 'receipts'),
                   ('📅 انتخاب تاریخ', 'filedates:day:0'), ('🗑 حذف فایل‌های انتخاب‌شده', 'filedelete')]
        if allowed(ctx.session, ctx.config, ctx.user, Permission.SETTINGS):
            buttons.append(('💾 وضعیت حافظه', 'storage'))
        ctx.respond('📁 مدیریت فایل‌ها\nفایل‌ها را مشاهده و انتخاب کنید؛ سپس حذف انتخاب‌ها را تأیید کنید.', keyboard(buttons))
    elif route == 'storage':
        info = service.storage_info(ctx.session, ctx.config, ctx.user)
        ctx.guard = Permission.SETTINGS
        disk = info['disk']
        content = (f'ظرفیت کل: {size_label(disk["total"])}\nفضای استفاده‌شده: {size_label(disk["used"])}\n'
                   f'فضای خالی: {size_label(disk["free"])}\nمیزان استفاده: {disk["percent"]:.1f}٪\n'
                   f'وضعیت: {("عادی", "هشدار", "بحرانی", "بسیار بحرانی")[service.storage_level(disk["percent"])]}'
                   if disk else 'اطلاعات حافظه فعلاً در دسترس نیست.')
        ctx.respond('💾 وضعیت حافظه سرور\n' + content + f'\n\nپایگاه داده و تغییرات ذخیره‌شده: {size_label(info["bytes"])}\n'
                    'فایل محلی کاربران و رسیدها: ۰ بایت؛ فایل‌ها در بله نگهداری می‌شوند.\n'
                    'آمار بالا مربوط به کل دیسک میزبان پایگاه داده است و پشتیبان‌ها و سایر برنامه‌ها را هم شامل می‌شود.',
                    keyboard([('🔄 به‌روزرسانی', 'storage'), ('🗑 مدیریت فایل‌ها', 'filemanager'), ('🗄 مدیریت پایگاه داده', 'database')]))
    elif route == 'database':
        info = service.storage_info(ctx.session, ctx.config, ctx.user)
        ctx.guard = Permission.SETTINGS
        ctx.respond(f'🗄 مدیریت پایگاه داده\nرزروها: {info["reservations"]} | بایگانی‌شده: {info["archived"]}\n'
                    f'رسیدها: {info["receipts"]} | پیوست‌ها: {info["files"]}\nحجم: {size_label(info["bytes"])}\n'
                    f'فضای قابل استفادهٔ مجدد در پایگاه داده: {size_label(info["reusable_bytes"])}\n'
                    'فقط اطلاعات پایان‌یافته قابل انتخاب‌اند؛ سوابق مالی و اطلاعات مهم حفظ می‌شوند.',
                    keyboard(period_buttons('cleanperiods') + [('📊 به‌روزرسانی وضعیت', 'database'), ('💾 وضعیت حافظه', 'storage')]))
    elif route in {'cleanperiods', 'cleantoggle', 'cleanreset', 'cleanpreview'}:
        data = cleanup_selection(ctx)
        if route == 'cleanpreview':
            rows = service.periods(ctx.session, ctx.config, ctx.user, data['unit'])
            ranges = [r for r in rows if r['since'] in data['starts']]
            plan, stamp = service.selected_cleanup_plan(ctx.session, ctx.config, ctx.user, ranges)
            if not plan:
                raise DomainError('انتخاب خالی یا تغییر کرده است؛ دوباره بازه‌ها را انتخاب کنید.')
            deletes = sum(op == 'delete' for _, op in plan)
            start(ctx, 'cleanup_confirm', {'periods':ranges, 'fingerprint':stamp,
                  'summary':'\n'.join(period_label(r) for r in ranges) + f'\nتعداد: {len(plan)} مورد\n'
                            f'حذف: {deletes} | بایگانی با حفظ اطلاعات مهم: {len(plan)-deletes}\nپیش از اجرا پشتیبان تهیه می‌شود.'})
        else:
            unit = parts[1]
            if route == 'cleantoggle':
                valid = {r['since'] for r in service.periods(ctx.session, ctx.config, ctx.user, unit)}
                if parts[2] not in valid:
                    raise DomainError('این بازه دیگر مورد قابل پاک‌سازی ندارد.')
                selected = set(data['starts']) if data['unit'] == unit else set()
                selected.symmetric_difference_update({parts[2]})
                put_setting(ctx.session, f'cleanup_selection:{ctx.user.id}', {'unit':unit, 'starts':sorted(selected)})
            elif route == 'cleanreset':
                put_setting(ctx.session, f'cleanup_selection:{ctx.user.id}', {'unit':unit, 'starts':[]})
            clean_periods(ctx, unit, number(parts[-1]) if route != 'cleanreset' else 0)
    elif route in {'filedates', 'fileperiod', 'filedateview'}:
        data, unit = selection(ctx), parts[1]
        if route == 'filedates':
            file_dates(ctx, unit, number(parts[2]))
        else:
            filters = {k:v for k,v in data['filters'].items() if k not in {'since','until'}}
            available = {r['since']:r for r in service.periods(ctx.session, ctx.config, ctx.user, unit, filters)}
            period = available.get(parts[2])
            if not period:
                raise DomainError('بازهٔ انتخابی دیگر فایلی ندارد.')
            filters.update(since=period['since'], until=(parse_date(period['before'])-timedelta(days=1)).isoformat())
            if route == 'filedateview':
                save_selection(ctx, {**data, 'filters':filters})
                ctx.route = 'filelist:0'
                listing(ctx)
            else:
                ids = {p.id for _, p, _ in service.receipts(ctx.session, ctx.config, ctx.user, filters)
                       if not service.protected_receipt(ctx.session, p)}
                chosen = set(data['ids'])
                chosen = chosen - ids if ids <= chosen else chosen | ids
                save_selection(ctx, {**data, 'ids':sorted(chosen)})
                file_dates(ctx, unit, number(parts[3]))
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
                'summary':f'تعداد: {len(rows)} فایل / رسید\nحجم اعلام‌شدهٔ پیوست‌ها در بله: {size_label(size)} (موارد نامشخص محاسبه نشده)\n'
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
