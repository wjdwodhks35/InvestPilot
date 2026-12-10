import json
import logging

import httpx
import pytest
from cryptography.fernet import Fernet
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

from app import alerts
from app.engine import Engine
from app.settings import SettingsStore
from app.telegram_bot import TelegramBot
from app.telegram_settings import create_telegram_router, latest_private_chat

TOKEN = "123456789:" + "A" * 35


class FakeTelegram:
    def __init__(self):
        self.calls = []
        self.updates = []
        self.fail = None

    def __call__(self, request):
        method = request.url.path.rsplit("/", 1)[1]
        body = json.loads(request.content or b"{}")
        self.calls.append((request.url.path, method, body))
        if self.fail:
            return httpx.Response(self.fail, json={"ok": False})
        if method == "getMe":
            return httpx.Response(200, json={"ok": True, "result": {"username": "my_pilot_bot"}})
        if method == "getUpdates":
            return httpx.Response(200, json={"ok": True, "result": self.updates})
        return httpx.Response(200, json={"ok": True, "result": {}})


def make_app(tmp_path, monkeypatch, key=None, user="owner"):
    for name in ("TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID", "RENDER_EXTERNAL_URL"):
        monkeypatch.delenv(name, raising=False)
    store = SettingsStore(tmp_path / "settings.db", Fernet.generate_key() if key is None else key, database_url="")
    monitor = alerts.AlertMonitor(None)
    fake = FakeTelegram()
    app = FastAPI()

    @app.middleware("http")
    async def as_user(request: Request, call_next):
        request.state.user_id = user
        return await call_next(request)

    factory = lambda: httpx.AsyncClient(transport=httpx.MockTransport(fake))
    engine = Engine(tmp_path / "paper.db")
    bot = TelegramBot(monitor, None, lambda: engine, client_factory=factory)
    app.include_router(create_telegram_router(store, monitor, bot, factory))
    return TestClient(app), store, monitor, fake, tmp_path / "settings.db"


def private_update(chat_id, first_name="재완"):
    return {"update_id": chat_id, "message": {"chat": {"id": chat_id, "type": "private", "first_name": first_name}}}


def test_token_then_one_message_connects_chat(tmp_path, monkeypatch, caplog):
    client, store, monitor, fake, path = make_app(tmp_path, monkeypatch)
    status = client.get("/api/settings/telegram").json()
    assert status["source"] == "unconfigured" and status["storage_ready"] and not status["token_saved"]

    with caplog.at_level(logging.DEBUG):
        response = client.put("/api/settings/telegram", json={"bot_token": f"  {TOKEN} "})
    assert response.status_code == 200
    status = response.json()
    assert status["waiting_for_message"] and status["bot_link"] == "https://t.me/my_pilot_bot"
    assert TOKEN not in response.text and TOKEN not in caplog.text
    assert TOKEN.encode() not in path.read_bytes()
    assert not monitor.alerts_enabled

    # No message yet: polling answers quietly.
    response = client.post("/api/settings/telegram/detect")
    assert response.status_code == 200 and response.json()["found"] is False

    fake.updates = [private_update(111, "다른사람"),
                    {"update_id": 2, "message": {"chat": {"id": -5, "type": "group"}}},
                    private_update(222)]
    response = client.post("/api/settings/telegram/detect")
    body = response.json()
    assert body["found"] and body["chat_saved"] and body["chat_label"] == "재완" and body["source"] == "saved"
    assert "222" not in response.text
    assert monitor.alerts_enabled and monitor.chat_id == "222" and monitor.token == TOKEN
    assert fake.calls[-1][1] == "sendMessage" and fake.calls[-1][2]["chat_id"] == "222"
    assert store.load_secret("telegram")["chat_id"] == "222"

    assert client.post("/api/settings/telegram/test").json()["ok"]
    assert fake.calls[-1][1] == "sendMessage"

    status = client.delete("/api/settings/telegram").json()
    assert status["source"] == "unconfigured" and not status["token_saved"] and not monitor.alerts_enabled


def test_invalid_and_rejected_tokens(tmp_path, monkeypatch):
    client, store, monitor, fake, _ = make_app(tmp_path, monkeypatch)
    for bad in ({"bot_token": "not-a-token"}, {"bot_token": TOKEN, "extra": 1}, {}):
        assert client.put("/api/settings/telegram", json=bad).status_code == 400
    assert fake.calls == []
    fake.fail = 401
    response = client.put("/api/settings/telegram", json={"bot_token": TOKEN})
    assert response.status_code == 400 and "거부" in response.json()["detail"] and TOKEN not in response.text
    assert store.load_secret("telegram") is None
    assert client.post("/api/settings/telegram/detect").status_code == 409
    assert client.post("/api/settings/telegram/test").status_code == 409


def test_webhook_conflict_is_explained(tmp_path, monkeypatch):
    client, _, _, fake, _ = make_app(tmp_path, monkeypatch)
    client.put("/api/settings/telegram", json={"bot_token": TOKEN})
    fake.fail = 409
    response = client.post("/api/settings/telegram/detect")
    assert response.status_code == 409 and "웹훅" in response.json()["detail"]


def test_environment_fallback_without_storage_key(tmp_path, monkeypatch):
    client, _, monitor, _, _ = make_app(tmp_path, monkeypatch, key="")
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", TOKEN)
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "42")
    monitor.configure(None)
    status = client.get("/api/settings/telegram").json()
    assert status["source"] == "environment" and status["enabled"] and not status["storage_ready"]
    response = client.put("/api/settings/telegram", json={"bot_token": TOKEN})
    assert response.status_code == 409 and "암호화 키" in response.json()["detail"]
    assert client.post("/api/settings/telegram/test").status_code == 200


def test_only_owner_can_configure(tmp_path, monkeypatch):
    client, *_ = make_app(tmp_path, monkeypatch, user="second-user")
    assert client.get("/api/settings/telegram").status_code == 403
    assert client.put("/api/settings/telegram", json={"bot_token": TOKEN}).status_code == 403


@pytest.mark.parametrize("updates,expected", [
    ([], None),
    ([{"update_id": 1, "message": {"chat": {"id": 9, "type": "private", "username": "kim"}}}], ("9", "@kim")),
    ([{"update_id": 1, "edited_message": {"chat": {"id": 3, "type": "private"}}}], ("3", "개인 채팅")),
])
def test_latest_private_chat(updates, expected):
    assert latest_private_chat(updates) == expected
