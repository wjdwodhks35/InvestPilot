"use strict";

// Target allocation and paper trading. Nothing on this page sends an order:
// "apply" only copies targets into the rebalancing settings, and paper runs fill a virtual account.
(() => {
    const $ = id => document.getElementById(id);
    const message = $("al-message");
    const won = new Intl.NumberFormat("ko-KR", {maximumFractionDigits: 0});
    const stamp = new Intl.DateTimeFormat("ko-KR", {timeZone: "Asia/Seoul", month: "numeric", day: "numeric", hour: "2-digit", minute: "2-digit"});
    const el = (tag, text, cls) => { const n = document.createElement(tag); if (text != null) n.textContent = text; if (cls) n.className = cls; return n; };
    const krw = value => value == null ? "확인 필요" : `${won.format(Number(value))}원`;
    const signedPct = value => value == null ? "확인 필요" : `${Number(value) > 0 ? "+" : ""}${Number(value).toFixed(2)}%`;
    const side = s => s === "SELL" ? "매도" : "매수";
    let meta = null;
    let busy = false;

    function say(text) { message.textContent = text || ""; }

    async function call(url, method = "GET", body) {
        const response = await fetch(url, {
            method, headers: body ? {"Content-Type": "application/json"} : {}, body: body ? JSON.stringify(body) : undefined,
        });
        const data = await response.json().catch(() => ({}));
        if (!response.ok) {
            const detail = typeof data.detail === "string" ? data.detail
                : Array.isArray(data.detail) ? data.detail.map(d => d.msg?.replace(/^Value error, /, "")).join(" ") : null;
            throw Error(detail || "요청을 처리하지 못했습니다.");
        }
        return data;
    }

    async function guarded(button, work) {
        if (busy) return;
        busy = true;
        if (button) button.disabled = true;
        try { await work(); } catch (error) { say(error.message); } finally { busy = false; if (button) button.disabled = false; }
    }

    // ---------------------------------------------------------------- survey
    function renderQuestions(answers) {
        const box = $("al-questions");
        box.replaceChildren();
        for (const q of meta.questions) {
            const set = el("fieldset", null, "al-question");
            set.append(el("legend", q.text));
            const options = el("div", null, "al-options");
            q.options.forEach((text, index) => {
                const label = el("label");
                const input = el("input"); input.type = "radio"; input.name = q.key; input.value = index; input.required = true;
                if (answers && answers[q.key] === index) input.checked = true;
                label.append(input, document.createTextNode(text));
                options.append(label);
            });
            set.append(options);
            box.append(set);
        }
    }

    function readAnswers() {
        const data = new FormData($("al-survey"));
        return Object.fromEntries(meta.questions.map(q => [q.key, Number(data.get(q.key))]));
    }

    let surveyed = null;   // {profile, answers} from the last recommendation

    $("al-survey").addEventListener("submit", event => {
        event.preventDefault();
        guarded(event.submitter, async () => {
            const answers = readAnswers();
            const rec = await call("/api/allocation/recommend", "POST", answers);
            surveyed = {profile: rec.profile, answers};
            const box = $("al-recommendation");
            box.replaceChildren(el("h3", `추천: ${rec.name} (점수 ${rec.score}/20)`), el("p", rec.summary));
            for (const reason of rec.reasons) box.append(el("p", reason, "muted"));
            box.append(el("p", rec.sleeves.map(s => `${s.name} ${s.weight}%`).join(" · ")));
            box.append(el("p", "아래 목표 자산 배분에 채워 넣었습니다. 확인하고 저장하세요.", "muted"));
            box.hidden = false;
            renderSleeves(rec.sleeves);
            say("");
            $("al-mix-title").scrollIntoView({behavior: "smooth", block: "start"});
        });
    });

    // ---------------------------------------------------------------- allocation editor
    function symbolRow(list, holding = {symbol: "", name: ""}) {
        const row = el("div", null, "al-symbol");
        const code = el("input"); code.name = "symbol"; code.value = holding.symbol; code.maxLength = 12; code.required = true;
        code.placeholder = "069500 또는 VOO"; code.setAttribute("aria-label", "종목 코드"); code.autocapitalize = "characters";
        const name = el("input"); name.name = "name"; name.value = holding.name || ""; name.maxLength = 40;
        name.placeholder = "이름 (선택)"; name.setAttribute("aria-label", "종목 이름");
        const remove = el("button", "삭제", "outlined"); remove.type = "button";
        remove.addEventListener("click", () => row.remove());
        row.append(code, name, remove);
        list.append(row);
        return code;
    }

    function renderSleeves(sleeves) {
        const box = $("al-sleeves");
        box.replaceChildren();
        const byKey = Object.fromEntries((sleeves || []).map(s => [s.key, s]));
        for (const [key, name] of Object.entries(meta.classes)) {
            const sleeve = byKey[key] || {key, weight: 0, symbols: meta.defaults[key] || []};
            const card = el("div", null, "al-sleeve"); card.dataset.key = key;
            const head = el("div", null, "al-sleeve-head");
            const label = el("label", "목표 비중 (%)");
            const weight = el("input"); weight.name = "weight"; weight.type = "number"; weight.min = "0"; weight.max = "100"; weight.step = "any"; weight.inputMode = "decimal";
            weight.value = sleeve.weight; weight.required = true; weight.setAttribute("aria-label", `${name} 목표 비중 (%)`);
            weight.addEventListener("input", updateTotal);
            label.append(weight);
            head.append(el("h3", name), label);
            card.append(head);
            if (key !== "cash") {
                const list = el("div", null, "al-symbol-list");
                for (const holding of sleeve.symbols) symbolRow(list, holding);
                const add = el("button", "종목 추가", "outlined"); add.type = "button";
                add.addEventListener("click", () => symbolRow(list).focus());
                card.append(list, add);
            } else {
                card.append(el("p", "예수금으로 남겨 둡니다.", "muted"));
            }
            box.append(card);
        }
        updateTotal();
    }

    function readAllocation() {
        const form = $("al-form");
        const sleeves = [...form.querySelectorAll(".al-sleeve")].map(card => ({
            key: card.dataset.key,
            weight: Number(card.querySelector("[name=weight]").value || 0),
            symbols: [...card.querySelectorAll(".al-symbol")].map(row => ({
                symbol: row.querySelector("[name=symbol]").value.trim().toUpperCase(),
                name: row.querySelector("[name=name]").value.trim(),
            })).filter(h => h.symbol),
        }));
        return {
            profile: surveyed?.profile ?? meta.allocation?.profile ?? null,
            answers: surveyed?.answers ?? meta.allocation?.answers ?? null,
            sleeves,
            drift_band_pct: Number(form.drift_band_pct.value),
            review_months: Number(form.review_months.value),
        };
    }

    function updateTotal() {
        const total = [...document.querySelectorAll(".al-sleeve [name=weight]")].reduce((sum, i) => sum + Number(i.value || 0), 0);
        const out = $("al-total");
        out.textContent = `합계 ${Number(total.toFixed(2))}%` + (Math.abs(total - 100) > 0.01 ? " (100%로 맞춰 주세요)" : "");
        out.dataset.ok = String(Math.abs(total - 100) <= 0.01);
    }

    function renderTargets(targets) {
        const box = $("al-targets");
        if (!targets) { box.hidden = true; return; }
        const entries = Object.entries(targets);
        const cash = 100 - entries.reduce((sum, [, v]) => sum + v, 0);
        box.replaceChildren(el("h3", "종목별 목표 비중 (리밸런싱에 쓰이는 값)"),
            el("p", entries.map(([s, v]) => `${s} ${v}%`).concat(`현금 ${Number(cash.toFixed(2))}%`).join(" · ")));
        box.hidden = false;
    }

    function renderApplied(applied, appliedAt) {
        const chip = $("al-applied");
        chip.dataset.on = String(!!applied);
        chip.textContent = meta.allocation == null ? "" : applied ? "실계좌 목표에 적용됨" : appliedAt ? "실계좌 목표와 다름" : "실계좌 미적용";
    }

    $("al-form").addEventListener("submit", event => {
        event.preventDefault();
        guarded(event.submitter, async () => {
            const saved = await call("/api/allocation", "PUT", readAllocation());
            meta.allocation = saved.allocation;
            renderTargets(saved.targets);
            const state = await call("/api/allocation");
            renderApplied(state.applied, state.applied_at);
            say("목표 자산 배분을 저장했습니다. 모의투자는 이 배분을 따릅니다. 실계좌에는 아직 적용하지 않았습니다.");
        });
    });

    $("al-apply").addEventListener("click", event => guarded(event.currentTarget, async () => {
        if (!meta.allocation) throw Error("먼저 배분을 저장하세요.");
        const ok = window.confirm("저장된 배분을 실계좌 리밸런싱 목표 비중으로 바꿉니다. 주문은 보내지 않지만, 자동 주문 위임은 다시 승인해야 하고 전략 연동이 켜져 있으면 꺼집니다. 적용할까요?");
        if (!ok) return;
        const applied = await call("/api/allocation/apply", "POST");
        const state = await call("/api/allocation");
        renderApplied(state.applied, state.applied_at);
        say("리밸런싱 목표 비중에 적용했습니다. 주문은 리밸런싱 화면에서 계획을 만들고 승인해야 나갑니다."
            + (applied.link_disabled ? " 전략 연동은 껐습니다." : ""));
    }));

    // ---------------------------------------------------------------- drift
    function driftView(result) {
        const box = el("div");
        const due = el("div", result.due ? "리밸런싱 필요" : `목표 범위 안 (±${result.band_pct}%p)`, "al-due");
        due.dataset.due = String(result.due);
        if (result.reasons.length) {
            const list = el("ul");
            for (const reason of result.reasons) list.append(el("li", reason));
            due.append(list);
        }
        box.append(due);
        const wrap = el("div", null, "table-wrap");
        const table = el("table");
        table.append(el("caption", "자산군별 현재 비중과 목표", "sr-only"));
        const head = el("thead"); const hr = el("tr");
        for (const h of ["자산군", "현재", "목표", "차이"]) { const th = el("th", h); th.scope = "col"; hr.append(th); }
        head.append(hr);
        const body = el("tbody");
        for (const row of result.classes) {
            const tr = el("tr"); tr.dataset.over = String(row.over);
            tr.append(el("td", row.name), el("td", `${Number(row.current_pct).toFixed(1)}%`),
                el("td", `${Number(row.target_pct).toFixed(1)}%`), el("td", `${Number(row.diff_pct) > 0 ? "+" : ""}${Number(row.diff_pct).toFixed(1)}%p`));
            body.append(tr);
        }
        table.append(head, body);
        wrap.append(table);
        box.append(wrap);
        if (result.review_due) box.append(el("p", `다음 정기 점검: ${result.review_due}`, "muted"));
        return box;
    }

    $("al-check").addEventListener("click", event => guarded(event.currentTarget, async () => {
        const result = await call("/api/allocation/check", "POST");
        const box = $("al-check-result");
        box.replaceChildren(el("p", `계좌 평가금액 ${krw(result.total_krw)}`), driftView(result));
        box.hidden = false;
        say("");
    }));

    // ---------------------------------------------------------------- paper
    function chart(history, startNav, benchStart) {
        const svg = $("al-chart");
        svg.querySelectorAll(":not(title)").forEach(n => n.remove());
        const ns = "http://www.w3.org/2000/svg";
        const series = [
            history.map(h => (Number(h.nav) / Number(startNav) - 1) * 100),
            benchStart ? history.map(h => h.benchmark ? (Number(h.benchmark) / Number(benchStart) - 1) * 100 : null) : [],
        ];
        const values = series.flat().filter(v => v != null).concat(0);
        let lo = Math.min(...values), hi = Math.max(...values);
        if (hi - lo < 1) { hi += .5; lo -= .5; }
        const x = i => history.length < 2 ? 300 : 40 + i * 540 / (history.length - 1);
        const y = v => 160 - (v - lo) / (hi - lo) * 140;
        const line = (attrs) => { const n = document.createElementNS(ns, "line"); for (const [k, v] of Object.entries(attrs)) n.setAttribute(k, v); svg.append(n); };
        line({x1: 40, x2: 580, y1: y(0), y2: y(0), stroke: "#bdbdbd", "stroke-width": 1});
        for (const [v, anchor] of [[hi, 24], [lo, 164]]) {
            const t = document.createElementNS(ns, "text"); t.setAttribute("x", 4); t.setAttribute("y", anchor);
            t.setAttribute("font-size", 11); t.setAttribute("fill", "#525252"); t.textContent = `${v.toFixed(1)}%`; svg.append(t);
        }
        series.forEach((points, index) => {
            const pts = points.map((v, i) => v == null ? null : `${x(i)},${y(v)}`).filter(Boolean);
            if (!pts.length) return;
            const path = document.createElementNS(ns, pts.length > 1 ? "polyline" : "circle");
            if (pts.length > 1) { path.setAttribute("points", pts.join(" ")); path.setAttribute("fill", "none"); }
            else { const [cx, cy] = pts[0].split(","); path.setAttribute("cx", cx); path.setAttribute("cy", cy); path.setAttribute("r", 3); }
            path.setAttribute("stroke", index ? "#777" : "#202020");
            path.setAttribute("stroke-width", index ? 2 : 3);
            if (index) path.setAttribute("stroke-dasharray", "6 4");
            svg.append(path);
        });
    }

    function renderPaper(data) {
        const paper = data.paper;
        $("al-interval").textContent = data.interval_minutes;
        const chip = $("al-paper-chip");
        $("al-paper-empty").hidden = !!paper;
        $("al-paper").hidden = !paper;
        $("al-start-box").open = !paper;
        $("al-start-summary").textContent = paper ? "모의 계좌 새로 시작 (기록 초기화)" : "모의투자 시작";
        if (!paper) { chip.textContent = ""; return; }
        chip.dataset.on = String(paper.auto && data.server_enabled);
        chip.textContent = !data.server_enabled ? "서버에서 모의 자동 실행 꺼짐" : paper.auto ? "자동 실행 켜짐" : "수동 실행";
        const perf = paper.performance;
        const tiles = perf ? [
            ["평가금액", krw(perf.nav)], ["누적 수익률", signedPct(perf.return_pct)],
            ["비교 지수", signedPct(perf.benchmark_return_pct)], ["지수 대비", perf.excess_pct == null ? "확인 필요" : `${Number(perf.excess_pct) > 0 ? "+" : ""}${Number(perf.excess_pct).toFixed(2)}%p`],
            ["최대 낙폭", signedPct(perf.max_drawdown_pct)], ["체결 / 비용", `${perf.trades}건 / ${krw(perf.cost_krw)}`],
        ] : [["시작 금액", krw(paper.start.KRW)], ["상태", "첫 실행 전"]];
        $("al-perf").replaceChildren(...tiles.map(([label, value]) => { const d = el("div"); d.append(el("span", label), el("strong", value)); return d; }));
        $("al-chart").closest("figure").hidden = !(perf && paper.history.length);
        if (perf && paper.history.length) chart(paper.history, paper.start_nav, paper.benchmark_start);
        $("al-paper-drift").replaceChildren(...(paper.drift ? [driftView(paper.drift)] : []));
        const body = $("al-holdings");
        body.replaceChildren();
        for (const [symbol, held] of Object.entries(paper.holdings)) {
            const tr = el("tr");
            const money = v => held.currency === "USD" ? `$${Number(v).toFixed(2)}` : krw(v);
            tr.append(el("td", `${held.name} (${symbol})`), el("td", held.quantity), el("td", money(held.avg_price)), el("td", money(held.last_price)));
            body.append(tr);
        }
        if (!body.children.length) { const tr = el("tr"); const td = el("td", "보유 종목이 없습니다."); td.colSpan = 4; tr.append(td); body.append(tr); }
        $("al-cash").textContent = `현금 ${krw(paper.cash.KRW)}${Number(paper.cash.USD) ? ` · $${Number(paper.cash.USD).toFixed(2)}` : ""} · 비교 지수 ${paper.benchmark} · 시작 ${stamp.format(new Date(paper.started_at))}`
            + (paper.last_rebalanced_at ? ` · 마지막 모의 리밸런싱 ${stamp.format(new Date(paper.last_rebalanced_at))}` : "");
        const form = $("al-options");
        form.auto.checked = paper.auto;
        form.use_limits.checked = !!paper.limits;
        if (paper.limits) for (const [k, v] of Object.entries(paper.limits)) form[k].value = v;
        toggleLimits();
        const outcome = {filled: "체결", nothing: "주문 없음", skipped: "건너뜀"};
        $("al-runs").replaceChildren(...paper.runs.map(run => {
            const li = el("li");
            li.append(el("strong", `${stamp.format(new Date(run.at))} · ${outcome[run.outcome] || run.outcome}${run.trigger === "schedule" ? " (자동)" : ""}${run.review ? " · 정기 점검" : ""}`));
            if (run.trades.length) li.append(el("small", run.trades.map(t => `${t.name} ${side(t.side)} ${t.quantity}주 @ ${won.format(Number(t.price))}`).join(", ")));
            if (run.reason) li.append(el("small", run.reason));
            for (const s of run.skipped || []) li.append(el("small", `${s.name} ${side(s.side)}: ${s.reason}`));
            return li;
        }));
        $("al-trades").replaceChildren(...paper.trades.map(t => el("li",
            `${stamp.format(new Date(t.at))} ${t.name} ${side(t.side)} ${t.quantity}주 @ ${t.currency === "USD" ? "$" + t.price : won.format(Number(t.price)) + "원"} · 수수료 ${t.commission} · 세금 ${t.tax}`)));
    }

    function toggleLimits() {
        const form = $("al-options");
        for (const input of $("al-limits").querySelectorAll("input")) { input.disabled = !form.use_limits.checked; input.required = form.use_limits.checked; }
    }
    $("al-options").use_limits.addEventListener("change", toggleLimits);

    $("al-options").addEventListener("submit", event => {
        event.preventDefault();
        guarded(event.submitter, async () => {
            const form = event.currentTarget;
            const limits = form.use_limits.checked ? {
                per_run_krw: Number(form.per_run_krw.value), daily_krw: Number(form.daily_krw.value),
                min_cash_krw: Number(form.min_cash_krw.value), min_cash_usd: Number(form.min_cash_usd.value),
            } : null;
            renderPaper(await call("/api/paper/options", "PUT", {auto: form.auto.checked, limits}));
            say("모의투자 설정을 저장했습니다.");
        });
    });

    $("al-start").addEventListener("submit", event => {
        event.preventDefault();
        guarded(event.submitter, async () => {
            const form = event.currentTarget;
            if (!$("al-paper").hidden && !window.confirm("지금까지의 모의투자 기록을 지우고 새로 시작할까요?")) return;
            renderPaper(await call("/api/paper/start", "POST", {
                start_krw: Number(form.start_krw.value), start_usd: Number(form.start_usd.value), benchmark: form.benchmark.value.trim().toUpperCase(),
            }));
            say("모의 계좌를 시작했습니다. 모의 리밸런싱 실행을 누르면 목표 배분대로 가상 매수합니다.");
        });
    });

    $("al-paper-run").addEventListener("click", event => guarded(event.currentTarget, async () => {
        const data = await call("/api/paper/run", "POST");
        renderPaper(data);
        const run = data.run;
        say(run.outcome === "filled" ? `모의 체결 ${run.trades.length}건을 기록했습니다.` : run.reason || "주문할 것이 없습니다.");
    }));

    $("al-paper-refresh").addEventListener("click", event => guarded(event.currentTarget, async () => {
        renderPaper(await call("/api/paper/refresh", "POST"));
        say("현재가로 평가금액을 갱신했습니다.");
    }));

    // ---------------------------------------------------------------- start
    (async () => {
        try {
            meta = await call("/api/allocation");
            renderQuestions(meta.allocation?.answers);
            renderSleeves(meta.allocation?.sleeves);
            if (meta.allocation) {
                $("al-form").drift_band_pct.value = meta.allocation.drift_band_pct;
                $("al-form").review_months.value = meta.allocation.review_months;
            }
            renderTargets(meta.targets);
            renderApplied(meta.applied, meta.applied_at);
            renderPaper(await call("/api/paper"));
        } catch (error) {
            say(error.message);
        }
    })();
})();
