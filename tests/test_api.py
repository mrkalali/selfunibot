import asyncio
import json
from io import BytesIO

import httpx
import pytest
from PIL import Image

from bale_api import BaleClient, BaleError
from permissions import DomainError


def jpeg():
    output = BytesIO()
    Image.new("RGB", (4, 4), "white").save(output, "JPEG")
    return output.getvalue()


def test_documented_api_contract_and_old_client():
    requests = []

    def mock(request):
        requests.append((request.url.path, json.loads(request.content)))
        return httpx.Response(200, json={"ok": True, "result": []})

    async def exercise():
        api = BaleClient("123:test_token", transport=httpx.MockTransport(mock))
        await api.call("getUpdates", offset=12, limit=50, timeout=20)
        await api.call(
            "sendMessage",
            chat_id=45,
            text="سلام",
            reply_markup={
                "inline_keyboard": [[{"text": "خانه", "callback_data": "home"}]]
            },
        )
        await api.call("answerCallbackQuery", callback_query_id="1-old")
        await api.call("answerCallbackQuery", callback_query_id="2-new")
        await api.call("editMessageText", chat_id=45, message_id=3, text="متن جدید")
        await api.call('editMessageReplyMarkup', chat_id=45, message_id=3,
                       reply_markup={'inline_keyboard': []})
        await api.call("deleteMessage", chat_id=45, message_id=3)
        await api.close()

    asyncio.run(exercise())
    assert len(requests) == 6
    assert requests[0] == (
        "/bot123:test_token/getUpdates",
        {"offset": 12, "limit": 50, "timeout": 20},
    )
    assert (
        requests[1][1]["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
        == "home"
    )
    assert all("parse_mode" not in body for _, body in requests)


@pytest.mark.parametrize(
    "status,body",
    [
        (200, {"ok": False, "error_code": 400}),
        (429, {"ok": False, "error_code": 429, "parameters": {"retry_after": 7}}),
    ],
)
def test_http_and_api_errors_no_secret_in_exception(status, body):
    async def exercise():
        api = BaleClient(
            "123:private_token",
            transport=httpx.MockTransport(lambda r: httpx.Response(status, json=body)),
        )
        with pytest.raises(BaleError) as error:
            await api.call("sendMessage", chat_id=1, text="private-message")
        assert "private" not in str(error.value)
        assert error.value.code == body["error_code"]
        if status == 429:
            assert error.value.retry_after == 7
        await api.close()

    asyncio.run(exercise())


def test_secure_receipt_download_hash():
    content = jpeg()
    paths = []

    def mock(request):
        paths.append(request.url.path)
        if request.url.path.endswith("getFile"):
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "result": {
                        "file_id": "image",
                        "file_size": len(content),
                        "file_path": "photos/receipt.jpg",
                    },
                },
            )
        return httpx.Response(200, content=content)

    async def exercise():
        import hashlib

        api = BaleClient("123:test", transport=httpx.MockTransport(mock))
        assert (
            await api.receipt("image", 5_000_000) == hashlib.sha256(content).hexdigest()
        )
        await api.close()

    asyncio.run(exercise())
    assert paths == ["/bot123:test/getFile", "/file/bot123:test/photos/receipt.jpg"]


@pytest.mark.parametrize(
    "path",
    [
        "https://evil.example/receipt",
        "../receipt",
        "/root/receipt",
        "a/%2e%2e/file",
        "https://tapi.bale.ai.evil.test/file/bot123:test/photo",
    ],
)
def test_receipt_path_restricted_to_bale(path):
    async def exercise():
        api = BaleClient(
            "123:test",
            transport=httpx.MockTransport(
                lambda r: httpx.Response(
                    200, json={"ok": True, "result": {"file_path": path}}
                )
            ),
        )
        with pytest.raises(DomainError):
            await api.receipt("file", 1000)
        await api.close()

    asyncio.run(exercise())


@pytest.mark.parametrize(
    "content,limit", [(b"<script>hello</script>", 5000), (b"a" * 100, 10)]
)
def test_receipt_rejects_non_image_and_oversize(content, limit):
    def mock(request):
        if request.url.path.endswith("getFile"):
            return httpx.Response(
                200, json={"ok": True, "result": {"file_path": "photos/img.jpg"}}
            )
        return httpx.Response(200, content=content)

    async def exercise():
        api = BaleClient("123:test", transport=httpx.MockTransport(mock))
        with pytest.raises(DomainError):
            await api.receipt("image", limit)
        await api.close()

    asyncio.run(exercise())


@pytest.mark.parametrize('description', ['Unsupported operation', 'Method not found', 'Method is not supported'])
def test_unsupported_method_classification_without_logging_description(description):
    async def exercise():
        api = BaleClient('123:secret', transport=httpx.MockTransport(
            lambda r: httpx.Response(400, json={'ok': False, 'error_code': 400,
                                               'description': description})))
        try:
            with pytest.raises(BaleError) as error:
                await api.call('deleteMessage', chat_id=103, message_id=1)
            assert error.value.unsupported
            assert description not in str(error.value) and 'secret' not in str(error.value)
        finally:
            await api.close()
    asyncio.run(exercise())
