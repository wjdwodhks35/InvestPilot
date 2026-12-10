"""Connect Telegram price alerts from the settings screen.

The owner pastes a bot token, sends the bot one message, and the server finds the
chat id with getUpdates. Both values are saved encrypted in the settings store and
never returned by the API. TELEGRAM_BOT_TOKEN/TELEGRAM_CHAT_ID remain a fallback.
"""
import asyncio
import re

import httpx
from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict, SecretStr, ValidationError

from app.alerts import send_message
from app.settings import request_user

SECRET_NAME = "telegram"
TOKEN_PATTERN = re.compile(r"^\d{5,15}:[A-Za-z0-9_-]{30,64}$")
API = "https://api.telegram.org/bot{token}/{method}"


class TokenInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    bot_token: SecretStr


def telegram_error(exc):
    # Never echo the exception: its request URL contains the bot token.
    if isinstance(exc, httpx.HTTPStatusError):
        status = exc.response.status_code
        if status in (401, 404):
            return 400, "텔레그램이 토큰을 거부했습니다. BotFather에서 받은 토큰 전체를 다시 복사해 붙여넣으세요."
        if status == 409:
            return 409, "이 봇에 웹훅이 설정돼 있어 메시지를 읽을 수 없습니다. BotFather 또는 deleteWebhook으로 웹훅을 해제하세요."
        if status == 403:
            return 409, "봇이 이 채팅에 메시지를 보낼 수 없습니다. 텔레그램에서 봇을 차단 해제하고 /start를 다시 보내세요."
        if status == 429:
            return 429, "텔레그램 호출 한도를 넘었습니다. 잠시 후 다시 시도하세요."
        return 502, f"텔레그램 서버 응답 오류({status}). 잠시 후 다시 시도하세요."
    if isinstance(exc, httpx.TimeoutException):
        return 504, "텔레그램 서버 응답 시간이 초과됐습니다. 잠시 후 다시 시도하세요."
    return 502, "서버에서 텔레그램에 접속하지 못했습니다. 잠시 후 다시 시도하세요."


async def call(client, token, method, **params):
    response = await client.post(API.format(token=token, method=method), json=params)
    response.raise_for_status()
    body = response.json()
    if not body.get("ok"):
        raise httpx.HTTPStatusError("telegram error", request=response.request, response=response)
    return body["result"]


def latest_private_chat(updates):
    """The newest private chat that wrote to the bot, as (chat_id, label). Kept for reference;
    chat detection now reads what the command bot's single receiver has seen."""
    for update in reversed(updates):
        message = update.get("message") or update.get("edited_message") or {}
        chat = message.get("chat") or {}
        if chat.get("type") == "private" and chat.get("id"):
            name = " ".join(filter(None, (chat.get("first_name"), chat.get("last_name"))))
            label = name or (f"@{chat['username']}" if chat.get("username") else "개인 채팅")
            return str(chat["id"]), label
    return None


def create_telegram_router(store, monitor, bot, client_factory=None):
    router = APIRouter(prefix="/api/settings/telegram", tags=["Settings"])
    lock = asyncio.Lock()
    client_factory = client_factory or (lambda: httpx.AsyncClient(timeout=10, trust_env=False))

    def owner_only(request):
        if request_user(request) != "owner":
            raise HTTPException(403, "텔레그램 알림은 관리자 계정에서만 설정할 수 있습니다.")

    def read_saved():
        try:
            return store.load_secret(SECRET_NAME)
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from None

    def save(value):
        try:
            store.save_secret(SECRET_NAME, value)
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from None

    def status():
        error, saved = None, None
        try:
            saved = store.load_secret(SECRET_NAME)
        except ValueError as exc:
            error = str(exc)
        saved = saved or {}
        username = saved.get("bot_username") or ""
        return dict(
            source=monitor.source, enabled=monitor.alerts_enabled,
            storage_ready=store.cipher is not None and error is None, storage_error=error,
            token_saved=bool(saved.get("bot_token")), chat_saved=bool(saved.get("chat_id")),
            waiting_for_message=bool(saved.get("bot_token")) and not saved.get("chat_id"),
            bot_username=username, bot_link=f"https://t.me/{username}" if username else "",
            chat_label=saved.get("chat_label") or "",
        )

    @router.get("")
    async def get_status(request: Request):
        owner_only(request)
        return await asyncio.to_thread(status)

    @router.put("")
    async def save_token(request: Request):
        owner_only(request)
        try:
            raw = await request.body()
            if len(raw) > 2048:
                raise ValueError()
            token = TokenInput.model_validate_json(raw).bot_token.get_secret_value().strip()
            if not TOKEN_PATTERN.match(token):
                raise ValueError()
        except (ValidationError, ValueError):
            raise HTTPException(400, "봇 토큰 형식이 아닙니다. 123456789:ABC… 형태의 토큰 전체를 붙여넣으세요.") from None
        async with lock:
            await asyncio.to_thread(read_saved)
            try:
                async with client_factory() as client:
                    bot = await call(client, token, "getMe")
            except (httpx.HTTPError, ValueError, KeyError) as exc:
                code, message = telegram_error(exc)
                raise HTTPException(code, message) from None
            await asyncio.to_thread(save, {"bot_token": token, "bot_username": bot.get("username") or "", "chat_id": ""})
            # Until the new bot's chat is found, alerts keep using the environment fallback (if any),
            # while the command bot already listens on the new bot to find the chat.
            monitor.configure({"bot_token": token, "chat_id": ""})
            return await asyncio.to_thread(status)

    @router.post("/detect")
    async def detect_chat(request: Request):
        owner_only(request)
        async with lock:
            saved = await asyncio.to_thread(read_saved)
            if not saved or not saved.get("bot_token"):
                raise HTTPException(409, "봇 토큰을 먼저 저장하세요.")
            try:
                # The command bot is the only getUpdates reader, so detection and commands
                # never consume the same message.
                found = await bot.detect(saved["bot_token"])
                async with client_factory() as client:
                    if found:
                        await send_message(client, saved["bot_token"], found[0],
                                           "[InvestPilot] 텔레그램 알림이 연결됐습니다. 보유종목 가격 알림을 이 채팅으로 보냅니다.")
            except (httpx.HTTPError, ValueError, KeyError) as exc:
                code, message = telegram_error(exc)
                raise HTTPException(code, message) from None
            if found:
                saved = {**saved, "chat_id": found[0], "chat_label": found[1]}
                await asyncio.to_thread(save, saved)
                monitor.configure(saved)
            return {"found": bool(found), **await asyncio.to_thread(status)}

    @router.post("/test")
    async def test_message(request: Request):
        owner_only(request)
        if not monitor.alerts_enabled:
            raise HTTPException(409, "연결된 텔레그램 채팅이 없습니다.")
        try:
            async with client_factory() as client:
                await send_message(client, monitor.token, monitor.chat_id, "[InvestPilot] 테스트 메시지입니다. 알림이 정상적으로 연결돼 있습니다.")
        except httpx.HTTPError as exc:
            code, message = telegram_error(exc)
            raise HTTPException(code, message) from None
        return {"ok": True, "message": "테스트 메시지를 보냈습니다. 텔레그램을 확인하세요."}

    @router.delete("")
    async def disconnect(request: Request):
        owner_only(request)
        async with lock:
            try:
                await asyncio.to_thread(store.delete_secret, SECRET_NAME)
            except ValueError as exc:
                raise HTTPException(409, str(exc)) from None
            monitor.configure(None)
            return await asyncio.to_thread(status)

    return router
