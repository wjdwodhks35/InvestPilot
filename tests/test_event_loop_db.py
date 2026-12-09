"""Polled routes must not run synchronous database work on the event loop.

With a remote PostgreSQL each storage call is a network round trip (connect, TLS,
advisory lock). Running it inside an ``async def`` handler stalls every request,
including ``/health``, which makes the hosting health check restart the service.
"""
import asyncio
from contextlib import contextmanager

import pytest
from cryptography.fernet import Fernet
from fastapi import FastAPI
from fastapi.testclient import TestClient

import app.storage as storage
from app.broker import TossBroker
from app.engine import Engine
from app.settings import SettingsStore, apply_config, create_settings_router

SYMBOL = "103590"
ROW = {"symbol": SYMBOL, "name": "일진전기", "group": "candidate", "currency": "KRW",
       "price": None, "quote_at": None, "average": None, "level": None}


@pytest.fixture
def forbid_db_on_event_loop(monkeypatch):
    original = storage.Database.db
    calls = []

    @contextmanager
    def guarded(self):
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            pass
        else:
            calls.append(self.namespace)
        with original(self) as connection:
            yield connection

    monkeypatch.setattr(storage.Database, "db", guarded)
    return calls


def test_live_watch_routes_keep_database_off_event_loop(tmp_path, monkeypatch, forbid_db_on_event_loop):
    from app import main

    engine = Engine(tmp_path / "watch.db")
    broker = TossBroker(engine)
    broker.watch_data["items"] = [ROW]
    broker.set_watch_symbols({SYMBOL})
    monkeypatch.setattr(main, "engine", engine)
    monkeypatch.setattr(main.broker_accounts, "get", lambda account: {"broker": broker})
    with TestClient(main.app) as client:
        forbid_db_on_event_loop.clear()  # lifespan start-up is not a request path
        assert client.get("/health").json() == {"status": "ok"}
        assert client.put(f"/api/live-watch/{SYMBOL}", json={"entry": 63800}).status_code == 200
        assert client.get("/api/live-watch").json()["items"][0]["rule"]["entry"] == 63800
        assert forbid_db_on_event_loop == []


def test_settings_routes_keep_database_off_event_loop(tmp_path, forbid_db_on_event_loop):
    app = FastAPI()
    store = SettingsStore(tmp_path / "settings.db", Fernet.generate_key(), database_url="")
    broker = TossBroker(None)
    apply_config(broker, {})

    async def restart(config):
        apply_config(broker, config)

    app.include_router(create_settings_router(store, broker, asyncio.Lock(), restart))
    with TestClient(app) as client:
        assert client.get("/api/settings/toss").status_code == 200
        data = dict(client_id="test-client", client_secret="test-secret-value", account_seq="", stream_enabled=False)
        headers = {"Origin": "http://testserver"}
        assert client.put("/api/settings/toss", headers=headers, json=data).status_code == 200
        assert client.delete("/api/settings/toss", headers=headers).status_code == 200
    assert forbid_db_on_event_loop == []
