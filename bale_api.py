"""Small HTTP adapter for the documented Bale Bot API (docs.bale.ai).

No Telegram library, guessed fields, public file URLs, or API payload logging.
"""

import hashlib
import re
import warnings
from io import BytesIO

import httpx
from PIL import Image, UnidentifiedImageError

from permissions import DomainError


class BaleError(Exception):
    def __init__(self, code=0, *, retry_after=0, unchanged=False, ambiguous=False, unsupported=False):
        super().__init__(f"Bale API failure ({code})")
        self.code = code
        self.retry_after = retry_after
        self.unchanged = unchanged
        self.ambiguous = ambiguous
        self.unsupported = unsupported


def plain_text(value):
    # Bale applies Markdown implicitly; prevent user text becoming links/markup.
    return value.translate(
        str.maketrans({"*": "＊", "_": "＿", "[": "［", "]": "］", "`": "ˋ"})
    )


class BaleClient:
    METHODS = frozenset(
        {
            "getMe",
            "getUpdates",
            "deleteWebhook",
            "getWebhookInfo",
            "sendMessage",
            "sendPhoto",
            "getFile",
            "answerCallbackQuery",
            "editMessageText",
            "editMessageReplyMarkup",
            "deleteMessage",
        }
    )

    def __init__(self, token, *, transport=None):
        if not re.fullmatch(r"[0-9]+:[A-Za-z0-9_-]+", token):
            raise ValueError("توکن بله تنظیم نشده یا قالب آن نامعتبر است.")
        self._base = f"https://tapi.bale.ai/bot{token}/"
        self._files = f"https://tapi.bale.ai/file/bot{token}/"
        self.http = httpx.AsyncClient(
            transport=transport,
            timeout=httpx.Timeout(40, connect=10),
            follow_redirects=False,
        )

    async def close(self):
        await self.http.aclose()

    async def call(self, method, **payload):
        if method not in self.METHODS:
            raise ValueError("Unsupported Bale method")
        if method == "answerCallbackQuery" and str(
            payload["callback_query_id"]
        ).startswith("1"):
            return True  # Documented older clients: all feedback is in chat as well.
        for key in ("text", "caption"):
            if key in payload:
                payload[key] = plain_text(payload[key])
        try:
            response = await self.http.post(self._base + method, json=payload)
            body = response.json()
            if not isinstance(body, dict):
                raise TypeError
        except (httpx.HTTPError, ValueError, TypeError):
            raise BaleError() from None
        if not response.is_success or body.get("ok") is not True:
            parameters = body.get("parameters") or {}
            delay = parameters.get("retry_after", 0)
            raise BaleError(
                body.get("error_code", response.status_code),
                retry_after=delay if isinstance(delay, (int, float)) else 0,
                unchanged="not modified" in str(body.get("description", "")).lower(),
                unsupported=any(term in str(body.get('description', '')).lower()
                                for term in ('unsupported', 'not supported', 'method not found')),
            )
        return body.get("result")

    async def receipt(self, file_id, limit):
        """Download only from Bale, with bounded bytes and image decompression."""
        info = await self.call("getFile", file_id=file_id)
        if not isinstance(info, dict):
            raise BaleError()
        path = info.get("file_path", "")
        if (
            not isinstance(path, str)
            or not re.fullmatch(r"[A-Za-z0-9_./-]+", path)
            or path.startswith("/")
            or ".." in path
        ):
            raise DomainError(
                "مسیر فایل دریافتی از بله معتبر نیست؛ تصویر را دوباره ارسال کنید."
            )
        if info.get("file_size", 0) > limit:
            raise DomainError("حجم تصویر رسید باید حداکثر ۵ مگابایت باشد.")
        data = bytearray()
        try:
            async with self.http.stream("GET", self._files + path) as response:
                if not response.is_success:
                    raise BaleError(response.status_code)
                async for chunk in response.aiter_bytes(chunk_size=64 * 1024):
                    data.extend(chunk)
                    if len(data) > limit:
                        raise DomainError("حجم تصویر رسید باید حداکثر ۵ مگابایت باشد.")
        except httpx.HTTPError:
            raise BaleError() from None
        try:
            with warnings.catch_warnings():
                warnings.simplefilter("error", Image.DecompressionBombWarning)
                with Image.open(BytesIO(data)) as img:
                    if (
                        img.format not in {"JPEG", "PNG"}
                        or img.width * img.height > 20_000_000
                    ):
                        raise ValueError
                    img.verify()
        except (
            UnidentifiedImageError,
            OSError,
            ValueError,
            SyntaxError,
            Image.DecompressionBombWarning,
            Image.DecompressionBombError,
        ):
            raise DomainError(
                "یک تصویر معتبر JPG یا PNG با حداکثر ۲۰ میلیون پیکسل ارسال کنید."
            ) from None
        return hashlib.sha256(data).hexdigest()
