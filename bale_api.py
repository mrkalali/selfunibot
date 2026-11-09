"""Small HTTP adapter for the documented Bale Bot API (docs.bale.ai).

No Telegram library, guessed fields, public file URLs, or API payload logging.
"""

import hashlib
import re
import warnings
import asyncio
import logging
from io import BytesIO
from urllib.parse import quote, unquote, urlsplit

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


class ReceiptDigest(str):
    """Backward-compatible digest with locally extracted, untrusted OCR facts."""
    def __new__(cls, digest, analysis):
        value = super().__new__(cls,digest)
        value.analysis = analysis
        return value


def plain_text(value):
    # Bale applies Markdown implicitly; prevent user text becoming links/markup.
    return value.translate(
        str.maketrans({"*": "＊", "_": "＿", "[": "［", "]": "］", "`": "ˋ"})
    )


def receipt_attachment(message, limit):
    """Normalize documented PhotoSize[] and Document updates, including Bale Web."""
    if message.get('photo'):
        photos = message['photo']
        if not isinstance(photos, list) or not all(isinstance(p, dict) for p in photos):
            raise DomainError('قالب تصویر معتبر نیست؛ دوباره عکس را ارسال کنید.')
        item = max(photos, key=lambda p: p.get('width', 0) * p.get('height', 0))
        kind = 'photo'
    else:
        item, kind = message.get('document'), 'document'
        if not isinstance(item, dict) or message.get('animation'):
            raise DomainError('فقط تصویر JPG یا PNG، به صورت عکس یا فایل، پذیرفته می‌شود.')
        # Client filenames/MIME are hints only. The bounded download is decoded
        # below before accepting any file, including mislabeled Web attachments.
    file_id = item.get('file_id')
    if not isinstance(file_id, str) or not 1 <= len(file_id) <= 512:
        raise DomainError('شناسه فایل بله معتبر نیست؛ فایل را دوباره ارسال کنید.')
    size = item.get('file_size')
    if size is not None and (type(size) is not int or not 0 <= size <= limit):
        raise DomainError('حجم تصویر رسید باید حداکثر ۵ مگابایت باشد.')
    return {'file_id': file_id, 'kind': kind, 'file_size': size,
            'file_name': str(item.get('file_name', ''))[:255] or None,
            'mime_type': str(item.get('mime_type', ''))[:80] or None}


class BaleClient:
    METHODS = frozenset(
        {
            "getMe",
            "getUpdates",
            "deleteWebhook",
            "getWebhookInfo",
            "sendMessage",
            "sendPhoto",
            "sendDocument",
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

    def file_url(self, path):
        # getFile returns a remote resource, not an OS path. Permit normal URL
        # encoding/Unicode; never forward the bot token to another origin.
        try:
            if not isinstance(path,str) or not path or len(path)>4096 or any(ord(c)<32 for c in path) or '\\' in path:
                raise ValueError
            parts=urlsplit(path)
            if parts.scheme or parts.netloc or path.startswith('/'):
                if not path.startswith(self._files):
                    raise ValueError
                path=path[len(self._files):]
                parts=urlsplit(path)
            if parts.fragment or parts.scheme or parts.netloc:
                raise ValueError
            decoded=parts.path
            for _ in range(3):
                decoded=unquote(decoded)
            if not decoded or decoded.startswith('/') or '\\' in decoded or any(ord(c)<32 for c in decoded) or any(p in {'.','..'} for p in decoded.split('/')):
                raise ValueError
            encoded=quote(decoded,safe='/~!$&\'()*+,;=:@-._')
            return self._files+encoded+('?' + parts.query if parts.query else '')
        except (ValueError, TypeError):
            logging.getLogger(__name__).warning('receipt_file_path_rejected')
            raise DomainError('بله نشانی دانلود قابل‌استفاده‌ای برنگرداند؛ دوباره ارسال کنید یا از اعلام پرداخت بدون تصویر استفاده کنید.') from None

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
            if method == 'sendDocument' and '_csv_text' in payload:
                content = payload.pop('_csv_text').encode('utf-8-sig')
                name = payload.pop('_csv_name')
                response = await self.http.post(self._base + method, data=payload,
                    files={'document':(name,content,'text/csv')})
            else:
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
        url = self.file_url(info.get('file_path'))
        size=info.get('file_size',0)
        if type(size) is not int or size<0 or size > limit:
            raise DomainError("حجم تصویر رسید باید حداکثر ۵ مگابایت باشد.")
        data = bytearray()
        try:
            async with self.http.stream("GET", url) as response:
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
                        img.format not in {"JPEG", "PNG", "WEBP", "BMP", "TIFF", "GIF", "AVIF", "HEIF", "HEIC"}
                        or img.width * img.height > 20_000_000
                        or getattr(img, 'n_frames', 1) != 1
                    ):
                        raise ValueError
                    img.verify()
                # verify() alone does not decode pixel data for every format.
                with Image.open(BytesIO(data)) as img:
                    img.load()
        except (
            UnidentifiedImageError,
            OSError,
            ValueError,
            SyntaxError,
            Image.DecompressionBombWarning,
            Image.DecompressionBombError,
        ):
            raise DomainError(
                "تصویر خراب یا پشتیبانی‌نشده است؛ JPG، PNG یا WEBP تک‌تصویری (حداکثر ۲۰ میلیون پیکسل) بفرستید."
            ) from None
        from services.receipt_ocr import read_image
        analysis = await asyncio.to_thread(read_image, bytes(data))
        return ReceiptDigest(hashlib.sha256(data).hexdigest(),analysis)
