"use strict";

const cards = new Map();
const sellCards = new Map();
const groups = {
    holding: document.getElementById("watch-holdings"),
    candidate: document.getElementById("watch-candidates"),
    buy: document.getElementById("watch-buy-signals"),
};
const sellList = document.getElementById("watch-sell");
const sellSetup = document.getElementById("sell-setup");
const sellHoldingsSlot = document.getElementById("sell-holdings-slot");
const holdingSlot = document.getElementById("holding-slot");
const sellNote = document.getElementById("sell-note");
const status = document.getElementById("watch-status");
const buyNote = document.getElementById("buy-note");
const observation = document.getElementById("watch-observation");
const switches = [...document.querySelectorAll(".watch-switch button")];
const errorBox = document.getElementById("watch-error");
const refreshButton = document.getElementById("watch-refresh");
const levels = ["발", "무릎", "허리", "어깨", "머리"];
const labels = {buy: "매수 검토", reduce: "비중 축소 검토", hold: "보유 관찰", wait: "관망", unavailable: "판단 보류"};
const assessmentLabels = {risk: "위험", caution: "주의", neutral: "중립", favorable: "추세 양호", unavailable: "판단 보류"};
const assessmentSummary = document.getElementById("holding-assessment-summary");
const time = new Intl.DateTimeFormat("ko-KR", {
    timeZone: "Asia/Seoul", month: "numeric", day: "numeric", hour: "2-digit", minute: "2-digit",
});
const priceFormatters = new Map();
function formatPrice(value, currency) {
    if (value == null) return "—";
    if (!priceFormatters.has(currency)) {
        priceFormatters.set(currency, new Intl.NumberFormat("ko-KR", {style: "currency", currency}));
    }
    return priceFormatters.get(currency).format(value);
}
const percent = value => value == null ? "—" : `${value > 0 ? "+" : ""}${value.toFixed(1)}%`;

function showPanel(id) {
    const slot = id === "watch-sell-panel" ? sellHoldingsSlot : holdingSlot;
    if (groups.holding.parentElement !== slot) slot.append(groups.holding);
    for (const button of switches) {
        const panel = document.getElementById(button.getAttribute("aria-controls"));
        const selected = panel.id === id;
        panel.hidden = !selected;
        button.setAttribute("aria-pressed", selected);
    }
}

for (const button of switches) {
    button.onclick = () => {
        if (location.hash.startsWith("#watch-")) history.replaceState(null, "", location.pathname + location.search);
        showPanel(button.getAttribute("aria-controls"));
    };
}

let pendingCard = location.hash;
function openLinkedCard() {
    const hash = location.hash;
    if (!hash.startsWith("#watch-") || pendingCard !== hash) return;
    const card = document.getElementById(hash.slice(1));
    const panel = card?.closest(".watch-panel");
    if (!panel) return;
    pendingCard = "";
    showPanel(panel.id);
    card.focus({preventScroll: true});
    card.scrollIntoView({block: "start"});
}

window.addEventListener("hashchange", () => {
    pendingCard = location.hash;
    openLinkedCard();
});

function displayGroup(item) {
    return item.group === "candidate" && item.fresh && item.signal.action === "buy" ? "buy" : item.group;
}

function setBuyNote(message) {
    if (buyNote.textContent !== message) buyNote.textContent = message;
}

function makeCard(item) {
    const node = document.getElementById("watch-card").content.firstElementChild.cloneNode(true);
    node.id = `watch-${item.symbol}`;
    node.tabIndex = -1;
    const field = name => node.querySelector(`[data-field="${name}"]`);
    const form = node.querySelector("form");
    form.hidden = !item.stream_supported;
    field("name").textContent = item.name;
    field("symbol").textContent = item.symbol;
    const card = {node, field};
    const context = field("holding-context");
    context.addEventListener("toggle", () => {
        if (context.open && !context.hidden) loadHoldingContext(card, item.symbol);
    });
    form.elements.entry.value = item.rule.entry ?? "";
    form.elements.exit.value = item.rule.exit ?? "";
    field("sell-apply").addEventListener("click", () => {
        const suggested = cards.get(item.symbol)?.sellPrice;
        if (suggested == null) return;
        form.elements.exit.value = suggested;
        field("message").textContent = "추천 가격을 입력했습니다. 기준가 저장을 눌러야 적용됩니다.";
        form.elements.exit.focus();
    });
    form.addEventListener("submit", async event => {
        event.preventDefault();
        const button = form.querySelector("button");
        button.disabled = true;
        try {
            const entry = form.elements.entry.value ? form.elements.entry.valueAsNumber : null;
            const exit = form.elements.exit.value ? form.elements.exit.valueAsNumber : null;
            if (entry != null && exit != null && exit >= entry) {
                throw Error(`매도 검토 기준가는 매수 신호 기준가(${formatPrice(entry, item.currency)})보다 낮아야 합니다. 두 가격은 내 보유 탭에서 수정할 수 있습니다.`);
            }
            const response = await fetch(`/api/live-watch/${item.symbol}`, {
                method: "PUT", headers: {"Content-Type": "application/json"},
                body: JSON.stringify({entry, exit}),
            });
            if (!response.ok) throw Error("기준을 저장하지 못했습니다. 가격과 로그인 상태를 확인하세요.");
            field("message").textContent = "기준을 저장했습니다. 완료된 구간이 쌓이면 다시 판단합니다.";
            if (!refreshing) await requestMarket("GET");
        } catch (error) {
            field("message").textContent = error.message;
        } finally {
            button.disabled = false;
        }
    });
    return card;
}

function renderHoldingContext(field, {sector, filings}) {
    const windows = sector.windows ?? [];
    const allBelow = windows.length && windows.every(row => row.excess < 0);
    const allAbove = windows.length && windows.every(row => row.excess > 0);
    const trend = allBelow ? "업종 표본 대비 약세" : allAbove ? "업종 표본 대비 강세" : "기간별 성과 혼조";
    field("sector-note").textContent = [sector.name, sector.reason || trend].filter(Boolean).join(" · ");
    field("sector-table").hidden = !windows.length;
    field("sector-rows").replaceChildren(...windows.map(row => {
        const tr = document.createElement("tr");
        const heading = document.createElement("th");
        heading.scope = "row";
        heading.textContent = `${row.sessions}거래일`;
        tr.append(heading);
        for (const value of [percent(row.stock), percent(row.industry), percent(row.excess).replace("%", "%p")]) {
            const cell = document.createElement("td");
            cell.textContent = value;
            tr.append(cell);
        }
        return tr;
    }));
    field("sector-basis").textContent = windows.length
        ? `${sector.as_of} 종가 기준 · KRX KIND 업종 분류 · 토스 수정주가 · 시총 상위 표본 동일가중 (${sector.peers.length}종목: ${sector.peers.map(peer => peer.name).join(", ")})`
        : "";

    const records = filings.items ?? [];
    field("filing-note").textContent = filings.reason || (records.length
        ? `KRX KIND · 최신 ${records.length}건 · ${time.format(new Date(filings.checked_at))} 조회`
        : `KRX KIND · 최근 30일 조회 결과 없음 · ${time.format(new Date(filings.checked_at))} 조회`);
    field("filing-list").replaceChildren(...records.map(record => {
        const li = document.createElement("li");
        const link = document.createElement("a");
        link.href = record.url;
        link.target = "_blank";
        link.rel = "noopener noreferrer";
        link.textContent = record.title;
        const date = document.createElement("small");
        date.textContent = time.format(new Date(record.published_at));
        li.append(link, date);
        return li;
    }));
}

async function loadHoldingContext(card, symbol) {
    if (card.contextLoading || Date.now() - (card.contextCheckedAt ?? 0) < 300000) return;
    const {field} = card;
    card.contextLoading = true;
    field("context-status").textContent = "업종 비교와 공시를 조회하고 있습니다.";
    field("context-results").hidden = true;
    try {
        const response = await fetch(`/api/live-watch/holdings/${encodeURIComponent(symbol)}/context`, {
            cache: "no-store", signal: AbortSignal.timeout(27000),
        });
        if (!response.ok) {
            throw Error(response.status === 409 ? "보유종목을 갱신한 뒤 다시 열어주세요." : "업종·공시를 조회하지 못했습니다.");
        }
        const result = await response.json();
        renderHoldingContext(field, result);
        if (result.sector.windows || result.filings.items) card.contextCheckedAt = Date.now();
        field("context-results").hidden = false;
        field("context-status").textContent = "";
    } catch (error) {
        field("context-status").textContent = error.name === "TimeoutError"
            ? "업종·공시 조회가 지연됐습니다. 잠시 후 다시 열어주세요." : error.message;
    } finally {
        card.contextLoading = false;
    }
}

function renderAssessment(field, assessment) {
    field("holding-assessment").hidden = !assessment;
    if (!assessment) return;
    field("assessment-status").textContent = assessmentLabels[assessment.status];
    field("holding-assessment").dataset.status = assessment.status;
    field("assessment-reason").textContent = assessment.reason;
}

function render(item) {
    if (!cards.has(item.symbol)) cards.set(item.symbol, makeCard(item));
    const card = cards.get(item.symbol);
    const {node, field} = card;
    const key = JSON.stringify(item);
    if (card.key === key) return node;
    card.key = key;
    field("name").textContent = item.name;
    node.querySelector("form").hidden = !item.stream_supported;
    field("price").textContent = formatPrice(item.price, item.currency);
    field("time").textContent = item.at
        ? `${item.fresh ? "실시간 체결" : "조회 시세"} · ${time.format(new Date(item.at))}`
        : item.price == null ? "시세 대기" : "계좌 조회 가격";
    field("account").hidden = item.group !== "holding";
    field("holding-context").hidden = item.group !== "holding";
    renderAssessment(field, item.holding_assessment);
    field("pnl").textContent = item.average == null ? "평단 확인 필요"
        : `${percent(item.return_pct)} · 평단 ${formatPrice(item.average, item.currency)} · ${item.quantity}주`;
    const level = item.level;
    const buyRange = item.buy_review_range;
    field("buy-range").hidden = item.group !== "candidate";
    field("buy-prices").textContent = buyRange
        ? `${formatPrice(buyRange.lower, item.currency)} ~ ${formatPrice(buyRange.upper, item.currency)}`
        : "계산 가능한 가격 범위 없음";
    field("buy-basis").textContent = buyRange ? `20일선 기준 · ${level.as_of}` : "";
    const sell = item.group === "holding" ? item.sell_review_price : null;
    card.sellPrice = sell?.price ?? null;
    field("sell-range").hidden = !sell;
    field("sell-apply").hidden = !item.stream_supported;
    field("sell-price").textContent = sell ? formatPrice(sell.price, item.currency) : "";
    field("sell-basis").textContent = sell ? `${sell.basis} · ${sell.as_of} 일봉 기준 · 참고용, 주문 아님` : "";
    const target = item.group === "holding" ? item.sell_target_price : null;
    field("target-range").hidden = !target;
    field("target-price").textContent = target ? formatPrice(target.price, item.currency) : "";
    field("target-basis").textContent = target ? `${target.basis} · ${target.as_of} 일봉 기준 · 참고용, 주문 아님` : "";
    const range = level?.range_percent;
    const position = Number.isFinite(range) ? levels[Math.min(4, Math.max(0, Math.floor(range / 20)))] : null;
    field("buy-position").textContent = position ? `기술적 위치 · ${position}` : "기술적 위치 · 계산 대기";
    const label = range == null ? "위치 계산 전"
        : range > 100 ? "최근 고점 위" : range < 0 ? "최근 저점 아래"
        : range >= 67 ? "상단" : range >= 33 ? "중간" : "하단";
    field("range").textContent = !level ? "일봉 조회 대기" : `${level.sessions}거래일 ${label}${range == null ? "" : ` · 범위의 ${range.toFixed(0)}%`}`;
    field("range").title = level ? `${level.as_of} 기준 · 저점 ${formatPrice(level.low, item.currency)} · 고점 ${formatPrice(level.high, item.currency)}` : "";
    field("trend").textContent = percent(level?.distance20);
    field("trend").title = level?.ma20 ? `20일선 ${formatPrice(level.ma20, item.currency)} · ${level.as_of} 기준` : "";
    field("selection").textContent = item.selection_reason || "";
    const {signal} = item;
    const action = item.group === "holding" && item.stream_supported && item.rule.exit == null
        ? "기준가 미설정" : labels[signal.action];
    if (field("action").textContent !== action) field("action").textContent = action;
    field("action").dataset.action = signal.action;
    field("reason").textContent = action === "기준가 미설정"
        ? "매도 검토 기준가를 저장하면 장중 시세를 확인합니다." : signal.reason;
    field("bar").textContent = signal.at ? `${time.format(new Date(signal.at))} · ${formatPrice(signal.price, item.currency)}` : "";
    const recent = item.history.slice(0, 8);
    const historyKey = JSON.stringify([item.currency, recent]);
    if (card.historyKey === historyKey) return node;
    card.historyKey = historyKey;
    const history = recent.map(row => {
        const li = document.createElement("li");
        li.textContent = `${time.format(new Date(row.at))} · ${labels[row.action]} · ${formatPrice(row.price, item.currency)}`;
        return li;
    });
    if (!history.length) {
        const li = document.createElement("li");
        li.textContent = "아직 기록이 없습니다.";
        history.push(li);
    }
    field("history").replaceChildren(...history);
    return node;
}

function setSellNote(message) {
    if (sellNote.textContent !== message) sellNote.textContent = message;
}

function renderSellReview(items, holdingsAt, hasHoldingError) {
    const holdings = items.filter(item => item.group === "holding");
    sellSetup.hidden = hasHoldingError || !holdingsAt || holdings.length === 0;
    const supported = holdings.filter(item => item.stream_supported);
    const watching = supported.filter(item => item.rule.exit != null);
    const ready = watching.filter(item => item.fresh && item.signal.at && item.signal.action !== "unavailable");
    const signals = hasHoldingError || !holdingsAt ? [] : ready.filter(item => item.signal.action === "reduce");
    const signalSymbols = new Set(signals.map(item => item.symbol));
    for (const [symbol, node] of sellCards) {
        if (!signalSymbols.has(symbol)) {
            node.remove();
            sellCards.delete(symbol);
        }
    }
    for (const item of signals) {
        if (!sellCards.has(item.symbol)) {
            const node = document.getElementById("sell-item").content.firstElementChild.cloneNode(true);
            sellCards.set(item.symbol, node);
            sellList.append(node);
        }
        const node = sellCards.get(item.symbol);
        const field = name => node.querySelector(`[data-sell="${name}"]`);
        const format = value => formatPrice(value, item.currency);
        field("name").textContent = item.name;
        field("reason").textContent = item.signal.reason;
        field("time").textContent = `판단 시각 ${time.format(new Date(item.signal.at))} · 판단 가격 ${format(item.signal.price)}`;
        field("price").textContent = format(item.price);
        const suggested = item.sell_review_price ? ` · 하락 검토선 ${format(item.sell_review_price.price)}` : "";
        field("position").textContent = `평단 대비 ${percent(item.return_pct)} · 매도 검토 기준가 ${format(item.rule.exit)}${suggested}`;
        field("holding").href = `#watch-${item.symbol}`;
    }

    if (hasHoldingError || !holdingsAt) setSellNote("보유내역을 조회하면 매도 검토 종목이 표시됩니다.");
    else if (!holdings.length) setSellNote("현재 조회된 보유종목이 없습니다.");
    else if (!supported.length) setSellNote("현재 보유종목 중 실시간 매도 검토를 지원하는 종목이 없습니다.");
    else if (!watching.length) setSellNote("아래 보유종목에서 매도 검토 기준가를 먼저 저장하세요.");
    else if (!ready.length) setSellNote("판단에 필요한 최근 5분 시세를 기다리고 있습니다.");
    else if (!signals.length) setSellNote("판단 가능한 보유종목 중 축소 기준에 도달한 종목이 없습니다.");
    else setSellNote(`축소 기준에 도달한 보유종목 ${signals.length}개`);
}

function renderPage({connection, items, errors, at, holdings_at: holdingsAt, alerts, real_orders: realOrders, candidate_source: source}) {
    window.renderRealOrders?.(realOrders, () => requestMarket("GET"));
    const message = (connection.connected ? "토스 실시간 연결됨"
        : connection.stream_enabled && connection.configured ? "토스 실시간 연결 대기 중" : "토스 실시간 시세 설정 필요")
        + (alerts?.telegram ? ` · 텔레그램 알림 켜짐(기준가 ${alerts.near_percent}% 이내)` : "");
    if (status.textContent !== message) status.textContent = message;
    const errorsText = Object.values(errors).join(" ");
    if (errorBox.textContent !== errorsText) errorBox.textContent = errorsText;
    renderSellReview(items, holdingsAt, Boolean(errors.holdings));
    const byGroup = {holding: [], candidate: [], buy: []};
    const symbols = new Set();
    for (const item of items) {
        symbols.add(item.symbol);
        byGroup[displayGroup(item)].push(item);
    }
    const flagged = byGroup.holding.filter(item => ["risk", "caution"].includes(item.holding_assessment?.status));
    const risks = flagged.filter(item => item.holding_assessment.status === "risk").length;
    assessmentSummary.hidden = flagged.length === 0;
    assessmentSummary.textContent = [risks && `위험 ${risks}종목`, flagged.length - risks && `주의 ${flagged.length - risks}종목`]
        .filter(Boolean).join(" · ");
    for (const [symbol, {node}] of cards) {
        if (!symbols.has(symbol)) {
            node.remove();
            cards.delete(symbol);
        }
    }
    for (const [group, container] of Object.entries(groups)) {
        // Preserve focus and form values during frequent quote updates.
        let sibling = container.firstElementChild;
        for (const item of byGroup[group]) {
            const node = render(item);
            if (node !== sibling) container.insertBefore(node, sibling);
            sibling = node.nextElementSibling;
        }
    }
    const buyCount = groups.buy.childElementCount;
    const candidateCount = buyCount + groups.candidate.childElementCount;
    observation.hidden = groups.candidate.childElementCount === 0;
    setBuyNote(buyCount ? `매수 확인 가격을 돌파한 후보 ${buyCount}개`
        : errors.candidates || !at ? "후보를 조회하면 매수 신호를 확인할 수 있습니다."
        : !candidateCount ? "현재 조건을 충족하는 후보가 없습니다."
        : "현재 매수 신호가 없습니다. 관찰 후보에서 매수 확인 가격을 설정할 수 있습니다.");
    openLinkedCard();
    document.getElementById("holding-note").textContent = holdingsAt
        ? `잔고 조회 ${time.format(new Date(holdingsAt))} · ${groups.holding.childElementCount}종목`
        : "토스 계좌를 연결하고 갱신하면 보유종목이 표시됩니다.";
    document.getElementById("candidate-note").textContent = at
        ? `갱신 ${time.format(new Date(at))} · ${source === "flow"
            ? "KRX 거래대금 증가와 외국인·기관 순매수 상위 종목" : "거래대금 상위 15개"}에서 조건을 충족한 후보 ${candidateCount}개`
        : "국내 보통주의 거래대금과 외국인·기관 수급을 분석합니다.";
    if (connection.configured && !started && !refreshing) refreshMarket();
}

let refreshing = false;
let started = false;
let revision = 0;
async function requestMarket(method) {
    const id = ++revision;
    try {
        const suffix = method === "POST" ? "/refresh" : "";
        const response = await fetch("/api/live-watch" + suffix, {method, cache: "no-store"});
        if (!response.ok) throw Error("조회하지 못했습니다. 토스 연결과 로그인 상태를 확인하세요.");
        const data = await response.json();
        if (id === revision) renderPage(data);
    } catch (error) {
        if (id !== revision) return;
        errorBox.textContent = error.message;
        status.textContent = "연결 확인 필요";
        renderSellReview([], null, true);
        setSellNote("시세를 다시 확인할 때까지 매도 검토를 보류합니다.");
        setBuyNote("시세를 다시 확인할 때까지 매수 신호를 보류합니다.");
        assessmentSummary.hidden = true;
        groups.candidate.prepend(...groups.buy.children);
        observation.hidden = groups.candidate.childElementCount === 0;
        for (const card of cards.values()) {
            card.key = undefined;
            const {field} = card;
            if (!field("holding-assessment").hidden) {
                renderAssessment(field, {status: "unavailable", reason: "시세 상태를 다시 확인할 때까지 판단을 보류합니다."});
            }
            field("action").textContent = labels.unavailable;
            field("action").dataset.action = "unavailable";
            field("reason").textContent = "시세 상태를 다시 확인할 때까지 판단을 보류합니다.";
            field("bar").textContent = "";
            field("time").textContent = "갱신 대기";
        }
    }
}

async function refreshMarket() {
    if (refreshing) return;
    started = true;
    refreshing = true;
    refreshButton.disabled = true;
    try {
        await requestMarket("POST");
    } finally {
        refreshing = false;
        refreshButton.disabled = false;
    }
}
let polling = false;
async function pollMarket() {
    if (document.visibilityState !== "visible" || refreshing || polling) return;
    polling = true;
    try {
        await requestMarket("GET");
    } finally {
        polling = false;
    }
}
refreshButton.onclick = refreshMarket;
pollMarket();
setInterval(pollMarket, 4000);
document.addEventListener("visibilitychange", pollMarket);
setInterval(() => { if (started && document.visibilityState === "visible") refreshMarket(); }, 125000);
