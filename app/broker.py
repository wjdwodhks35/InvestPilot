"""Toss adapter, based on official OpenAPI/AsyncAPI specs.
Reads are allowlisted (GET only). Real orders go only through `trade`, used by app.real_orders
(and app.rebalance through it) for orders a person approved. Real holdings and market ticks never alter
paper cash or trigger paper orders.
"""
import asyncio
import json
import os
import re
import threading
import time
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation

import httpx
from websockets.asyncio.client import connect
from app import real_orders
from app.engine import WATCHLIST
from app.live_watch import LiveWatch
TICK_FLUSH_SECONDS=2

MAX_STREAM_TOPICS = 100
PAPER_SYMBOLS = {symbol for symbol, _, _ in WATCHLIST}
READ_PATHS = {"/api/v1/accounts", "/api/v1/holdings", "/api/v1/prices",
              "/api/v1/exchange-rate", "/api/v1/rankings", "/api/v1/stocks", "/api/v1/candles",
              "/api/v1/sellable-quantity", "/api/v1/buying-power",
              # Read-only: open-order list, commission rates, US session hours (rebalancing).
              "/api/v1/orders", "/api/v1/commissions", "/api/v1/market-calendar/US",
              "/api/v1/market-calendar/KR"}
ORDER_PATH = re.compile(r"/api/v1/orders(/[A-Za-z0-9_-]{1,200}(/cancel)?)?")


class TossBroker:
    def __init__(self, engine):
        self.engine=engine
        self.client_id=os.getenv('TOSS_CLIENT_ID','')
        self.client_secret=os.getenv('TOSS_CLIENT_SECRET','')
        self.account=os.getenv('TOSS_ACCOUNT_SEQ','')
        self.enabled=os.getenv('TOSS_STREAM_ENABLED','false').lower()=='true'
        self.token=None;self.expires=0
        self.token_lock=asyncio.Lock()
        self.connected=False;self.last_tick=None;self.error=None
        self.holdings=None
        # While streaming, ticks are coalesced to the latest price per symbol and
        # written in a worker thread every TICK_FLUSH_SECONDS (see loop/flush_ticks).
        self.pending_ticks=None
        self.tick_lock=threading.Lock()
        self.live_watch = LiveWatch()
        self.watch_changed = asyncio.Event()
        self.reset_watch()

    def reset_watch(self):
        self.watch_data = {"items": [], "errors": {}, "holdings_at": None, "at": None}
        self.watch_holdings_at = None
        self.watch_candles = {}
        self.set_watch_symbols(set())

    def set_watch_symbols(self, symbols):
        selected = set()
        for code in symbols:
            if code in PAPER_SYMBOLS or len(PAPER_SYMBOLS | selected) < MAX_STREAM_TOPICS:
                selected.add(code)
        if getattr(self, "watch_symbols", None) == selected:
            return
        self.watch_symbols = selected
        self.live_watch.instruments = {
            code: item for code, item in self.live_watch.instruments.items() if code in selected
        }
        self.watch_changed.set()

    async def send_subscriptions(self, ws):
        while True:
            self.watch_changed.clear()
            codes = sorted(PAPER_SYMBOLS | self.watch_symbols)
            await ws.send(json.dumps([{"type": "trade:kr", "codes": codes}]))
            await self.watch_changed.wait()

    def status(self):
        return dict(configured=bool(self.client_id and self.client_secret),
            stream_enabled=self.enabled,connected=self.connected,last_tick=self.last_tick,
            error=self.error,holdings_loaded=self.holdings is not None,real_orders_enabled=real_orders.server_enabled())

    async def access_token(self, client):
        async with self.token_lock:
            if self.token and time.monotonic()<self.expires: return self.token
            if not self.client_id or not self.client_secret: raise ValueError('토스 인증정보가 미설정입니다')
            r=await client.post('https://openapi.tossinvest.com/oauth2/token',data={
                'grant_type':'client_credentials','client_id':self.client_id,'client_secret':self.client_secret})
            r.raise_for_status();d=r.json()
            self.token=d['access_token'];self.expires=time.monotonic()+max(0,int(d['expires_in'])-60)
            return self.token

    async def read(self,path,account=False,client=None,params=None):
        if path not in READ_PATHS:raise ValueError('읽기 허용 경로가 아닙니다')
        async def call(c):
            headers={'Authorization':'Bearer '+await self.access_token(c)}
            if account:
                if not self.account: raise ValueError('TOSS_ACCOUNT_SEQ가 미설정입니다')
                headers['X-Tossinvest-Account']=self.account
            r=await c.get('https://openapi.tossinvest.com'+path,headers=headers,params=params)
            if r.status_code==401:self.token=None;self.expires=0
            r.raise_for_status();return r.json()['result']
        if client:return await call(client)
        async with httpx.AsyncClient(timeout=15,trust_env=False) as c:return await call(c)

    async def trade(self, method, path, body=None):
        """Order calls for app.real_orders only; every call needs the server switch on."""
        if not real_orders.server_enabled():
            raise real_orders.OrderRefused('서버에서 실주문이 꺼져 있습니다.')
        allowed = (method == 'POST' and (path == '/api/v1/orders' or path.endswith('/cancel'))) or (
            method == 'GET' and path != '/api/v1/orders')
        if not ORDER_PATH.fullmatch(path) or not allowed:
            raise ValueError('주문 허용 경로가 아닙니다')
        if not self.account:
            raise ValueError('TOSS_ACCOUNT_SEQ가 미설정입니다')
        async with httpx.AsyncClient(timeout=15, trust_env=False) as c:
            headers = {'Authorization': 'Bearer ' + await self.access_token(c),
                       'X-Tossinvest-Account': self.account}
            r = await c.request(method, 'https://openapi.tossinvest.com' + path, headers=headers,
                                json=body if method == 'POST' else None)
            if r.status_code == 401:
                self.token = None; self.expires = 0
            if 400 <= r.status_code < 500:
                try:
                    message = r.json()['error']['message']
                except (ValueError, KeyError, TypeError):
                    message = f'토스가 주문을 거절했습니다 ({r.status_code}).'
                raise real_orders.OrderRefused(str(message)[:200])
            r.raise_for_status()
            return r.json()['result']

    def consume(self,frame):
        if frame.get('type')=='subscriptions':
            if frame.get('rejected'): self.error='일부 시세 구독이 거부되었습니다'
            return
        if frame.get('type')=='error': raise ValueError('웹소켓 서버 오류')
        if frame.get('type')!='message': return
        parts=frame.get('topic','').split(':')
        if len(parts)!=3 or parts[:2]!=['trade','kr']:return
        symbol = parts[2]
        if symbol not in PAPER_SYMBOLS and symbol not in self.watch_symbols:
            return
        try:
            data = frame["data"]
            if data["currency"] != "KRW":
                return
            price = Decimal(data["price"])
            stamp = datetime.fromisoformat(data["timestamp"].replace("Z", "+00:00"))
            if not price.is_finite() or not 0 < price <= 100_000_000 or price % 1 or not stamp.tzinfo:
                return
        except (KeyError, TypeError, AttributeError, ValueError, InvalidOperation):
            return
        age = (datetime.now(timezone.utc) - stamp).total_seconds()
        if not -5 <= age <= 60:
            return
        stamp = stamp.astimezone(timezone.utc)
        if symbol in PAPER_SYMBOLS:
            if self.pending_ticks is None:
                self.engine.market_tick(symbol, int(price), stamp.isoformat())
            else:
                with self.tick_lock:
                    previous = self.pending_ticks.get(symbol)
                    if previous is None or previous[1] <= stamp.isoformat():
                        self.pending_ticks[symbol] = (int(price), stamp.isoformat())
        if symbol in self.watch_symbols:
            held = any(row["symbol"] == symbol and row["group"] == "holding"
                       for row in self.watch_data["items"])
            if not held or "holdings" not in self.watch_data["errors"]:
                self.live_watch.trade(self.engine, symbol, int(price), stamp, held=held)
        self.last_tick=stamp.isoformat()

    def flush_ticks(self):
        with self.tick_lock:
            pending=self.pending_ticks or {}
            if self.pending_ticks is not None: self.pending_ticks={}
        for symbol,(price,at) in pending.items():
            self.engine.market_tick(symbol,price,at)

    async def tick_writer(self):
        # A remote DB round trip per trade would block the event loop (and /health).
        while True:
            await asyncio.sleep(TICK_FLUSH_SECONDS)
            await asyncio.to_thread(self.flush_ticks)

    async def keepalive(self,ws):
        while True:
            await asyncio.sleep(60);await ws.send('PING')

    async def loop(self):
        delay=1
        while True:
            try:
                async with httpx.AsyncClient(timeout=15,trust_env=False) as c:token=await self.access_token(c)
                async with connect('wss://openapi-ws.tossinvest.com/ws/v1',
                    additional_headers={'Authorization':'Bearer '+token},open_timeout=15,
                    ping_interval=20,max_size=1_000_000,proxy=None) as ws:
                    self.live_watch.reset()
                    self.connected=True;self.error=None
                    subscriptions = asyncio.create_task(self.send_subscriptions(ws))
                    heartbeat=asyncio.create_task(self.keepalive(ws))
                    self.pending_ticks={}
                    writer=asyncio.create_task(self.tick_writer())
                    try:
                        async for raw in ws:
                            # Bar completion reads/writes the DB: keep it off the event loop.
                            await asyncio.to_thread(self.consume,json.loads(raw));delay=1
                    finally:
                        for task in (subscriptions, heartbeat, writer):
                            task.cancel()
                        await asyncio.gather(subscriptions, heartbeat, writer, return_exceptions=True)
                        try: await asyncio.to_thread(self.flush_ticks)
                        except Exception: pass
                        self.pending_ticks=None
            except asyncio.CancelledError:raise
            except Exception as exc:
                self.error=type(exc).__name__+' — 인증정보·허용 IP·연결 상태를 확인하세요'
                if '401' in str(exc):self.token=None;self.expires=0
            finally:
                self.connected=False
                self.live_watch.reset()
            await asyncio.sleep(delay);delay=min(delay*2,60)
