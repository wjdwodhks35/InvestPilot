"""Target asset allocation: a short risk survey -> model allocation -> per-symbol targets.

An allocation splits the account into asset classes (국내주식, 미국주식, 채권 ETF, 현금).
Each class holds one or more symbols and its weight is split evenly between them.
Saving an allocation changes nothing in the real account. "Apply" copies the per-symbol
targets into the rebalancing settings (app.rebalance), which still need approval to trade.
This module never sends orders.
"""

from datetime import datetime, timedelta
from decimal import ROUND_FLOOR, Decimal

from pydantic import BaseModel, Field, field_validator, model_validator

from app.live_watch import KST, read_setting, write_setting
from app.rebalance import SYMBOL, RebalanceSettings

SETTINGS_KEY = "allocation_settings"
CLASSES = {"kr_equity": "국내주식", "us_equity": "미국주식", "bond": "채권 ETF", "cash": "현금"}
OTHER = "기타"

# Default ETFs per class, all listed on KRX so the whole allocation trades in KRW.
DEFAULT_SYMBOLS = {
    "kr_equity": [{"symbol": "069500", "name": "KODEX 200"}],
    "us_equity": [{"symbol": "360750", "name": "TIGER 미국S&P500"}],
    "bond": [{"symbol": "148070", "name": "KOSEF 국고채10년"}],
    "cash": [],
}

PROFILES = {
    "stable": {"name": "안정형", "weights": {"kr_equity": 10, "us_equity": 20, "bond": 50, "cash": 20},
               "summary": "손실을 줄이는 데 무게를 둡니다. 주식 30%, 채권과 현금 70%."},
    "balanced": {"name": "중립형", "weights": {"kr_equity": 25, "us_equity": 35, "bond": 30, "cash": 10},
                 "summary": "성장과 안정의 균형입니다. 주식 60%, 채권과 현금 40%."},
    "growth": {"name": "적극형", "weights": {"kr_equity": 30, "us_equity": 50, "bond": 15, "cash": 5},
               "summary": "장기 성장에 무게를 둡니다. 주식 80%, 채권과 현금 20%. 하락 폭이 큽니다."},
}

# Each answer scores 1 (careful) .. 4 (aggressive).
QUESTIONS = [
    {"key": "horizon", "text": "이 돈을 얼마 동안 투자할 수 있나요?",
     "options": ["1년 이내", "1~3년", "3~7년", "7년 이상"]},
    {"key": "loss", "text": "1년 동안 평가금액이 얼마나 떨어져도 버틸 수 있나요?",
     "options": ["5% 이내", "10% 정도", "20% 정도", "30% 이상도 괜찮음"]},
    {"key": "goal", "text": "투자 목표에 가장 가까운 것은?",
     "options": ["원금 지키기", "예금보다 조금 높은 수익", "시장 평균 수익", "시장보다 높은 수익"]},
    {"key": "experience", "text": "주식·ETF 투자 경험은?",
     "options": ["없음", "1년 미만", "1~5년", "5년 이상"]},
    {"key": "income", "text": "수입은 얼마나 안정적인가요?",
     "options": ["불안정하고 이 돈이 생활비", "조금 불안정", "안정적", "매우 안정적이고 여유 자금"]},
]


class SurveyAnswers(BaseModel):
    """Index (0..3) of the chosen option for each question."""
    horizon: int = Field(ge=0, le=3)
    loss: int = Field(ge=0, le=3)
    goal: int = Field(ge=0, le=3)
    experience: int = Field(ge=0, le=3)
    income: int = Field(ge=0, le=3)


def recommend(answers):
    score = sum(getattr(answers, q["key"]) + 1 for q in QUESTIONS)  # 5..20
    profile = "stable" if score <= 10 else "balanced" if score <= 15 else "growth"
    reasons = []
    # Short horizon or money needed to live on: never more than the stable mix.
    if answers.horizon == 0:
        profile, reasons = "stable", ["1년 안에 쓸 돈은 주식 비중을 낮게 둡니다."]
    elif answers.income == 0 and profile == "growth":
        profile, reasons = "balanced", ["생활비로 쓸 수 있는 돈이라 적극형 대신 중립형으로 낮췄습니다."]
    elif answers.loss == 0 and profile != "stable":
        profile, reasons = "stable", ["감당할 손실이 5% 이내라 안정형으로 맞췄습니다."]
    model = PROFILES[profile]
    return dict(score=score, profile=profile, name=model["name"], summary=model["summary"], reasons=reasons,
                sleeves=[dict(key=key, name=CLASSES[key], weight=model["weights"][key],
                              symbols=[dict(s) for s in DEFAULT_SYMBOLS[key]]) for key in CLASSES])


class Holding(BaseModel):
    symbol: str
    name: str = Field(default="", max_length=40)

    @field_validator("symbol")
    @classmethod
    def valid_symbol(cls, value):
        value = value.strip().upper()
        if not SYMBOL.match(value):
            raise ValueError(f"종목 코드가 올바르지 않습니다: {value[:12]}")
        return value


class Sleeve(BaseModel):
    key: str
    weight: float = Field(ge=0, le=100)
    symbols: list[Holding] = Field(default_factory=list, max_length=10)

    @field_validator("key")
    @classmethod
    def known_class(cls, value):
        if value not in CLASSES:
            raise ValueError("알 수 없는 자산군입니다.")
        return value

    @model_validator(mode="after")
    def symbols_for_invested_classes(self):
        if self.key == "cash":
            self.symbols = []
        elif self.weight > 0 and not self.symbols:
            raise ValueError(f"{CLASSES[self.key]}에 담을 종목을 하나 이상 넣으세요.")
        return self


class Allocation(BaseModel):
    profile: str | None = None
    answers: SurveyAnswers | None = None
    sleeves: list[Sleeve] = Field(min_length=1, max_length=len(CLASSES))
    drift_band_pct: float = Field(default=5.0, ge=1, le=20)
    review_months: int = Field(default=3, ge=1, le=12)

    @model_validator(mode="after")
    def consistent(self):
        keys = [s.key for s in self.sleeves]
        if len(keys) != len(set(keys)):
            raise ValueError("같은 자산군이 두 번 들어 있습니다.")
        if abs(sum(s.weight for s in self.sleeves) - 100) > 0.01:
            raise ValueError("자산군 비중 합계는 100%여야 합니다.")
        seen = set()
        for sleeve in self.sleeves:
            for holding in sleeve.symbols:
                if holding.symbol in seen:
                    raise ValueError(f"{holding.symbol}이(가) 두 자산군에 들어 있습니다.")
                seen.add(holding.symbol)
        return self


def targets(allocation):
    """Per-symbol target weights. Class weight is split evenly; rounding leaves the rest in cash."""
    out = {}
    for sleeve in allocation.sleeves:
        if sleeve.key == "cash" or not sleeve.symbols:
            continue
        share = (Decimal(str(sleeve.weight)) / len(sleeve.symbols)).quantize(Decimal("0.01"), ROUND_FLOOR)
        for holding in sleeve.symbols:
            out[holding.symbol] = float(share)
    return out


def class_of(allocation):
    return {h.symbol: s.key for s in allocation.sleeves for h in s.symbols}


def rebalance_settings(allocation, base):
    """RebalanceSettings for this allocation; keeps the plan limit and tax from `base`."""
    return RebalanceSettings(targets=targets(allocation), band_pct=allocation.drift_band_pct,
                             max_plan_krw=base.max_plan_krw, kr_sell_tax_pct=base.kr_sell_tax_pct)


# ---------------------------------------------------------------- drift

def drift(allocation, positions, cash_pct, last_rebalanced_at, now):
    """Class weights from a rebalance plan's positions -> whether rebalancing is due.

    Due when any class is more than drift_band_pct away from its target, or when
    review_months passed since the last rebalance."""
    owner = class_of(allocation)
    current = {key: Decimal(0) for key in CLASSES}
    other = Decimal(0)
    for position in positions:
        value = Decimal(position.get("current_pct") or position.get("pct") or 0)
        key = owner.get(position["symbol"])
        if key:
            current[key] += value
        else:
            other += value
    current["cash"] += Decimal(cash_pct or 0)
    band = Decimal(str(allocation.drift_band_pct))
    rows, reasons = [], []
    weights = {s.key: Decimal(str(s.weight)) for s in allocation.sleeves}
    for key, name in CLASSES.items():
        target = weights.get(key, Decimal(0))
        diff = current[key] - target
        over = abs(diff) > band
        if over:
            reasons.append(f"{name} {current[key]:.1f}%: 목표 {target:.1f}%에서 {diff:+.1f}%p 벗어남")
        rows.append(dict(key=key, name=name, current_pct=f"{current[key]:.2f}", target_pct=f"{target:.2f}",
                         diff_pct=f"{diff:.2f}", over=over))
    if other > band:
        reasons.append(f"배분에 없는 종목 {other:.1f}%")
    if other:
        rows.append(dict(key="other", name=OTHER, current_pct=f"{other:.2f}", target_pct="0.00",
                         diff_pct=f"{other:.2f}", over=other > band))
    review_due = None
    if last_rebalanced_at:
        review_due = datetime.fromisoformat(last_rebalanced_at) + timedelta(days=30 * allocation.review_months)
        if now >= review_due:
            reasons.append(f"마지막 리밸런싱 뒤 {allocation.review_months}개월이 지남")
    return dict(due=bool(reasons), reasons=reasons, classes=rows, band_pct=allocation.drift_band_pct,
                review_due=review_due.astimezone(KST).date().isoformat() if review_due else None)


# ---------------------------------------------------------------- storage

def load(engine):
    with engine.db() as connection:
        data = read_setting(connection, SETTINGS_KEY, None)
    if not data:
        return None, None
    return Allocation(**data["allocation"]), data.get("applied_at")


def save(engine, allocation):
    with engine.db() as connection:
        connection.execute("BEGIN IMMEDIATE")
        previous = read_setting(connection, SETTINGS_KEY, None) or {}
        write_setting(connection, SETTINGS_KEY, dict(allocation=allocation.model_dump(),
                                                     saved_at=datetime.now(KST).isoformat(),
                                                     applied_at=previous.get("applied_at")))
    return allocation


def apply(engine, now):
    """Copy the saved allocation into the rebalancing targets. Sends nothing.

    A changed target invalidates any automatic-rebalancing mandate (its fingerprint)."""
    from app import rebalance
    allocation, _ = load(engine)
    if allocation is None:
        raise ValueError("먼저 목표 자산 배분을 저장하세요.")
    base, _ = rebalance.load(engine)
    settings = rebalance_settings(allocation, base)
    rebalance.save_settings(engine, settings)
    with engine.db() as connection:
        connection.execute("BEGIN IMMEDIATE")
        data = read_setting(connection, SETTINGS_KEY, {})
        data["applied_at"] = now.isoformat()
        write_setting(connection, SETTINGS_KEY, data)
    return settings


def applied_matches(allocation, settings):
    """True while the rebalancing targets are still the ones this allocation produces."""
    return allocation is not None and targets(allocation) == settings.targets \
        and allocation.drift_band_pct == settings.band_pct
