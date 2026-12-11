"use strict";

// Strategy paper accounts side by side. Every action here fills virtual accounts only.
(() => {
    const $ = id => document.getElementById(id);
    const won = new Intl.NumberFormat("ko-KR", {maximumFractionDigits: 0});
    const stamp = new Intl.DateTimeFormat("ko-KR", {timeZone: "Asia/Seoul", month: "numeric", day: "numeric", hour: "2-digit", minute: "2-digit"});
    const el = (tag, text, cls) => { const n = document.createElement(tag); if (text != null) n.textContent = text; if (cls) n.className = cls; return n; };
    const krw = v => v == null ? "확인 필요" : `${won.format(Number(v))}원`;
    const signed = v => v == null ? "—" : `${Number(v) > 0 ? "+" : ""}${Number(v).toFixed(2)}%`;
    const side = s => s === "SELL" ? "매도" : "매수";
    const STYLE = [
        {stroke: "#202020", width: 3, dash: ""},
        {stroke: "#525252", width: 2.5, dash: "7 4"},
        {stroke: "#7a7a7a", width: 2.5, dash: "2 4"},
        {stroke: "#3d3d3d", width: 2, dash: "12 3 2 3"},
    ];
    const KOSPI_STYLE = {stroke: "#b5b5b5", width: 2, dash: ""};
    let polling = null;
    let lastJob = null;

    function say(text) { const box = $("al-message"); if (box) box.textContent = text || ""; }

    async function call(url, method = "GET", body) {
        const response = await fetch(url, {method, headers: body ? {"Content-Type": "application/json"} : {},
            body: body ? JSON.stringify(body) : undefined});
        const data = await response.json().catch(() => ({}));
        if (!response.ok) throw Error(typeof data.detail === "string" ? data.detail : "요청을 처리하지 못했습니다.");
        return data;
    }

    function chart(accounts) {
        const svg = $("st-chart");
        svg.querySelectorAll(":not(title)").forEach(n => n.remove());
        const ns = "http://www.w3.org/2000/svg";
        const lines = Object.values(accounts).map((a, i) => ({
            name: a.name, style: STYLE[i % STYLE.length],
            points: a.start_nav ? a.history.map(h => [h.date, (Number(h.nav) / Number(a.start_nav) - 1) * 100]) : [],
        }));
        const first = Object.values(accounts).find(a => a.kospi_start);
        if (first) lines.push({name: "코스피", style: KOSPI_STYLE,
            points: first.history.filter(h => h.kospi).map(h => [h.date, (Number(h.kospi) / Number(first.kospi_start) - 1) * 100])});
        const dates = [...new Set(lines.flatMap(l => l.points.map(p => p[0])))].sort();
        const values = lines.flatMap(l => l.points.map(p => p[1])).concat(0);
        let lo = Math.min(...values), hi = Math.max(...values);
        if (hi - lo < 1) { hi += .5; lo -= .5; }
        const x = d => dates.length < 2 ? 320 : 48 + dates.indexOf(d) * 532 / (dates.length - 1);
        const y = v => 180 - (v - lo) / (hi - lo) * 160;
        const add = (name, attrs, text) => { const n = document.createElementNS(ns, name); for (const [k, v] of Object.entries(attrs)) n.setAttribute(k, v); if (text) n.textContent = text; svg.append(n); };
        add("line", {x1: 48, x2: 580, y1: y(0), y2: y(0), stroke: "#d4d4d4", "stroke-width": 1});
        add("text", {x: 4, y: 24, "font-size": 11, fill: "#525252"}, `${hi.toFixed(1)}%`);
        add("text", {x: 4, y: 184, "font-size": 11, fill: "#525252"}, `${lo.toFixed(1)}%`);
        for (const line of lines) {
            if (!line.points.length) continue;
            const pts = line.points.map(([d, v]) => `${x(d)},${y(v)}`);
            if (pts.length === 1) { const [cx, cy] = pts[0].split(","); add("circle", {cx, cy, r: 3.5, fill: line.style.stroke}); continue; }
            add("polyline", {points: pts.join(" "), fill: "none", stroke: line.style.stroke, "stroke-width": line.style.width,
                "stroke-dasharray": line.style.dash, "stroke-linejoin": "round"});
        }
        const legend = $("st-legend");
        legend.replaceChildren();
        for (const line of lines) {
            const key = el("span", null, "st-key"); key.style.color = line.style.stroke;
            if (line.style.dash) key.style.borderTopStyle = line.style.dash.startsWith("2") ? "dotted" : "dashed";
            legend.append(key, document.createTextNode(line.name));
        }
        legend.append(document.createTextNode(" (시작 = 0%)"));
    }

    function detail(key, a, names) {
        const box = el("details", null, "st-detail");
        box.append(el("summary", `${a.name} 자세히`));
        box.append(el("p", a.summary, "muted"));
        if (a.added_at) box.append(el("p", `이 계좌는 ${a.added_at.slice(0, 10)}에 추가되어 그날부터 성과를 셉니다.`, "muted"));
        if (a.error) box.append(el("p", `이번 신호: ${a.error}`));
        if (a.info?.breadth != null) box.append(el("p", `시장 폭(200일선 위 섹터 비율) ${(a.info.breadth * 100).toFixed(0)}%`));
        if (a.crash) box.append(crashView(a.crash));
        if (a.targets) {
            box.append(el("h3", a.crash?.escaped ? "이번 달 목표 비중 (대피 전 기준)" : "이번 달 목표 비중"));
            const list = el("ul");
            for (const [symbol, w] of Object.entries(a.targets).sort((p, q) => q[1] - p[1]))
                list.append(el("li", `${names[symbol] || symbol} (${symbol}) ${(w * 100).toFixed(1)}%`));
            const cash = 1 - Object.values(a.targets).reduce((s, w) => s + w, 0);
            if (cash > 0.001) list.append(el("li", `현금 ${(cash * 100).toFixed(1)}%`));
            box.append(list);
        }
        const holdings = Object.entries(a.holdings);
        box.append(el("h3", "보유 종목"));
        const held = el("ul");
        for (const [symbol, h] of holdings) held.append(el("li", `${h.name} ${h.quantity}주 · 평균 ${won.format(Number(h.avg_price))}원 · 현재 ${won.format(Number(h.last_price))}원`));
        if (!holdings.length) held.append(el("li", "없음"));
        held.append(el("li", `현금 ${krw(a.cash.KRW)}`));
        box.append(held);
        box.append(el("h3", "최근 실행"));
        const runs = el("ul", null, "rb-runs");
        const label = {filled: "체결", nothing: "주문 없음", skipped: "건너뜀"};
        for (const run of a.runs) {
            const li = el("li");
            li.append(el("strong", `${stamp.format(new Date(run.at))} · ${label[run.outcome] || run.outcome}`));
            if (run.trades.length) li.append(el("small", run.trades.map(t => `${t.name} ${side(t.side)} ${t.quantity}주`).join(", ")));
            if (run.reason) li.append(el("small", run.reason));
            runs.append(li);
        }
        box.append(runs);
        return box;
    }

    function crashView(crash) {
        const box = el("div", null, "st-crash-box");
        box.dataset.escaped = String(!!crash.escaped);
        box.append(el("h3", crash.escaped ? "급락 대응: 대피 중" : "급락 대응: 정상"));
        box.append(el("p", "매일 장중에 전날까지의 코스피를 점검합니다. 5거래일 동안 7% 넘게 빠지면 국내 위험자산(섹터 ETF, MSCI선진국)을 국고채로 옮기고, 코스피가 20일선 위로 돌아오면 목표 비중으로 되돌립니다. S&P500 절반은 그대로 둡니다.", "muted"));
        if (crash.escaped && crash.reason) box.append(el("p", `${stamp.format(new Date(crash.since))}: ${crash.reason}`));
        const n = crash.numbers || {};
        if (crash.checked && n.close) box.append(el("p", `마지막 점검 ${crash.checked} · 코스피 ${won.format(n.close)} · 5거래일 ${(n.drop_5d * 100).toFixed(1)}% · 20일선 ${won.format(n.sma20)}`, "muted"));
        else box.append(el("p", "아직 점검 전입니다.", "muted"));
        if (crash.pending) box.append(el("p", "전환 주문은 다음 장중 실행 때 가상 체결합니다."));
        if (crash.error) box.append(el("p", crash.error));
        if (crash.events?.length) {
            const list = el("ul");
            for (const e of crash.events) list.append(el("li", `${stamp.format(new Date(e.at))} ${e.escaped ? "대피" : "복귀"}: ${e.reason}`));
            box.append(list);
        }
        return box;
    }

    function render(data) {
        const state = data.strategies;
        $("st-interval").textContent = data.interval_minutes;
        $("st-empty").hidden = !!state;
        $("st-body").hidden = !state;
        $("st-start-box").open = !state;
        $("st-start-summary").textContent = state ? "전략 모의투자 새로 시작 (기록 초기화)" : "전략 모의투자 시작";
        const job = data.job;
        $("st-job").textContent = job.running ? `진행 중: ${job.message || ""} (신호 계산은 1~2분 걸립니다)` : job.error ? `실패: ${job.error}` : "";
        $("st-run").disabled = $("st-refresh").disabled = job.running;
        const chip = $("st-chip");
        if (!state) { chip.textContent = ""; return; }
        chip.dataset.on = String(state.auto && data.server_enabled);
        chip.textContent = !data.server_enabled ? "서버에서 모의 자동 실행 꺼짐" : state.auto ? "매달 자동" : "수동";
        $("st-auto").checked = state.auto;
        const body = $("st-rows");
        body.replaceChildren();
        for (const a of Object.values(state.accounts)) {
            const p = a.performance;
            const tr = el("tr");
            const name = el("td"); name.append(el("strong", a.name));
            name.append(el("small", a.last_rebalanced_at ? `마지막 리밸런싱 ${stamp.format(new Date(a.last_rebalanced_at))}` : "첫 리밸런싱 전"));
            if (a.crash) {
                const status = el("small", a.crash.escaped ? `급락 대피 중 (${stamp.format(new Date(a.crash.since))}부터)` : "급락 규칙: 정상", "st-crash");
                status.dataset.escaped = String(!!a.crash.escaped);
                name.append(status);
            }
            const cells = [["평가금액", p ? krw(p.nav) : krw(state.start_krw)], ["수익률", signed(p?.return_pct)],
                ["코스피", signed(p?.kospi_return_pct)], ["S&P500", signed(p?.sp500_return_pct)],
                ["최대 낙폭", signed(p?.max_drawdown_pct)], ["체결 / 비용", p ? `${p.trades}건 / ${krw(p.cost_krw)}` : "—"]];
            tr.append(name, ...cells.map(([label, value]) => { const td = el("td", value); td.dataset.label = label; return td; }));
            body.append(tr);
        }
        const hasHistory = Object.values(state.accounts).some(a => a.history.length);
        $("st-chart").closest("figure").hidden = !hasHistory;
        if (hasHistory) chart(state.accounts);
        $("st-signal").textContent = state.signal ? `신호 계산 ${stamp.format(new Date(state.signal.computed_at))} (전날 종가 기준) · 시작 ${stamp.format(new Date(state.started_at))}` : "아직 신호를 계산하지 않았습니다.";
        const names = state.signal?.names || {};
        $("st-details").replaceChildren(...Object.entries(state.accounts).map(([k, a]) => detail(k, a, names)));
    }

    async function refreshView() {
        const data = await call("/api/strategies");
        render(data);
        if (lastJob?.running && !data.job.running) say(data.job.error ? `전략 모의투자: ${data.job.error}` : "전략 모의투자 작업이 끝났습니다.");
        lastJob = data.job;
        if (data.job.running && !polling) polling = setInterval(() => refreshView().catch(e => say(e.message)), 3000);
        if (!data.job.running && polling) { clearInterval(polling); polling = null; }
    }

    async function act(button, work) {
        button.disabled = true;
        try { render(await work()); await refreshView(); } catch (error) { say(error.message); } finally { button.disabled = false; }
    }

    $("st-start").addEventListener("submit", event => {
        event.preventDefault();
        const form = event.currentTarget;
        if (!$("st-body").hidden && !window.confirm("전략 모의투자 기록을 지우고 새로 시작할까요?")) return;
        act(event.submitter, () => call("/api/strategies/start", "POST", {start_krw: Number(form.start_krw.value), auto: form.auto.checked}))
            .then(() => say("전략 모의 계좌를 시작했습니다. 지금 신호 계산하고 리밸런싱을 누르거나, 장중에 자동으로 시작됩니다."));
    });
    $("st-run").addEventListener("click", event => act(event.currentTarget, () => call("/api/strategies/run", "POST")));
    $("st-refresh").addEventListener("click", event => act(event.currentTarget, () => call("/api/strategies/refresh", "POST")));
    $("st-auto").addEventListener("change", event => act(event.currentTarget, () => call("/api/strategies/options", "PUT", {auto: event.currentTarget.checked})));

    refreshView().catch(error => say(error.message));
})();
