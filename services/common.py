import re
from datetime import UTC, date, datetime, timedelta, time
from zoneinfo import ZoneInfo

import jdatetime

from permissions import DomainError

DIGITS = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789")
LABELS = {
    "STUDENT": "دانشجو",
    "STAFF": "کارمند",
    "FACULTY": "هیئت علمی",
    "OTHER": "سایر",
    "GUEST": "مهمان",
    "SUPER_ADMIN": "ادمین اصلی",
    "GENERAL_MANAGER": "مدیر کل",
    "CAFETERIA_MANAGER": "مدیر سلف",
    "FINANCIAL_MANAGER": "مدیر مالی",
    "CHEF": "آشپز",
    "MALE": "مرد",
    "FEMALE": "زن",
    "UNDISCLOSED": "عدم اعلام",
    "BREAKFAST": "صبحانه",
    "LUNCH": "ناهار",
    "DINNER": "شام",
    "PENDING_PAYMENT": "در انتظار پرداخت",
    "PAYMENT_REVIEW": "در حال بررسی رسید",
    "CONFIRMED": "تأییدشده",
    "CANCELLED": "لغوشده",
    "EXPIRED": "منقضی‌شده",
    "COLLECTED": "دریافت اعلام‌شده",
    "PENDING": "در انتظار ارسال رسید",
    "SUBMITTED": "در صف بررسی",
    "APPROVED": "پرداخت تأییدشده",
    "REJECTED": "ردشده",
    "CORRECTION_REQUESTED": "نیازمند اصلاح",
    "OPEN": "باز",
    "IN_PROGRESS": "در حال پیگیری",
    "ANSWERED": "پاسخ داده‌شده",
    "CLOSED": "بسته",
    "NORMAL": "عادی",
    "HIGH": "فوری",
    "true": "بله",
    "false": "خیر",
    "all": "همه کاربران",
    "day": "روزانه",
    "month": "ماهانه",
    "year": "سالانه",
}


def label(value):
    return LABELS.get(str(value), str(value))


def clean(value, maximum=800, minimum=1):
    value = value.strip()
    if not minimum <= len(value) <= maximum or any(
        ord(c) < 32 and c != "\n" for c in value
    ):
        raise DomainError(f"متن باید بین {minimum} و {maximum} نویسه باشد.")
    return value


def number(value, minimum=0, maximum=1_000_000_000):
    value = str(value).translate(DIGITS).strip()
    if not re.fullmatch(r"[0-9]+", value) or not minimum <= int(value) <= maximum:
        raise DomainError(f"عددی بین {minimum} و {maximum} وارد کنید.")
    return int(value)


def phone(value):
    value = value.translate(DIGITS).replace(" ", "").replace("-", "")
    if value.startswith("+98"):
        value = "0" + value[3:]
    if not re.fullmatch(r"09[0-9]{9}", value):
        raise DomainError("شماره همراه را با قالب ۰۹۱۲۱۲۳۴۵۶۷ وارد کنید.")
    return value


def identity(value):
    value = value.translate(DIGITS).strip().upper()
    if not re.fullmatch(r"[A-Z0-9-]{3,32}", value):
        raise DomainError(
            "شماره دانشجویی یا پرسنلی باید ۳ تا ۳۲ رقم یا حرف لاتین باشد."
        )
    return value


def parse_date(value):
    value = value.translate(DIGITS).strip()
    try:
        if "/" in value:
            return jdatetime.date(*map(int, value.split("/"))).togregorian()
        return date.fromisoformat(value)
    except (ValueError, TypeError):
        raise DomainError(
            "تاریخ را شمسی مانند ۱۴۰۵/۰۸/۱۱ یا میلادی مانند 2026-11-02 وارد کنید."
        ) from None


def parse_datetime(value, tz):
    try:
        day, time = value.translate(DIGITS).strip().split()
        hour, minute = map(int, time.split(":"))
        d = parse_date(day)
        return datetime(d.year, d.month, d.day, hour, minute, tzinfo=tz).astimezone(UTC)
    except (ValueError, TypeError):
        raise DomainError("تاریخ و ساعت را مانند ۱۴۰۵/۰۸/۱۱ ۱۲:۳۰ وارد کنید.") from None


def fmt(value, tz):
    if isinstance(value, datetime):
        local = value.astimezone(tz)
        return jdatetime.datetime.fromgregorian(datetime=local).strftime(
            "%Y/%m/%d %H:%M"
        )
    return jdatetime.date.fromgregorian(date=value).strftime("%Y/%m/%d")


def money(amount):
    return f"{amount:,} ریال"


TEHRAN = ZoneInfo('Asia/Tehran')
WEEKDAYS = ('دوشنبه', 'سه‌شنبه', 'چهارشنبه', 'پنجشنبه', 'جمعه', 'شنبه', 'یکشنبه')


def today(now=None):
    from models import utcnow
    return (now or utcnow()).astimezone(TEHRAN).date()


def date_label(day):
    return f"{WEEKDAYS[day.weekday()]} {fmt(day, TEHRAN)}"


def week_start(day):
    return day - timedelta(days=(day.weekday() + 2) % 7)


def deadline(day):
    return datetime.combine(day - timedelta(days=1), time(23), TEHRAN).astimezone(UTC)


def future_date(value):
    day = parse_date(value)
    if day < today():
        raise DomainError('انتخاب تاریخ گذشته مجاز نیست.')
    return day


def first_bookable_day():
    from models import utcnow
    local = utcnow().astimezone(TEHRAN)
    return local.date() + timedelta(days=2 if local.hour >= 23 else 1)
