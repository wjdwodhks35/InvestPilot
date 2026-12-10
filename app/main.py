import os
import asyncio
from contextlib import asynccontextmanager, contextmanager, AsyncExitStack
from datetime import datetime, timezone
from dotenv import load_dotenv
load_dotenv()
from pathlib import Path
from typing import Literal
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from app.engine import Engine
from app.experiments.api import router as experiments_router
from app.experiments.ai_api import create_ai_router
from app.experiments.ai_paper import Wallet, OllamaExperiment, Snapshot

from app.settings import SettingsStore, apply_config, create_settings_router, BrokerAccounts, request_user, connection_error
from app.broker import TossBroker
from app.holding_context import HoldingContext
from app.integrations import NewsService, analyze, news_id
from app.collection import Collector
from app.market_calendar import market_events
from app.live_watch import WatchRule, save_rule
from app.alerts import AlertMonitor
from app.telegram_settings import SECRET_NAME as TELEGRAM_SECRET, create_telegram_router
from app.telegram_bot import TelegramBot
from app.market_data_settings import SECRET_NAME as MARKET_DATA_SECRET, create_market_data_router
from app.market_flow import scanner as flow_scanner
from app.dashboard_signals import MOVE_PERCENT, dashboard_signals
from app.watch_market import (WATCH_REFRESH_SECONDS, holding_assessment, refresh_watch, refresh_watch_if_due, timestamp,
                               watch_holdings_current)
from app import real_orders, rebalance, rebalance_auto, allocation, paper_rebalance, strategy_paper, strategy_link
import httpx

@asynccontextmanager
async def lifespan(app):
    async with AsyncExitStack() as stack:
        if mcp_component is not None:
            await stack.enter_async_context(mcp_component.app.router.lifespan_context(mcp_component.app))
        await stack.enter_async_context(web_lifespan(app))
        yield


@asynccontextmanager
async def web_lifespan(app):
    tasks=[asyncio.create_task(ai_experiment.loop(ai_snapshot)),asyncio.create_task(alert_monitor.loop()),
           asyncio.create_task(telegram_bot.loop())]
    if rebalance_auto.server_enabled(): tasks.append(asyncio.create_task(auto_rebalancer.loop()))
    if paper_rebalance.server_enabled():
        tasks.append(asyncio.create_task(paper_rebalancer.loop()))
        tasks.append(asyncio.create_task(strategy_paper_loop.loop()))
    tasks.append(asyncio.create_task(strategy_link_loop.loop()))
    if collector.enabled: tasks.append(asyncio.create_task(collector.loop()))
    elif news_service.feeds: tasks.append(asyncio.create_task(news_service.loop()))
    try:
        await broker_accounts.start()
        yield
    finally:
        await broker_accounts.stop()
        for task in account_runtime.tasks.values(): task.cancel()
        for task in account_runtime.tasks.values():
            try: await task
            except asyncio.CancelledError: pass
        account_runtime.tasks.clear()
        for task in tasks: task.cancel()
        for task in tasks:
            try: await task
            except asyncio.CancelledError: pass

app = FastAPI(title='InvestPilot', version='0.2.0', lifespan=lifespan)
app.include_router(experiments_router)
engine = Engine(os.environ.get('INVESTPILOT_DB','data/investpilot.db'))
news_service = NewsService(engine)
holding_context = HoldingContext()
collector = Collector(news_service=news_service)
broker = TossBroker(engine)
settings_store=SettingsStore()
broker_settings_lock=asyncio.Lock()
try:
    saved_settings=settings_store.load()
    if saved_settings is not None: apply_config(broker,saved_settings)
except ValueError:
    apply_config(broker,{})

broker_accounts=BrokerAccounts(settings_store,broker)
try:
    saved_telegram=settings_store.load_secret(TELEGRAM_SECRET)
except ValueError:
    saved_telegram=None
alert_monitor=AlertMonitor(broker_accounts,saved_telegram)
try:
    flow_scanner.configure(settings_store.load_secret(MARKET_DATA_SECRET))
except ValueError:
    pass
async def restart_broker(config):
    await broker_accounts.restart('owner',config)

app.include_router(create_settings_router(settings_store,broker,broker_settings_lock,restart_broker,broker_accounts))
# Read-only commands on the alert bot; its engine is the owner's (update claims live there).
telegram_bot=TelegramBot(alert_monitor,broker_accounts,lambda: broker_accounts.get('owner')['broker'].engine)
app.include_router(create_telegram_router(settings_store,alert_monitor,telegram_bot))
app.include_router(create_market_data_router(settings_store,flow_scanner))
ai_wallet=Wallet(os.environ.get('INVESTPILOT_AI_DB','data/ai-paper.db'))
ai_experiment=OllamaExperiment(ai_wallet)
from app.account_runtime import AccountRuntime, Scoped, current_user
account_runtime=AccountRuntime(engine,ai_wallet,ai_experiment)
engine=Scoped(account_runtime,'engine')
ai_wallet=Scoped(account_runtime,'wallet')
ai_experiment=Scoped(account_runtime,'experiment')
broker_accounts.engine_for=lambda user_id: account_runtime.get(user_id)['engine']


@contextmanager
def as_user(user_id):
    token=current_user.set(user_id)
    try: yield
    finally: current_user.reset(token)


auto_rebalancer=rebalance_auto.AutoRebalancer(broker_accounts,lambda user_id: account_runtime.get(user_id)['engine'],as_user)
paper_rebalancer=paper_rebalance.PaperRebalancer(broker_accounts,lambda user_id: account_runtime.get(user_id)['engine'],as_user)
strategy_paper_loop=strategy_paper.StrategyPaperLoop(broker_accounts,lambda user_id: account_runtime.get(user_id)['engine'],as_user)



async def notify_strategy_link(text):
    """Telegram message for a strategy target change (owner's bot). Silently skipped when not set up."""
    from app.alerts import send_message
    if not alert_monitor.alerts_enabled:
        return
    async with httpx.AsyncClient(timeout=15) as client:
        await send_message(client, alert_monitor.token, alert_monitor.chat_id, text)


notify_strategy_link.base_url = alert_monitor.base_url
strategy_link_loop=strategy_link.StrategyLinkLoop(lambda user_id: account_runtime.get(user_id)['engine'],as_user,notify_strategy_link)

@app.middleware('http')
async def account_scope(request:Request,call_next):
    user_id=request_user(request)
    token=current_user.set(user_id)
    try:
        if user_id!='owner' and user_id not in account_runtime.tasks:
            # Creating account storage connects to the database: keep it off the event loop.
            instance=(await asyncio.to_thread(account_runtime.get,user_id))['experiment']
            account_runtime.tasks[user_id]=asyncio.create_task(instance.loop(ai_snapshot))
        return await call_next(request)
    finally: current_user.reset(token)

def ai_snapshot():
    quotes=[q for q in engine.market_state() if q['symbol']=='005930']
    if not quotes:return None
    q=quotes[0]
    try:
        snapshot=Snapshot(price=q['price'],at=q['at'],source='toss_live',news=engine.snapshot()['news'][:20])
    except ValueError:return None
    from app.experiments.ai_api import market_context
    snapshot.indicators=market_context(snapshot.at)
    return snapshot

app.include_router(create_ai_router(ai_experiment,ai_snapshot,lambda:engine.snapshot()['news'],lambda:engine.market_history('005930')))

# Separate account-scoped US wallet; KRW accounting includes reference FX changes.
us_wallets={}
def us_wallet_for():
    user=current_user.get()
    with account_runtime.lock:
        if user not in us_wallets:
            us_wallets[user]=Wallet(Path(os.getenv('INVESTPILOT_DATA_DIR','data'))/'accounts'/user/'us-ai.db',tenant=None if user=='owner' else user,namespace='ai_us',initially_paused=True)
        return us_wallets[user]
async def us_market_for():
    item=broker_accounts.get(current_user.get())
    try:
        async with item['lock']:
            prices=await item['broker'].read('/api/v1/prices',params={'symbols':'NVDA,AMD,AVGO,MSFT'})
            fx=await item['broker'].read('/api/v1/exchange-rate',params={'baseCurrency':'USD','quoteCurrency':'KRW'})
        return prices,fx
    except Exception as exc:raise HTTPException(502,connection_error(exc)) from None
from app.experiments.us_paper import create_us_router
app.include_router(create_us_router(us_wallet_for,us_market_for))

static = Path(__file__).parent/'static'
app.mount('/static', StaticFiles(directory=static), name='static')

class Quote(BaseModel):
    symbol: str = Field(pattern=r'^\d{6}$')
    price: int = Field(gt=0, le=100000000)
    change: float = Field(ge=-100, le=1000)
class Order(BaseModel):
    symbol: str = Field(pattern=r'^\d{6}$')
    side: Literal['buy','sell']
    qty: int = Field(gt=0,le=1000000)
    request_id: str = Field(min_length=8,max_length=100)
class Rules(BaseModel):
    take_profit: float = Field(default=15,gt=0,le=1000)
    stop_loss: float = Field(default=7,gt=0,le=100)
    trailing_stop: float = Field(default=5,gt=0,le=100)
    trailing_activation: float = Field(default=10,gt=0,le=1000)
    max_order: int = Field(default=100000,gt=0,le=10000000)
    daily_buy_limit: int = Field(default=200000,gt=0,le=10000000)
    surge_limit: float = Field(default=15,gt=0,le=100)
    paused: bool = False
class News(BaseModel):
    news_id: str = Field(min_length=8,max_length=200)
    title: str = Field(min_length=1,max_length=500)
    url: str = Field(default='',max_length=2000)
    symbol: str = Field(default='',pattern=r'^(\d{6})?$')

def run(fn,*args):
    try: return fn(*args)
    except ValueError as e: raise HTTPException(409,str(e)) from e
@app.get('/settings')
def settings_page(): return FileResponse(static/'settings.html')

@app.get('/')
def home(): return FileResponse(static/'index.html')
@app.get('/api/state')
def state(): return engine.snapshot()
@app.post('/api/quotes')
def quote(q:Quote): return run(engine.quote,q.symbol,q.price,q.change)
@app.post('/api/orders')
def order(o:Order): return run(engine.order,o.symbol,o.side,o.qty,o.request_id)
@app.put('/api/rules')
def rules(r:Rules):
    engine.rules(r.model_dump())
    return r
@app.post('/api/news')
def news(n:News): return engine.news(news_id(n.title,n.url),n.title,n.url,n.symbol)

@app.get('/api/market-events')
def upcoming_market_events():
    return market_events(datetime.now(timezone.utc))


@app.get('/api/integrations')
def integrations(request:Request): return {**news_service.status(),'broker':broker_accounts.get(request_user(request))['broker'].status()}
@app.post('/api/news/collect')
async def collect(): return await news_service.collect()
@app.post('/api/news/{item_id}/analyze')
async def analyze_news(item_id:str):
    item=engine.get_news(item_id)
    if not item: raise HTTPException(404,'뉴스를 찾을 수 없습니다')
    try:
        result=await analyze(item['title'],item['url'])
    except ValueError as exc:
        raise HTTPException(409,str(exc)) from exc
    except Exception as exc:
        raise HTTPException(502,'AI 연결에 실패했습니다. API 설정과 연결 상태를 확인하세요') from exc
    engine.save_analysis(item_id,result)
    return result
@app.get('/api/history/{symbol}')
def history(symbol:str): return engine.history(symbol)

@app.get('/api/broker/accounts')
async def accounts(request:Request):
    try:
        item=broker_accounts.get(request_user(request))
        async with item['lock']:
            data=await item['broker'].read('/api/v1/accounts')
        return [{'account_seq':x['accountSeq'],'account_type':x['accountType']} for x in data]
    except ValueError as exc: raise HTTPException(409,str(exc)) from exc
    except Exception as exc: raise HTTPException(502,connection_error(exc)) from None
@app.post('/api/broker/holdings/refresh')
async def refresh_holdings(request:Request):
    try:
        item=broker_accounts.get(request_user(request))
        async with item['lock']:
            item['broker'].holdings=await item['broker'].read('/api/v1/holdings',account=True)
            from datetime import datetime, timezone
            item['holdings_retrieved_at'] = datetime.now(timezone.utc).isoformat()
        return item['broker'].holdings
    except ValueError as exc: raise HTTPException(409,str(exc)) from exc
    except Exception as exc: raise HTTPException(502,connection_error(exc)) from None
@app.get('/api/broker/holdings')
def holdings(request:Request): return broker_accounts.get(request_user(request))['broker'].holdings
@app.get("/live-watch")
def live_watch_page():
    return FileResponse(static / "live-watch.html")


@app.get("/api/live-watch")
async def live_watch_status(request: Request):
    live_broker = broker_accounts.get(request_user(request))["broker"]
    data = live_broker.watch_data
    universe = data["items"]
    now = datetime.now(timezone.utc)
    # Polled every few seconds: a remote DB round trip must not block the event loop (and /health).
    items = await asyncio.to_thread(live_broker.live_watch.snapshot, engine, live_broker.connected, now, universe)
    holdings_current = watch_holdings_current(data, now)
    for row in items:
        if row["group"] != "holding":
            continue
        if not holdings_current:
            row["signal"] = {"action": "unavailable", "reason": "보유내역을 다시 조회하세요."}
        row["holding_assessment"] = holding_assessment(row, now, holdings_current=holdings_current)
    records = await asyncio.to_thread(real_orders.propose, engine, items, now)
    settings, _ = await asyncio.to_thread(real_orders.load, engine)
    orders = {"server_enabled": real_orders.server_enabled(), "settings": settings, "items": records[:30]}
    return {**data, "connection": live_broker.status(), "items": items, "alerts": alert_monitor.status(),
            "real_orders": orders}


@app.get("/api/live-watch/holdings/{symbol}/context")
async def live_watch_holding_context(symbol: str, request: Request):
    broker = broker_accounts.get(request_user(request))["broker"]
    now = datetime.now(timezone.utc)
    data = broker.watch_data
    if not watch_holdings_current(data, now):
        raise HTTPException(409, "보유내역을 다시 조회하세요.")
    holding = next((row for row in data["items"] if row["group"] == "holding" and row["symbol"] == symbol), None)
    if holding is None:
        raise HTTPException(404, "현재 보유 종목을 선택하세요.")
    return await holding_context.describe(broker, holding, now)


@app.api_route("/api/dashboard/holding-signals", methods=["GET", "POST"])
async def dashboard_holding_signals(request: Request):
    account = broker_accounts.get(request_user(request))
    broker = account["broker"]
    configured = broker.status()["configured"]
    if configured and request.method == "POST":
        await refresh_watch_if_due(account)
    now = datetime.now(timezone.utc)
    data = broker.watch_data
    current = configured and watch_holdings_current(data, now)
    holdings = [row for row in data["items"] if row["group"] == "holding"] if current else []
    rows = await asyncio.to_thread(broker.live_watch.snapshot, broker.engine, broker.connected, now, holdings) if holdings else []
    at = timestamp(data["at"])
    return {
        **dashboard_signals(rows, broker.watch_candles, now, alert_monitor.near_percent),
        "configured": configured, "holdings_current": current, "holdings_count": len(holdings),
        "refresh_due": configured and (not at or (now - at).total_seconds() >= WATCH_REFRESH_SECONDS),
        "at": data["at"], "move_percent": MOVE_PERCENT, "near_percent": alert_monitor.near_percent,
    }


@app.post("/api/live-watch/refresh")
async def refresh_live_watch(request: Request):
    account = broker_accounts.get(request_user(request))
    if not account["broker"].status()["configured"]:
        raise HTTPException(409, "설정에서 토스 API 연결을 먼저 확인하세요.")
    await refresh_watch_if_due(account)
    return await live_watch_status(request)


@app.put("/api/live-watch/{symbol}")
async def update_live_watch(symbol: str, rule: WatchRule, request: Request):
    live_broker = broker_accounts.get(request_user(request))["broker"]
    if symbol not in live_broker.watch_symbols:
        raise HTTPException(404, "실시간 판단을 지원하는 보유종목 또는 후보를 선택하세요.")
    await asyncio.to_thread(save_rule, engine, symbol, rule, datetime.now(timezone.utc))
    return rule


async def order_call(request, action, *args):
    live_broker = broker_accounts.get(request_user(request))["broker"]
    try:
        return await action(live_broker, engine, *args, asyncio.to_thread)
    except real_orders.OrderRefused as exc:
        raise HTTPException(409, str(exc)) from None
    except (httpx.HTTPError, ValueError, KeyError, TypeError):
        raise HTTPException(502, "토스에서 주문 정보를 확인하지 못했습니다.") from None


@app.put("/api/real-orders/settings")
async def real_order_settings(settings: real_orders.RealOrderSettings):
    return await asyncio.to_thread(real_orders.save_settings, engine, settings)


@app.post("/api/real-orders/{proposal_id}/approve")
async def approve_real_order(proposal_id: str, approval: real_orders.Approval, request: Request):
    now = datetime.now(timezone.utc)
    return await order_call(request, lambda b, e, run: real_orders.approve(b, e, proposal_id, approval, now, run))


@app.post("/api/real-orders/{proposal_id}/refresh")
async def refresh_real_order(proposal_id: str, request: Request):
    return await order_call(request, real_orders.refresh, proposal_id)


@app.post("/api/real-orders/{proposal_id}/cancel")
async def cancel_real_order(proposal_id: str, request: Request):
    return await order_call(request, real_orders.cancel, proposal_id)


@app.post("/api/real-orders/{proposal_id}/dismiss")
async def dismiss_real_order(proposal_id: str):
    try:
        return await asyncio.to_thread(real_orders.dismiss, engine, proposal_id)
    except real_orders.OrderRefused as exc:
        raise HTTPException(409, str(exc)) from None


@app.get("/rebalance")
def rebalance_page():
    return FileResponse(static / "rebalance.html")


@app.get("/api/rebalance")
async def rebalance_state(request: Request):
    settings, plans = await asyncio.to_thread(rebalance.load, engine)
    order_settings, _ = await asyncio.to_thread(real_orders.load, engine)
    mandate, runs = await asyncio.to_thread(rebalance_auto.load, engine)
    broker = broker_accounts.get(request_user(request))["broker"]
    try:
        key = rebalance.account_key(broker)
    except rebalance.PlanError:
        key = None
    now = datetime.now(timezone.utc)
    pending = [dict(plan_id=p["id"], **rebalance.view({**p, "orders": [o]})["orders"][0])
               for p, o in rebalance.unresolved_orders(plans, key)]
    return {"settings": settings.model_dump(), "server_enabled": real_orders.server_enabled(),
            "account_enabled": order_settings["enabled"], "plan": rebalance.view(plans[0] if plans else None),
            "unresolved": pending, "auto": rebalance_auto.status(mandate, runs, settings, key, now)}


@app.put("/api/rebalance/settings")
async def rebalance_settings(settings: rebalance.RebalanceSettings):
    return await asyncio.to_thread(rebalance.save_settings, engine, settings)


async def rebalance_call(request, action, *args):
    account = broker_accounts.get(request_user(request))
    try:
        async with account["lock"]:
            plan = await action(account["broker"], engine, *args, asyncio.to_thread)
        return rebalance.view(plan)
    except (real_orders.OrderRefused, rebalance.PlanError) as exc:
        raise HTTPException(409, str(exc)) from None
    except (httpx.HTTPError, ValueError, KeyError, TypeError):
        raise HTTPException(502, "토스에서 계좌·주문 정보를 확인하지 못했습니다. 연결 설정과 허용 IP를 확인하세요.") from None


@app.post("/api/rebalance/reconcile")
async def reconcile_rebalance(request: Request):
    """Read-only against Toss: match unknown outcomes with order history and holdings."""
    now = datetime.now(timezone.utc)
    account = broker_accounts.get(request_user(request))
    try:
        async with account["lock"]:
            summary = await rebalance.reconcile(account["broker"], engine, now, asyncio.to_thread)
    except (real_orders.OrderRefused, rebalance.PlanError) as exc:
        raise HTTPException(409, str(exc)) from None
    except (httpx.HTTPError, ValueError, KeyError, TypeError):
        raise HTTPException(502, "토스에서 주문 내역을 확인하지 못했습니다.") from None
    return {"summary": summary or ["결과를 모르는 주문이 없습니다."]}


@app.post("/api/rebalance/{plan_id}/orders/{order_id}/resolve")
async def resolve_rebalance_order(plan_id: str, order_id: str, resolution: rebalance.Resolution):
    try:
        plan = await asyncio.to_thread(rebalance.resolve, engine, plan_id, order_id, resolution,
                                       datetime.now(timezone.utc))
    except real_orders.OrderRefused as exc:
        raise HTTPException(409, str(exc)) from None
    return rebalance.view(plan)


@app.post("/api/rebalance/auto/mandate")
async def create_rebalance_mandate(data: rebalance_auto.MandateInput, request: Request):
    broker = broker_accounts.get(request_user(request))["broker"]
    settings, _ = await asyncio.to_thread(rebalance.load, engine)
    try:
        key = rebalance.account_key(broker)
        return await asyncio.to_thread(rebalance_auto.create_mandate, engine, data, settings, key,
                                       datetime.now(timezone.utc))
    except (real_orders.OrderRefused, rebalance.PlanError) as exc:
        raise HTTPException(409, str(exc)) from None


@app.post("/api/rebalance/auto/stop")
async def stop_rebalance_auto():
    return await asyncio.to_thread(rebalance_auto.stop, engine, datetime.now(timezone.utc))


@app.post("/api/rebalance/auto/run")
async def run_rebalance_auto(request: Request):
    """Same path as the scheduled run; refuses unless every switch and the mandate allow it."""
    account = broker_accounts.get(request_user(request))
    async with account["lock"]:
        return await rebalance_auto.run_once(account["broker"], engine, datetime.now(timezone.utc),
                                             asyncio.to_thread, trigger="manual")


@app.post("/api/rebalance/plan")
async def create_rebalance_plan(request: Request):
    """Read-only: builds a preview. Never sends an order."""
    now = datetime.now(timezone.utc)
    return await rebalance_call(request, lambda b, e, run: rebalance.create_plan(b, e, now, run))


@app.post("/api/rebalance/{plan_id}/approve")
async def approve_rebalance(plan_id: str, approval: rebalance.Approval, request: Request):
    now = datetime.now(timezone.utc)
    return await rebalance_call(request, lambda b, e, run: rebalance.approve(b, e, plan_id, approval, now, run))


@app.post("/api/rebalance/{plan_id}/refresh")
async def refresh_rebalance(plan_id: str, request: Request):
    return await rebalance_call(request, rebalance.refresh, plan_id)


@app.post("/api/rebalance/{plan_id}/orders/{order_id}/cancel")
async def cancel_rebalance_order(plan_id: str, order_id: str, request: Request):
    return await rebalance_call(request, rebalance.cancel, plan_id, order_id)


# ---------------------------------------------------------------- target allocation and paper trading

@app.get("/allocation")
def allocation_page():
    return FileResponse(static / "allocation.html")


def last_real_rebalance(plans):
    """When orders of a rebalancing plan last went to Toss (newest plan first)."""
    for plan in plans:
        if any(o.get("submitted_at") for o in plan.get("orders", [])):
            return plan["created_at"]
    return None


@app.get("/api/allocation")
async def allocation_state():
    saved, applied_at = await asyncio.to_thread(allocation.load, engine)
    settings, _ = await asyncio.to_thread(rebalance.load, engine)
    return {"questions": allocation.QUESTIONS, "classes": allocation.CLASSES,
            "profiles": {k: {"name": v["name"], "weights": v["weights"], "summary": v["summary"]}
                         for k, v in allocation.PROFILES.items()},
            "defaults": allocation.DEFAULT_SYMBOLS,
            "allocation": saved.model_dump() if saved else None, "applied_at": applied_at,
            "applied": allocation.applied_matches(saved, settings),
            "targets": allocation.targets(saved) if saved else None}


@app.post("/api/allocation/recommend")
def recommend_allocation(answers: allocation.SurveyAnswers):
    return allocation.recommend(answers)


@app.put("/api/allocation")
async def save_allocation(data: allocation.Allocation):
    saved = await asyncio.to_thread(allocation.save, engine, data)
    return {"allocation": saved.model_dump(), "targets": allocation.targets(saved)}


@app.post("/api/allocation/apply")
async def apply_allocation():
    """Copies the targets into the rebalancing settings. Sends nothing."""
    try:
        settings = await asyncio.to_thread(allocation.apply, engine, datetime.now(timezone.utc))
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from None
    # The allocation now owns the targets: a strategy link would overwrite them, so turn it off.
    link_disabled = await asyncio.to_thread(strategy_link.disable, engine)
    return {"settings": settings.model_dump(), "link_disabled": link_disabled}


@app.post("/api/allocation/check")
async def check_allocation(request: Request):
    """Read-only: class weights of the real account against the saved allocation."""
    saved, _ = await asyncio.to_thread(allocation.load, engine)
    if saved is None:
        raise HTTPException(409, "먼저 목표 자산 배분을 저장하세요.")
    base, plans = await asyncio.to_thread(rebalance.load, engine)
    settings = allocation.rebalance_settings(saved, base)
    broker = broker_accounts.get(request_user(request))["broker"]
    now = datetime.now(timezone.utc)
    try:
        raw = await rebalance.read_account(broker, settings.targets)
        plan = rebalance.analyze(raw, settings, now)
    except rebalance.PlanError as exc:
        raise HTTPException(409, str(exc)) from None
    except (httpx.HTTPError, ValueError, KeyError, TypeError):
        raise HTTPException(502, "토스에서 계좌 정보를 확인하지 못했습니다. 연결 설정과 허용 IP를 확인하세요.") from None
    result = allocation.drift(saved, plan["positions"], plan["cash_pct"], last_real_rebalance(plans), now)
    return {**result, "total_krw": plan["total_krw"]}


async def paper_call(action):
    try:
        return await action()
    except rebalance.PlanError as exc:
        raise HTTPException(409, str(exc)) from None
    except (httpx.HTTPError, ValueError, KeyError, TypeError):
        raise HTTPException(502, "토스에서 시세를 확인하지 못했습니다. 연결 설정과 허용 IP를 확인하세요.") from None


async def paper_view():
    state = await asyncio.to_thread(paper_rebalance.load, engine)
    saved, _ = await asyncio.to_thread(allocation.load, engine)
    return {"paper": paper_rebalance.view(state, saved), "server_enabled": paper_rebalance.server_enabled(),
            "interval_minutes": paper_rebalance.interval_minutes()}


@app.get("/api/paper")
async def paper_state():
    return await paper_view()


@app.post("/api/paper/start")
async def start_paper(data: paper_rebalance.PaperStart):
    await asyncio.to_thread(paper_rebalance.start, engine, data, datetime.now(timezone.utc))
    return await paper_view()


@app.put("/api/paper/options")
async def paper_options(options: paper_rebalance.PaperOptions):
    await paper_call(lambda: asyncio.to_thread(paper_rebalance.set_options, engine, options))
    return await paper_view()


@app.post("/api/paper/run")
async def run_paper(request: Request):
    """Paper only: reads quotes, fills in the virtual account. Never reaches the order API."""
    broker = broker_accounts.get(request_user(request))["broker"]
    run = await paper_call(lambda: paper_rebalance.run_once(broker, engine, datetime.now(timezone.utc),
                                                            asyncio.to_thread))
    return {"run": run, **await paper_view()}


@app.post("/api/paper/refresh")
async def refresh_paper(request: Request):
    broker = broker_accounts.get(request_user(request))["broker"]
    await paper_call(lambda: paper_rebalance.refresh_value(broker, engine, datetime.now(timezone.utc),
                                                           asyncio.to_thread))
    return await paper_view()


# ---------------------------------------------------------------- strategy paper accounts (read-only quotes)

async def strategy_view(request):
    state = await asyncio.to_thread(strategy_paper.load, engine)
    return {"strategies": strategy_paper.view(state), "job": strategy_paper.job_status(request_user(request)),
            "server_enabled": paper_rebalance.server_enabled(), "interval_minutes": paper_rebalance.interval_minutes(),
            "catalog": strategy_paper.strategies.STRATEGIES}


@app.get("/api/strategies")
async def strategies_state(request: Request):
    return await strategy_view(request)


@app.post("/api/strategies/start")
async def start_strategies(data: strategy_paper.StrategyStart, request: Request):
    if strategy_paper.job_status(request_user(request))["running"]:
        raise HTTPException(409, "전략 모의투자 작업이 진행 중입니다. 끝난 뒤 다시 시도하세요.")
    await asyncio.to_thread(strategy_paper.start, engine, data, datetime.now(timezone.utc))
    return await strategy_view(request)


@app.put("/api/strategies/options")
async def strategy_options(options: strategy_paper.StrategyOptions, request: Request):
    try:
        await asyncio.to_thread(strategy_paper.set_options, engine, options)
    except rebalance.PlanError as exc:
        raise HTTPException(409, str(exc)) from None
    return await strategy_view(request)


def strategy_job(request, action):
    user = request_user(request)
    state = engine  # bind the request's account storage before leaving the request
    broker = broker_accounts.get(user)["broker"]

    async def work(progress):
        await action(broker, state, progress)
    if not strategy_paper.launch(user, work):
        raise HTTPException(409, "전략 모의투자 작업이 이미 진행 중입니다.")


@app.post("/api/strategies/run")
async def run_strategies(request: Request):
    """Background: signals from Naver closes, fills in the virtual accounts. Never reaches the order API."""
    if await asyncio.to_thread(strategy_paper.load, engine) is None:
        raise HTTPException(409, "먼저 전략 모의투자를 시작하세요.")
    strategy_job(request, lambda broker, eng, progress: strategy_paper.run_all(
        broker, eng, datetime.now(timezone.utc), asyncio.to_thread, "manual", progress))
    return await strategy_view(request)


@app.post("/api/strategies/refresh")
async def refresh_strategies(request: Request):
    if await asyncio.to_thread(strategy_paper.load, engine) is None:
        raise HTTPException(409, "먼저 전략 모의투자를 시작하세요.")
    strategy_job(request, lambda broker, eng, progress: strategy_paper.refresh(
        broker, eng, datetime.now(timezone.utc), asyncio.to_thread))
    return await strategy_view(request)


# ---------------------------------------------------------------- strategy link (targets only; orders need approval)

async def link_view(request):
    state = await asyncio.to_thread(strategy_link.load, engine)
    return {"link": strategy_link.view(state), "job": strategy_paper.job_status("link:" + request_user(request)),
            "telegram": alert_monitor.alerts_enabled}


def start_link_check(request, force):
    user = request_user(request)
    bound = engine

    async def work(progress):
        progress("전략 신호를 계산하는 중")
        await strategy_link.check(bound, datetime.now(timezone.utc), asyncio.to_thread,
                                  notify_strategy_link if user == "owner" else None, force=force)
    key = "link:" + user
    return strategy_paper.launch(key, work)


@app.get("/api/strategy-link")
async def strategy_link_state(request: Request):
    return await link_view(request)


@app.put("/api/strategy-link")
async def save_strategy_link(data: strategy_link.LinkSettings, request: Request):
    await asyncio.to_thread(strategy_link.save_settings, engine, data)
    if data.enabled:
        start_link_check(request, False)
    return await link_view(request)


@app.post("/api/strategy-link/check")
async def check_strategy_link(request: Request):
    state = await asyncio.to_thread(strategy_link.load, engine)
    if not state["enabled"]:
        raise HTTPException(409, "먼저 전략 연동을 켜세요.")
    if not start_link_check(request, True):
        raise HTTPException(409, "전략 신호를 이미 계산하고 있습니다.")
    return await link_view(request)


@app.get('/api/market/quotes')
def market_quotes(): return engine.market_state()
@app.get('/api/market/history/{symbol}')
def market_history(symbol:str): return engine.market_history(symbol)

@app.get("/lab/us")
def us_lab(): return FileResponse(static/"us-lab.html")

@app.get("/lab")
def lab(): return FileResponse(static/"lab.html")

@app.get('/lab/comparison')
def lab_comparison(): return FileResponse(static/'comparison.html')

from app.auth import AuthSettings, AuthStore, install_auth
auth_store = AuthStore(os.getenv('INVESTPILOT_AUTH_DB','data/auth.db'))
install_auth(app, auth_store, AuthSettings.environment(), static)

class PaperSource(BaseModel):
    source: Literal['manual','toss_live']
class MarketRefresh(BaseModel):
    symbol: str | None = Field(default=None,pattern=r'^\d{6}$')
class CategoryInput(BaseModel):
    symbol: str = Field(pattern=r'^[A-Za-z0-9.\-]{1,20}$')
    category: str = Field(min_length=1,max_length=40)

@app.put('/api/paper/source')
def paper_source(data:PaperSource):return engine.price_source(data.source)

class CategoryBatch(BaseModel):
    symbols: list[str] = Field(min_length=1, max_length=200)
    category: str = Field(min_length=1, max_length=40)


def assign_category(symbols, category):
    import re
    if any(not re.fullmatch(r'[A-Za-z0-9.\-]{1,20}', symbol) for symbol in symbols):
        raise HTTPException(400, '종목 코드를 확인하세요')
    category = category.strip()
    if not category or any(ord(c) < 32 for c in category):
        raise HTTPException(400, '카테고리를 입력하세요')
    try:
        return engine.assign_categories(list(dict.fromkeys(symbols)), category)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None


@app.put('/api/broker/categories')
def category(data:CategoryInput):
    return assign_category([data.symbol], data.category)


@app.put('/api/broker/categories/batch')
def categories_batch(data:CategoryBatch):
    return assign_category(data.symbols, data.category)


@app.post('/api/broker/exchange-rate/refresh')
async def portfolio_exchange_rate(request: Request):
    from app.portfolio import exchange_rate
    item = broker_accounts.get(request_user(request))
    try:
        async with item['lock']:
            raw = await item['broker'].read('/api/v1/exchange-rate', params={'baseCurrency':'USD','quoteCurrency':'KRW'})
            fx = exchange_rate(raw)
            if fx is None:
                raise ValueError('Invalid FX')
            item['portfolio_fx'] = raw
        await asyncio.to_thread(engine.portfolio_fx, raw)
        return fx
    except Exception:
        raise HTTPException(502, '환율을 확인하지 못했습니다. 거래통화 금액은 계속 확인할 수 있습니다.') from None


@app.get('/api/broker/breakdown')
def portfolio_breakdown(request:Request):
    from app.portfolio import breakdown
    item = broker_accounts.get(request_user(request))
    cached = item.get('portfolio_fx')
    if cached is None:
        history = engine.portfolio_fx()
        cached = history[-1] if history else None
    return breakdown(item['broker'].holdings, engine.categories(),
                     fx=cached, retrieved_at=item.get('holdings_retrieved_at'))

@app.post('/api/market/refresh')
async def market_refresh(data:MarketRefresh,request:Request):
    from decimal import Decimal
    from datetime import datetime,timezone
    from app.engine import WATCHLIST
    symbols=[data.symbol] if data.symbol else [s for s,n,t in WATCHLIST]
    item=broker_accounts.get(request_user(request))
    try:
        async with item['lock']:
            prices=await item['broker'].read('/api/v1/prices',params={'symbols':','.join(symbols)})
        accepted=[]
        for q in prices:
            if q.get('symbol') not in symbols or q.get('currency')!='KRW':continue
            stamp=datetime.fromisoformat(q['timestamp'].replace('Z','+00:00'))
            price=Decimal(q['lastPrice'])
            if not stamp.tzinfo or not price.is_finite() or price<=0 or price!=price.to_integral_value() or price>100000000:continue
            age=(datetime.now(timezone.utc)-stamp).total_seconds()
            if age< -5 or age>60:continue
            await asyncio.to_thread(engine.market_tick,q['symbol'],int(price),stamp.astimezone(timezone.utc).isoformat())
            accepted.append(q['symbol'])
        return {'updated':accepted,'message':'시세 조회 완료' if accepted else '60초 이내 시세가 없습니다. 장 마감·거래 중단·응답 시각을 확인하세요.'}
    except Exception as exc:raise HTTPException(502,connection_error(exc)) from None


@app.get('/api/collection/status')
async def collection_status(request: Request):
    if getattr(request.state, 'user_id', None) != 'owner':
        raise HTTPException(403, '관리자만 수집 상태를 확인할 수 있습니다.')
    from starlette.concurrency import run_in_threadpool
    return await run_in_threadpool(collector.status)


from app.dividends import DividendScenario, estimate as dividend_estimate
from app.dividend_market import DividendMarket, DividendMarketQuote, DividendUnavailable
dividend_market = DividendMarket()


def dividend_result(data, market, request):
    item = broker_accounts.get(request_user(request))
    cached = item.get('portfolio_fx')
    if cached is None:
        history = engine.portfolio_fx()
        cached = history[-1] if history else None
    try:
        return dividend_estimate(data, market, fx=cached)
    except ValueError:
        raise HTTPException(409, '종목의 통화와 조회된 배당 데이터 유효시간을 확인하세요.') from None


async def lookup_dividend(symbol):
    try:
        return await dividend_market.lookup(symbol)
    except DividendUnavailable as exc:
        raise HTTPException(409, str(exc)) from None


@app.get('/api/broker/dividends/quote/{symbol}')
async def dividend_quote(symbol: str):
    return (await lookup_dividend(symbol)).model_dump(mode='json')


@app.post('/api/broker/dividends/calculate')
async def calculate_dividends(data: DividendScenario, request: Request):
    return dividend_result(data, await lookup_dividend(data.symbol), request)


@app.put('/api/broker/dividends/scenario')
async def save_dividend_scenario(data: DividendScenario, request: Request):
    market = await lookup_dividend(data.symbol)
    result = dividend_result(data, market, request)
    await asyncio.to_thread(engine.dividend_scenario, {'request':data.model_dump(mode='json'), 'market':market.model_dump(mode='json')})
    return result


@app.get('/api/broker/dividends/scenario')
def get_dividend_scenario(request: Request):
    saved = engine.dividend_scenario()
    if not saved:
        return None
    try:
        data = DividendScenario.model_validate(saved['request'])
        market = DividendMarketQuote.model_validate(saved['market'])
        if market.fresh():
            return dividend_result(data, market, request)
        return dict(assumptions=data.model_dump(mode='json'),market=None,converted=[],status='needs_lookup',
                    note='저장된 배당 데이터가 오래되었습니다. 종목 배당 정보를 다시 조회하세요.')
    except (ValueError, KeyError, TypeError):
        # Legacy user-entered yields are not silently reused as market data.
        return dict(assumptions=None,market=None,converted=[],status='needs_lookup',
                    note='기존 직접 입력 배당률은 사용하지 않습니다. 종목을 선택해 배당 정보를 조회하세요.')


@app.get('/api/broker/exchange-rate')
def portfolio_fx_history():
    from app.portfolio import exchange_rate
    history = engine.portfolio_fx()
    last = history[-1] if history else None
    return dict(latest=dict(rate=last['rate'],observed_at=last['observed_at'],
                            valid_from=last['validFrom'],valid_until=last['validUntil'],
                            valid=exchange_rate(last) is not None) if last else None,
                history=[dict(rate=row['rate'],observed_at=row['observed_at']) for row in history],
                note='실제 환율 조회 성공 시점에 기록한 최대 300개 관측값입니다. 전체 시장의 과거 환율이나 실시간 스트리밍이 아닙니다.')


# Register last to dispatch MCP before cookie auth and account experiment middleware.
from app.mcp_server import install_mcp
mcp_component = install_mcp(app, auth_store, broker_accounts)
