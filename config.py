"""Environment configuration; secrets never enter repr or logs."""

import os
from dataclasses import dataclass, field
from pathlib import Path
from zoneinfo import ZoneInfo

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent


@dataclass(frozen=True)
class Config:
    bot_token: str = field(default="", repr=False)
    super_admin_ids: frozenset[int] = frozenset()
    database_url: str = "sqlite:///selfunibot.db"
    timezone: str = "Asia/Tehran"
    registration_approval: bool = False
    allow_undisclosed_gender: bool = True
    gender_reports: bool = True
    allow_multiple_reservations: bool = False
    hold_minutes: int = 30
    review_hold_minutes: int = 1440
    receipt_max_bytes: int = 5 * 1024 * 1024

    @property
    def tz(self):
        return ZoneInfo(self.timezone)

    @classmethod
    def load(cls):
        load_dotenv(ROOT / ".env")

        def flag(name, default):
            value = os.getenv(name, str(default)).lower()
            if value not in {"true", "false", "1", "0"}:
                raise ValueError(f"مقدار تنظیم {name} باید true یا false باشد.")
            return value in {"true", "1"}

        ids = frozenset(
            int(x.strip())
            for x in os.getenv("SUPER_ADMIN_IDS", "").split(",")
            if x.strip()
        )
        if any(x <= 0 for x in ids):
            raise ValueError("شناسه مدیر باید عدد مثبت باشد.")
        cfg = cls(
            bot_token=os.getenv("BOT_TOKEN", "").strip(),
            super_admin_ids=ids,
            database_url=os.getenv("DATABASE_URL", "sqlite:///selfunibot.db"),
            timezone=os.getenv("TIMEZONE", "Asia/Tehran"),
            registration_approval=flag("REGISTRATION_APPROVAL", False),
            allow_undisclosed_gender=flag("ALLOW_UNDISCLOSED_GENDER", True),
            gender_reports=flag("GENDER_REPORTS", True),
            allow_multiple_reservations=flag("ALLOW_MULTIPLE_RESERVATIONS", False),
            hold_minutes=int(os.getenv("HOLD_MINUTES", "30")),
            review_hold_minutes=int(os.getenv("REVIEW_HOLD_MINUTES", "1440")),
        )
        _ = cfg.tz
        if cfg.timezone != 'Asia/Tehran':
            raise ValueError('منطقه زمانی این سامانه باید Asia/Tehran باشد.')
        if (
            not 1 <= cfg.hold_minutes <= 10080
            or not 1 <= cfg.review_hold_minutes <= 10080
        ):
            raise ValueError("مدت نگهداری ظرفیت باید بین ۱ تا ۱۰۰۸۰ دقیقه باشد.")
        return cfg
