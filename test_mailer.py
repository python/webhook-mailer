import asyncio
import hmac
import json
from unittest.mock import AsyncMock, Mock

import aiohttp
import aiosmtplib
import aiosmtplib.response
import pytest

from aiohttp.helpers import sentinel
from aiohttp import streams
from aiohttp.base_protocol import BaseProtocol
from aiohttp.test_utils import make_mocked_request

import mailer

diff = """\
diff --git a/.gitignore b/.gitignore
index c2b4fc703f7c..e0d0685fa7da 100644
--- a/.gitignore
+++ b/.gitignore
@@ -93,3 +93,4 @@ htmlcov/
 Tools/msi/obj
 Tools/ssl/amd64
 Tools/ssl/win32
+foo
"""

data_with_commits = {
    "ref": "refs/heads/master",
    "commits": [
        {
            "id": "2d420b342509e6c2b597af82ea74c4cbb13e2abd",
            "message": "Update .gitignore\n(cherry picked from commit 9d9ed0e5cceef45fd63dc1f7b3fe6e695da16e83)",
            "timestamp": "2017-02-08T15:37:50+03:00",
            "url": "https://github.com/python/cpython/commit/2d420b342509e6c2b597af82ea74c4cbb13e2abd",
            "author": {
                "name": "cbiggles",
                "email": "berker.peksag+cbiggles@gmail.com",
                "username": "cbiggles",
            },
            "committer": {
                "name": "Berker Peksag",
                "email": "berker.peksag@gmail.com",
                "username": "berkerpeksag",
            },
            "added": [],
            "removed": [],
            "modified": [".gitignore"],
        },
    ],
}

data_with_pusher = {
    **data_with_commits,
    "pusher": {
        "name": "Berker Peksag",
        "email": "berker.peksag@gmail.com",
        "username": "berkerpeksag",
    },
}


class FakeSMTP(aiosmtplib.SMTP):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.sent_mails = []

    async def ehlo(self):
        return aiosmtplib.response.SMTPResponse(250, "EHLO")

    async def login(self, username, password):
        return aiosmtplib.response.SMTPResponse(235, "AUTH")

    async def connect(self, *args, **kwargs):
        return aiosmtplib.response.SMTPResponse(100, "ok")

    async def send_message(
        self,
        message,
        sender=None,
        recipients=None,
        mail_options=None,
        rcpt_options=None,
        timeout=None,
    ):
        self.sent_mails.append(message)
        return {}, "Ok"


class FakeDiffResponse:

    status = 200

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        pass

    async def text(self):
        return diff


class FakeDiffFetcherClient:
    def get(self, url):
        if (
            url
            == "https://github.com/python/cpython/commit/2d420b342509e6c2b597af82ea74c4cbb13e2abd.diff"
        ):
            return FakeDiffResponse()
        raise NotImplementedError


def make_request(method, path, *, headers=sentinel, data=None):
    if headers is sentinel:
        headers = {"Content-Type": "application/json"}
    elif "Content-Type" not in headers:
        headers["Content-Type"] = "application/json"
    if data is not None:
        data = json.dumps(data).encode()
        payload = streams.StreamReader(
            protocol=BaseProtocol(asyncio.get_event_loop()),
            limit=2**16,  # default?
        )
        payload.feed_data(data)
        payload.feed_eof()
        headers.update({"Content-Length": str(len(data))})
    else:
        payload = sentinel
    return make_mocked_request(method, path, headers=headers, payload=payload)


async def test_wrong_content_type():
    smtp = FakeSMTP(hostname="localhost", port=1025)
    client = FakeDiffFetcherClient()
    request = make_request(
        "POST", "/", headers={"content-type": "application/octet-stream"}
    )
    event = mailer.PushEvent(client, smtp, request)
    with pytest.raises(mailer.ResponseExit) as exc:
        await event.process()
    assert (
        str(exc.value)
        == "can only accept application/json, not application/octet-stream"
    )


async def test_empty_commits():
    data = data_with_commits.copy()
    del data["commits"]
    smtp = FakeSMTP(hostname="localhost", port=1025)
    client = FakeDiffFetcherClient()
    request = make_request("POST", "/", data=data)
    event = mailer.PushEvent(client, smtp, request)
    with pytest.raises(mailer.ResponseExit) as exc:
        await event.process()
    assert str(exc.value) == "There is no commit to be processed."


async def test_invalid_branch_name():
    data = data_with_commits.copy()
    data["ref"] = "refs/heads/invalid"
    smtp = FakeSMTP(hostname="localhost", port=1025)
    client = FakeDiffFetcherClient()
    request = make_request("POST", "/", data=data)
    event = mailer.PushEvent(client, smtp, request)
    with pytest.raises(mailer.ResponseExit) as exc:
        await event.process()
    assert str(exc.value) == "Invalid branch name."


async def test_unexpected_repository():
    data = data_with_commits.copy()
    data["commits"] = [data["commits"][0].copy()]
    data["commits"][0][
        "url"
    ] = "https://github.com/fayton/cpython/commit/2d420b342509e6c2b597af82ea74c4cbb13e2abd"
    smtp = FakeSMTP(hostname="localhost", port=1025)
    client = Mock(wraps=FakeDiffFetcherClient())
    request = make_request("POST", "/", data=data)
    event = mailer.PushEvent(client, smtp, request)
    with pytest.raises(mailer.ResponseExit) as exc:
        await event.process()
    assert str(exc.value) == "Malformed payload"
    assert exc.value.response.status == 400
    client.get.assert_not_called()
    assert smtp.sent_mails == []


@pytest.mark.parametrize(
    ("secret", "signature", "status"),
    [
        (None, None, 200),
        ("", None, 200),
        ("test-secret", "valid", 200),
        ("test-secret", None, 403),
        ("test-secret", "sha256=é", 403),
        ("test-secret", "tampered", 403),
    ],
)
async def test_webhook_signature(
    aiohttp_client, monkeypatch, secret, signature, status
):
    monkeypatch.setattr(mailer, "GITHUB_WEBHOOK_SECRET", secret)
    smtp = FakeSMTP(hostname="localhost", port=1025)
    smtp_factory = Mock(return_value=smtp)
    fetch_diff = AsyncMock(return_value=diff)
    monkeypatch.setattr(mailer.aiosmtplib, "SMTP", smtp_factory)
    monkeypatch.setattr(mailer, "fetch_diff", fetch_diff)
    client = await aiohttp_client(mailer.application())

    body = json.dumps({**data_with_commits, "extra": "é"}, ensure_ascii=False, indent=2)
    body = body.encode("utf-8")
    headers = {"Content-Type": "application/json"}
    if signature in ("valid", "tampered"):
        digest = hmac.new(secret.encode("utf-8"), body, "sha256").hexdigest()
        headers["X-Hub-Signature-256"] = f"sha256={digest}"
        if signature == "tampered":
            body += b"\n"
    elif signature is not None:
        headers["X-Hub-Signature-256"] = signature

    async with client.post("/", data=body, headers=headers) as response:
        assert response.status == status
    if status == 200:
        assert len(smtp.sent_mails) == 1
    else:
        smtp_factory.assert_not_called()
        fetch_diff.assert_not_called()


async def test_send_email():
    smtp = FakeSMTP(hostname="localhost", port=1025)
    client = FakeDiffFetcherClient()
    request = make_request("POST", "/", data=data_with_commits)
    event = mailer.PushEvent(client, smtp, request)
    resp = await event.process()
    assert resp == "Ok"
    assert len(smtp.sent_mails) == 1
    mail = smtp.sent_mails[0]
    assert mail["From"] == "Berker Peksag <sender@example.com>"
    assert mail["To"] == "recipient@example.com"
    assert mail["Subject"] == "Update .gitignore"
    assert (
        "(cherry picked from commit 9d9ed0e5cceef45fd63dc1f7b3fe6e695da16e83)"
        not in mail["Subject"]
    )
    body = mail.get_body().as_string()
    # TODO: We probably need a FakeDiff object to avoid making HTTP requests.
    assert diff in body


async def test_github_as_committer():
    data = data_with_commits.copy()
    data["commits"][0]["committer"] = {
        "name": "GitHub",
        "email": "noreply@github.com",
        "username": "web-flow",
    }
    smtp = FakeSMTP(hostname="localhost", port=1025)
    client = FakeDiffFetcherClient()
    request = make_request("POST", "/", data=data)
    event = mailer.PushEvent(client, smtp, request)
    resp = await event.process()
    assert resp == "Ok"
    assert len(smtp.sent_mails) == 1
    mail = smtp.sent_mails[0]
    assert mail["From"] == "cbiggles <sender@example.com>"


async def test_github_as_committer_with_pusher():
    data = data_with_pusher.copy()
    data["commits"][0]["committer"] = {
        "name": "GitHub",
        "email": "noreply@github.com",
        "username": "web-flow",
    }
    smtp = FakeSMTP(hostname="localhost", port=1025)
    client = FakeDiffFetcherClient()
    request = make_request("POST", "/", data=data)
    event = mailer.PushEvent(client, smtp, request)
    resp = await event.process()
    assert resp == "Ok"
    assert len(smtp.sent_mails) == 1
    mail = smtp.sent_mails[0]
    assert mail["From"] == "Berker Peksag <sender@example.com>"
    assert "committer: Berker Peksag <berker.peksag@gmail.com>" in str(mail)
