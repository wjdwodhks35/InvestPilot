"""Register KRX and KIS keys for flow-based candidates from the settings screen.

Keys are saved encrypted in the settings store (INVESTPILOT_SETTINGS_KEY) and never
returned by the API. KRX_API_KEY / KIS_APP_KEY / KIS_APP_SECRET remain a fallback.
"""
import asyncio
from datetime import datetime, timedelta, timezone

import httpx
from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field, SecretStr

from app.live_watch import KST
from app.market_flow import KEY_NAMES, FlowUnavailable
from app.settings import request_user

SECRET_NAME = "market_data"
FIELDS = {"krx_api_key": "KRX_API_KEY", "kis_app_key": "KIS_APP_KEY", "kis_app_secret": "KIS_APP_SECRET"}


class KeysInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    krx_api_key: SecretStr | None = Field(default=None, max_length=512)
    kis_app_key: SecretStr | None = Field(default=None, max_length=512)
    kis_app_secret: SecretStr | None = Field(default=None, max_length=1024)


async def check_keys(scanner, client, now):
    """Read one recent KRX session and issue a KIS token, reporting each separately."""
    result = {}
    if not scanner.key("KRX_API_KEY"):
        result["krx"] = {"ok": False, "message": "KRX 인증키가 없습니다."}
    else:
        today = now.astimezone(KST).date()
        try:
            for days in range(1, 8):
                day = today - timedelta(days=days)
                if day.weekday() < 5 and await scanner.krx_day(client, day):
                    result["krx"] = {"ok": True, "message": f"KRX 일별매매정보 {day.isoformat()} 조회 성공"}
                    break
            else:
                result["krx"] = {"ok": False, "message": "최근 1주일 KRX 일별매매정보가 비어 있습니다. '주식' 카테고리 이용 승인을 확인하세요."}
        except FlowUnavailable as exc:
            result["krx"] = {"ok": False, "message": str(exc)}
        except (httpx.HTTPError, ValueError):
            result["krx"] = {"ok": False, "message": "KRX Open API에 접속하지 못했습니다."}
    if not (scanner.key("KIS_APP_KEY") and scanner.key("KIS_APP_SECRET")):
        result["kis"] = {"ok": False, "message": "한국투자증권 앱키와 앱시크릿이 모두 필요합니다."}
    else:
        try:
            await scanner.kis_token(client, now)
            result["kis"] = {"ok": True, "message": "한국투자증권 접근 토큰 발급 성공"}
        except FlowUnavailable:
            result["kis"] = {"ok": False, "message": "한국투자증권이 앱키를 거부했습니다. 실전투자 앱키·앱시크릿을 확인하세요."}
        except (httpx.HTTPError, ValueError):
            result["kis"] = {"ok": False, "message": "한국투자증권 Open API에 접속하지 못했습니다. 토큰은 1분에 한 번만 발급되니 잠시 후 다시 시도하세요."}
    return result


def create_market_data_router(store, scanner, client_factory=None):
    router = APIRouter(prefix="/api/settings/market-data", tags=["Settings"])
    lock = asyncio.Lock()
    client_factory = client_factory or (lambda: httpx.AsyncClient(timeout=15, trust_env=False))

    def owner_only(request):
        if request_user(request) != "owner":
            raise HTTPException(403, "수급 데이터 키는 관리자 계정에서만 설정할 수 있습니다.")

    def read_saved():
        try:
            return store.load_secret(SECRET_NAME) or {}
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from None

    def status():
        error, saved = None, {}
        try:
            saved = store.load_secret(SECRET_NAME) or {}
        except ValueError as exc:
            error = str(exc)
        keys = {field: ("settings" if saved.get(name) else "environment" if scanner.env.get(name) else "none")
                for field, name in FIELDS.items()}
        snapshot = scanner.snapshot
        return dict(
            storage_ready=store.cipher is not None and error is None, storage_error=error,
            keys=keys, configured=scanner.configured(), source=scanner.source(),
            scan_at=snapshot["at"].isoformat() if snapshot else None,
            candidates=len(snapshot["candidates"]) if snapshot else None,
            scan_running=bool(scanner.task and not scanner.task.done()), scan_error=scanner.error,
        )

    @router.get("")
    async def get_status(request: Request):
        owner_only(request)
        return await asyncio.to_thread(status)

    @router.put("")
    async def save_keys(request: Request):
        owner_only(request)
        raw = await request.body()
        try:
            if len(raw) > 4096:
                raise ValueError()
            values = KeysInput.model_validate_json(raw)
        except ValueError:
            raise HTTPException(400, "키 형식을 확인하세요.") from None
        changes = {}
        for field, name in FIELDS.items():
            secret = getattr(values, field)
            value = secret.get_secret_value().strip() if secret else ""
            if value:
                if any(c.isspace() for c in value):
                    raise HTTPException(400, "키에 공백이나 줄바꿈이 들어 있습니다. 키만 복사해 붙여넣으세요.")
                changes[name] = value
        if not changes:
            raise HTTPException(400, "저장할 키를 입력하세요. 빈칸은 기존 값을 유지합니다.")
        async with lock:
            saved = {**await asyncio.to_thread(read_saved), **changes}
            try:
                await asyncio.to_thread(store.save_secret, SECRET_NAME, saved)
            except ValueError as exc:
                raise HTTPException(409, str(exc)) from None
            scanner.configure(saved)
            return await asyncio.to_thread(status)

    @router.post("/test")
    async def test_keys(request: Request):
        owner_only(request)
        if not any(scanner.key(name) for name in KEY_NAMES):
            raise HTTPException(409, "저장된 키가 없습니다.")
        async with lock:
            async with client_factory() as client:
                result = await check_keys(scanner, client, datetime.now(timezone.utc))
        return {"results": result, **await asyncio.to_thread(status)}

    @router.delete("")
    async def disconnect(request: Request):
        owner_only(request)
        async with lock:
            try:
                await asyncio.to_thread(store.delete_secret, SECRET_NAME)
            except ValueError as exc:
                raise HTTPException(409, str(exc)) from None
            scanner.configure(None)
            return await asyncio.to_thread(status)

    return router
