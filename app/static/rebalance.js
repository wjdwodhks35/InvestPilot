"use strict";

// Rebalancing page. Building a plan only reads the account; orders are sent only from
// the confirm dialog, for the orders ticked on this page.
(() => {
    const $ = id => document.getElementById(id);
    const message = $("rb-message");
    const form = $("rb-settings");
    const rows = $("rb-target-rows");
    const template = $("rb-order-item");
    const dialog = $("rb-dialog");
    const won = new Intl.NumberFormat("ko-KR", {maximumFractionDigits: 0});
    const usd = new Intl.NumberFormat("en-US", {minimumFractionDigits: 2, maximumFractionDigits: 4});
    const clock = new Intl.DateTimeFormat("ko-KR", {timeZone: "Asia/Seoul", hour: "2-digit", minute: "2-digit", second: "2-digit"});
    const OPEN = new Set(["PENDING", "PARTIAL_FILLED", "PENDING_CANCEL", "PENDING_REPLACE"]);
    const PICKABLE = new Set(["planned", "unknown", "waiting_cash"]);
    let plan = null;
    let names = {};
    const symbolLabel = symbol => names[symbol] ? `${names[symbol]} (${symbol})` : symbol;
    let busy = false;

    const money = (value, currency) => value == null ? "확인 필요"
        : currency === "USD" ? `$${usd.format(Number(value))}` : `${won.format(Number(value))}원`;
    const pct = value => value == null ? "확인 필요" : `${Number(value).toFixed(2)}%`;
    const signed = value => value == null ? "" : `${value > 0 ? "+" : ""}${Number(value).toFixed(2)}%p`;
    const side = s => s === "SELL" ? "매도" : "매수";
    const el = (tag, text, cls) => { const n = document.createElement(tag); if (text != null) n.textContent = text; if (cls) n.className = cls; return n; };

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

    // ---------------------------------------------------------------- targets
    function addRow(symbol = "", weight = "") {
        const tr = document.createElement("tr");
        const code = el("input"); code.name = "symbol"; code.value = symbol; code.maxLength = 12;
        code.setAttribute("aria-label", "종목 코드"); code.autocapitalize = "characters"; code.placeholder = "005930 또는 AAPL";
        const pctInput = el("input"); pctInput.name = "weight"; pctInput.type = "number"; pctInput.min = "0"; pctInput.max = "100"; pctInput.step = "any"; pctInput.inputMode = "decimal";
        pctInput.value = weight; pctInput.setAttribute("aria-label", "목표 비중 (%)");
        const remove = el("button", "삭제", "outlined"); remove.type = "button";
        remove.addEventListener("click", () => { tr.remove(); updateCash(); });
        const cells = [code, pctInput, remove].map(child => { const td = el("td"); td.append(child); return td; });
        const hint = el("small", names[symbol] || "", "rb-name"); hint.dataset.for = "symbol";
        cells[0].append(hint);
        code.addEventListener("input", () => { hint.textContent = names[code.value.trim().toUpperCase()] || ""; });
        tr.append(...cells);
        rows.append(tr);
        return code;
    }

    function readTargets() {
        const targets = {};
        for (const tr of rows.querySelectorAll("tr")) {
            const symbol = tr.querySelector("[name=symbol]").value.trim().toUpperCase();
            const weight = tr.querySelector("[name=weight]").valueAsNumber;
            if (!symbol && Number.isNaN(weight)) continue;
            if (!symbol || Number.isNaN(weight)) throw Error("종목 코드와 목표 비중을 모두 입력하세요.");
            targets[symbol] = weight;
        }
        return targets;
    }

    function updateCash() {
        let total = 0;
        for (const input of rows.querySelectorAll("[name=weight]")) total += input.valueAsNumber || 0;
        $("rb-cash-target").textContent = total > 100 ? `합계 ${total.toFixed(1)}% — 100%를 넘습니다`
            : `현금 목표 ${(100 - total).toFixed(1)}%`;
    }

    function fillSettings(settings) {
        rows.replaceChildren();
        for (const [symbol, weight] of Object.entries(settings.targets)) addRow(symbol, weight);
        if (!rows.children.length) addRow();
        form.elements.band_pct.value = settings.band_pct;
        form.elements.max_plan_krw.value = settings.max_plan_krw;
        form.elements.kr_sell_tax_pct.value = settings.kr_sell_tax_pct;
        form.elements.keep_untargeted.checked = !!settings.keep_untargeted;
        updateCash();
    }

    rows.addEventListener("input", updateCash);
    $("rb-add").addEventListener("click", () => addRow().focus());
    form.addEventListener("submit", async event => {
        event.preventDefault();
        try {
            const saved = await call("/api/rebalance/settings", "PUT", {
                targets: readTargets(), band_pct: form.elements.band_pct.valueAsNumber,
                max_plan_krw: form.elements.max_plan_krw.valueAsNumber,
                keep_untargeted: form.elements.keep_untargeted.checked,
                kr_sell_tax_pct: form.elements.kr_sell_tax_pct.valueAsNumber,
            });
            fillSettings(saved);
            say("목표를 저장했습니다. 계좌를 조회해 새 계획을 만드세요.");
        } catch (error) { say(error.message); }
    });

    // ---------------------------------------------------------------- protected symbols
    // Chosen from the account's holdings (by name); a protected symbol no longer held stays listed.
    let protectedSymbols = [];
    let held = [];
    function renderProtected(symbols) {
        if (symbols) protectedSymbols = symbols;
        const box = $("rb-protected");
        const choices = [...held];
        for (const symbol of protectedSymbols) {
            if (!choices.some(h => h.symbol === symbol)) choices.push({symbol, name: names[symbol] || symbol, gone: true});
        }
        if (!choices.length) { box.replaceChildren(el("p", "보유 종목을 불러오지 못했습니다. 아래 버튼으로 다시 불러오세요.", "muted")); return; }
        box.replaceChildren(...choices.map(h => {
            const label = el("label"); const check = el("input");
            check.type = "checkbox"; check.name = "protected"; check.value = h.symbol;
            check.checked = protectedSymbols.includes(h.symbol);
            check.addEventListener("change", () => saveProtected());
            label.append(check, `${h.name} (${h.symbol})${h.gone ? " · 보유 안 함" : ""}`);
            return label;
        }));
    }
    async function loadHeld(quiet = true) {
        try {
            held = (await call("/api/rebalance/holdings")).holdings;
            for (const h of held) names[h.symbol] = h.name;
            if (!quiet) say("보유 종목을 불러왔습니다.");
        } catch (error) { if (!quiet) say(error.message); }
        renderProtected();
    }
    async function saveProtected() {
        const symbols = [...$("rb-protected").querySelectorAll("input[name=protected]:checked")].map(b => b.value);
        try {
            const saved = await call("/api/rebalance/protected", "PUT", {symbols});
            protectedSymbols = saved.protected;
            say(`보호 종목을 저장했습니다${symbols.length ? ": " + symbols.map(symbolLabel).join(", ") : " (없음)"}. 계획을 새로 만드세요.`);
            load(true);
        } catch (error) { say(error.message); renderProtected(); }
    }
    $("rb-protected-load").addEventListener("click", () => loadHeld(false));

    // ---------------------------------------------------------------- plan view
    function renderPlan(next) {
        plan = next;
        $("rb-compare").hidden = !plan;
        $("rb-orders-section").hidden = !plan;
        if (!plan) return;
        const created = new Date(plan.created_at);
        $("rb-totals").textContent = `총자산 ${money(plan.total_krw, "KRW")} · 예수금 ${money(plan.cash.KRW, "KRW")}, ${money(plan.cash.USD, "USD")}`
            + ` · 현금 비중 ${pct(plan.cash_pct)} (목표 ${pct(plan.cash_target_pct)})`
            + (plan.fx ? ` · 환율 ${won.format(Number(plan.fx.rate))}원/USD` : "") + ` · ${clock.format(created)} 조회`;
        $("rb-warnings").replaceChildren(...plan.warnings.map(text => el("li", text)));

        $("rb-positions").replaceChildren(...plan.positions.map(p => {
            const tr = document.createElement("tr");
            const name = el("td"); name.append(el("strong", p.name), el("br"), el("small", `${p.symbol} · ${p.quantity}주`));
            const value = el("td", money(p.value, p.currency));
            if (p.currency === "USD") value.append(el("br"), el("small", money(p.value_krw, "KRW")));
            const reason = el("td", null, "rb-reason");
            const badge = el("span", p.action, "rb-action"); badge.dataset.action = p.action;
            reason.append(badge, " ", el("span", p.reason));
            if (p.note) reason.append(el("small", p.note));
            const cells = [name, value, el("td", pct(p.current_pct)), el("td", pct(p.target_pct)), el("td", signed(p.diff_pct)), reason];
            ["종목", "평가금액", "현재", "목표", "차이", "판단과 이유"].forEach((label, i) => { cells[i].dataset.label = label; });
            tr.append(...cells);
            return tr;
        }));
        $("rb-open-orders").textContent = plan.open_orders.length
            ? "미체결 주문: " + plan.open_orders.map(o => `${o.symbol} ${side(o.side)} ${o.quantity}주(${o.status})`).join(", ")
            : "미체결 주문 없음";

        const pending = plan.orders.some(o => o.status === "planned");
        $("rb-expiry").textContent = pending ? `이 계획은 ${clock.format(new Date(plan.expires_at))}까지 승인할 수 있습니다.` : "";
        $("rb-no-orders").hidden = plan.orders.length > 0;
        $("rb-orders").replaceChildren(...plan.orders.map(renderOrder));
        renderSummary();
        renderBalance($("rb-after"), "실행 후 예상 (계획 수량이 모두 체결될 때)", plan.after);
        $("rb-approve").hidden = !plan.orders.some(o => PICKABLE.has(o.status));
        $("rb-refresh").hidden = !plan.orders.some(o => o.order_id);
        $("rb-result").hidden = !plan.result;
        if (plan.result) {
            renderBalance($("rb-result"), "실제 체결 기준 잔고", plan.result);
            const check = plan.result.mismatches.length
                ? "토스 보유 수량과 다름: " + plan.result.mismatches.map(m => `${m.symbol} 계산 ${m.expected}주 / 토스 ${m.reported}주`).join(", ")
                : "토스 보유 수량과 일치합니다.";
            $("rb-result").append(el("p", check, "muted"));
        }
    }

    // One block with every symbol: "종목명: 기존 수량 → 변경 후 수량". Follows the ticked orders
    // and edited quantities; after sending, the real fills replace the plan.
    function renderSummary() {
        const box = $("rb-summary");
        if (!plan) { box.replaceChildren(); return; }
        const result = plan.result ? new Map(plan.result.positions.map(p => [p.symbol, p])) : null;
        const change = new Map();
        if (!result) {
            for (const li of $("rb-orders").children) {
                const order = plan.orders.find(o => o.id === li.dataset.id);
                const box = li.querySelector('[data-o="pick"]');
                const counted = order.status === "planned" ? box.checked
                    : order.sent_state !== "not_sent";
                const qty = order.status === "planned" ? li.querySelector('[data-o="qty"]').valueAsNumber
                    : Number(order.approved_quantity || 0);
                if (!counted || !(qty > 0)) continue;
                change.set(order.symbol, (change.get(order.symbol) || 0) + (order.side === "SELL" ? -qty : qty));
            }
        }
        const items = plan.positions.map(p => {
            const before = Number(p.quantity);
            const after = result ? Number(result.get(p.symbol)?.quantity ?? before) : before + (change.get(p.symbol) || 0);
            const diff = after - before;
            const li = el("li");
            li.dataset.change = diff ? (diff > 0 ? "up" : "down") : "none";
            li.append(el("strong", `${p.name}: `), `${fmtQty(before)}주 → ${fmtQty(after)}주`,
                diff ? ` (${diff > 0 ? "매수" : "매도"} ${fmtQty(Math.abs(diff))}주)` : " (변동 없음)");
            return li;
        });
        const cash = plan.result ? plan.result.cash : plan.after.cash;
        const cashLine = el("li");
        cashLine.append(el("strong", "현금: "), `${money(plan.cash.KRW, "KRW")} → ${money(cash.KRW, "KRW")}`
            + (Number(plan.cash.USD) || Number(cash.USD) ? `, ${money(plan.cash.USD, "USD")} → ${money(cash.USD, "USD")}` : "")
            + (result ? "" : " (모든 주문이 계획대로 체결될 때)"));
        const list = el("ul"); list.append(...items, cashLine);
        box.replaceChildren(el("h3", result ? "리밸런싱 결과 (실제 체결 기준)" : "리밸런싱 내용 한눈에 보기"), list);
    }
    const fmtQty = n => Number.isInteger(n) ? won.format(n) : String(Number(n.toFixed(6)));

    function renderOrder(order) {
        const node = template.content.firstElementChild.cloneNode(true);
        const part = name => node.querySelector(`[data-o="${name}"]`);
        node.dataset.side = order.side;
        node.dataset.id = order.id;
        const pickable = PICKABLE.has(order.status);
        part("pick").checked = order.status === "planned";
        part("pick").disabled = !pickable;
        part("pick").setAttribute("aria-label", `${order.name} ${side(order.side)} 주문 선택`);
        part("title").textContent = `${side(order.side)} · ${order.name} (${order.symbol}${order.market === "US" ? " · 미국" : ""})`;
        part("state").textContent = order.state;
        part("detail").textContent = `${order.quantity}주 × 지정가 ${money(order.price, order.currency)} = ${money(order.amount, order.currency)}`
            + ` · 예상 수수료 ${money(order.commission, order.currency)}`
            + (order.side === "SELL" && order.market === "KR" ? ` · 거래세 ${money(order.tax, order.currency)}` : "");
        part("reason").textContent = order.reason;
        if (order.filled_quantity != null) {
            part("fill").textContent = `체결 ${order.filled_quantity}주`
                + (order.average_price ? ` · 평균 ${money(order.average_price, order.currency)}` : "")
                + (order.filled_commission ? ` · 수수료 ${money(order.filled_commission, order.currency)}` : "")
                + (order.filled_tax && Number(order.filled_tax) ? ` · 세금 ${money(order.filled_tax, order.currency)}` : "");
        }
        part("error").textContent = order.error || "";
        const qty = part("qty");
        qty.value = order.approved_quantity && order.status === "unknown" ? order.approved_quantity : order.quantity;
        qty.max = order.quantity;
        qty.readOnly = order.status === "unknown";
        part("qty-field").hidden = !pickable;
        part("pick").addEventListener("change", renderSummary);
        qty.addEventListener("input", renderSummary);
        const cancel = part("cancel");
        cancel.hidden = !(order.order_id && (!order.broker_status || OPEN.has(order.broker_status)));
        cancel.addEventListener("click", () => act(`/api/rebalance/${plan.id}/orders/${order.id}/cancel`, "취소를 요청하고 상태를 다시 조회했습니다.",
            `${order.name} ${side(order.side)} 주문을 취소할까요?`));
        return node;
    }

    function renderBalance(box, title, balance) {
        const table = el("table");
        const head = el("thead"); const hr = el("tr");
        for (const label of ["종목", "수량", "비중", "목표"]) { const th = el("th", label); th.scope = "col"; hr.append(th); }
        head.append(hr);
        const body = el("tbody");
        for (const p of balance.positions) {
            const tr = el("tr");
            tr.append(el("td", p.name), el("td", `${p.quantity}주`), el("td", pct(p.pct)), el("td", p.target_pct == null ? "유지" : pct(p.target_pct)));
            body.append(tr);
        }
        table.append(head, body);
        const wrap = el("div", null, "table-wrap"); wrap.append(table);
        box.replaceChildren(el("h3", title), el("p", `잔여 현금 ${money(balance.cash.KRW, "KRW")}, ${money(balance.cash.USD, "USD")} · 현금 비중 ${pct(balance.cash_pct)} · 총자산 ${money(balance.total_krw, "KRW")}`), wrap);
    }

    // ---------------------------------------------------------------- actions
    async function act(url, done, question, body) {
        if (busy || (question && !confirm(question))) return null;
        busy = true;
        try {
            const next = await call(url, "POST", body);
            if (next && next.orders) renderPlan(next);
            say(typeof done === "function" ? done(next) : done);
            await load(true);
            return next;
        } catch (error) {
            say(error.message);
            return null;
        } finally { busy = false; }
    }

    function renderUnresolved(rows) {
        $("rb-unresolved").hidden = !rows.length;
        $("rb-unresolved-list").replaceChildren(...rows.map(o => {
            const li = el("li");
            li.append(el("strong", `${side(o.side)} ${o.name} ${o.approved_quantity || o.quantity}주 × ${money(o.price, o.currency)}`),
                el("br"), el("small", `${o.state}${o.error ? " · " + o.error : ""}`), el("br"));
            const none = el("button", "토스 앱에서 주문 없음 확인", "outlined"); none.type = "button";
            none.addEventListener("click", () => act(`/api/rebalance/${o.plan_id}/orders/${o.id}/resolve`,
                "전송 안 됨으로 처리했습니다.", `토스 앱에서 ${o.name} 주문이 없음을 확인하셨나요?`, {outcome: "not_sent"}));
            const seen = el("button", "토스 앱에서 확인함", "outlined"); seen.type = "button";
            seen.addEventListener("click", () => act(`/api/rebalance/${o.plan_id}/orders/${o.id}/resolve`,
                "확인 처리했습니다. 이 주문은 토스 앱에서 직접 관리하세요.", `토스 앱에서 ${o.name} 주문 상태를 직접 확인하셨나요?`, {outcome: "checked"}));
            li.append(none, " ", seen);
            return li;
        }));
    }
    $("rb-reconcile").addEventListener("click", () => act("/api/rebalance/reconcile", data => data.summary.join(" ")));

    // ---------------------------------------------------------------- automatic mode
    const autoForm = $("rb-auto-form");
    function renderAuto(auto, settings) {
        const chip = $("rb-auto-chip");
        chip.textContent = auto.server_enabled ? `서버 자동 승인 허용 · ${auto.interval_minutes}분마다` : "서버 자동 승인 꺼짐";
        chip.dataset.on = auto.server_enabled;
        const m = auto.mandate;
        $("rb-auto-status").textContent = auto.active ? "자동 주문 위임이 유효합니다."
            : m ? auto.problem : "자동 주문 위임이 없습니다. 수동 승인만 사용합니다.";
        $("rb-auto-mandate").hidden = !m;
        if (m) {
            $("rb-auto-mandate").replaceChildren(el("h3", auto.active ? "현재 위임" : "지난 위임 (무효)"),
                el("p", `${m.follow ? `전략 연동 따라가기 (${m.follow.name || m.follow.strategy}, 계좌의 ${m.follow.sleeve_pct}%) · 허용 종목 = 전략 목표 종목` : `허용 종목 ${m.allowlist.map(symbolLabel).join(", ")}`} · 1회 ${money(m.per_run_krw, "KRW")} · 하루 ${money(m.daily_krw, "KRW")}`
                    + ` · 최소 현금 ${money(m.min_cash_krw, "KRW")}, ${money(m.min_cash_usd, "USD")}`),
                el("p", `${new Date(m.created_at).toLocaleString("ko-KR", {timeZone: "Asia/Seoul"})} 위임 · `
                    + `${new Date(m.expires_at).toLocaleString("ko-KR", {timeZone: "Asia/Seoul"})} 만료`
                    + (m.status === "stopped" ? " · 정지됨" : ""), "muted"));
        }
        $("rb-auto-stop").hidden = !(m && m.status === "active");
        $("rb-auto-confirm").checked = auto.confirm !== false;
        const allow = $("rb-auto-allow");
        const checked = new Set(m && auto.active ? m.allowlist : Object.keys(settings.targets));
        allow.replaceChildren(...Object.keys(settings.targets).map(symbol => {
            const label = el("label"); const box = el("input");
            box.type = "checkbox"; box.name = "allow"; box.value = symbol; box.checked = checked.has(symbol);
            label.append(box, symbolLabel(symbol)); return label;
        }));
        if (!Object.keys(settings.targets).length) allow.append(el("p", "목표 비중을 먼저 저장하세요.", "muted"));
        $("rb-auto-runs").replaceChildren(...auto.runs.map(r => {
            const li = el("li");
            const label = {sent: "주문 전송", halted: "정지", skipped: "건너뜀", nothing: "주문 없음", error: "오류",
                proposed: "텔레그램 승인 요청", waiting: "승인 대기", held: "보류"}[r.outcome] || r.outcome;
            li.append(el("strong", `${new Date(r.at).toLocaleString("ko-KR", {timeZone: "Asia/Seoul"})} · ${label}${r.trigger === "manual" ? " (직접 실행)" : r.trigger === "telegram" ? " (텔레그램 승인)" : ""}`));
            if (r.reason) li.append(el("small", r.reason));
            for (const o of r.sent) li.append(el("small", `${side(o.side)} ${o.name} ${o.quantity}주 · ${o.state}`));
            for (const o of r.skipped) li.append(el("small", `제외: ${side(o.side)} ${o.name} · ${o.reason}`));
            for (const line of r.reconcile || []) li.append(el("small", `대사: ${line}`));
            return li;
        }));
    }
    function followToggle() {
        const follow = autoForm.elements.follow_link.checked;
        $("rb-auto-allow-box").hidden = follow;
        autoForm.elements.days.max = follow ? 365 : 30;
        if (follow && autoForm.elements.days.valueAsNumber <= 30) autoForm.elements.days.value = 365;
        if (!follow && autoForm.elements.days.valueAsNumber > 30) autoForm.elements.days.value = 30;
    }
    autoForm.elements.follow_link.addEventListener("change", followToggle);
    autoForm.addEventListener("submit", async event => {
        event.preventDefault();
        const follow_link = autoForm.elements.follow_link.checked;
        const allowlist = follow_link ? [] : [...autoForm.querySelectorAll("input[name=allow]:checked")].map(b => b.value);
        if (!follow_link && !allowlist.length) { say("자동으로 사고팔 종목을 하나 이상 고르세요."); return; }
        if (!confirm("저장된 목표 비중을 기준으로, 승인 없이 실제 주문을 보내는 자동 주문을 위임합니다. 계속할까요?")) return;
        try {
            await call("/api/rebalance/auto/mandate", "POST", {
                allowlist, follow_link, confirm: autoForm.elements.confirm.checked,
                per_run_krw: autoForm.elements.per_run_krw.valueAsNumber, daily_krw: autoForm.elements.daily_krw.valueAsNumber,
                min_cash_krw: autoForm.elements.min_cash_krw.valueAsNumber, min_cash_usd: autoForm.elements.min_cash_usd.valueAsNumber,
                days: autoForm.elements.days.valueAsNumber,
            });
            autoForm.elements.confirm.checked = false;
            say("자동 주문을 위임했습니다.");
            await load(true);
        } catch (error) { say(error.message); }
    });
    $("rb-auto-confirm").addEventListener("change", async event => {
        const on = event.target.checked;
        if (!on && !confirm("텔레그램 승인 없이, 위임 한도 안에서 바로 주문을 보내도록 바꿀까요?")) { event.target.checked = true; return; }
        try {
            await call("/api/rebalance/auto/confirm", "POST", {telegram: on});
            say(on ? "이제 주문 전에 텔레그램으로 승인을 받습니다." : "텔레그램 승인 없이 위임 한도 안에서 바로 주문합니다.");
        } catch (error) { event.target.checked = !on; say(error.message); }
    });
    $("rb-auto-stop").addEventListener("click", () => act("/api/rebalance/auto/stop", "자동 주문을 정지했습니다.", "자동 주문을 지금 정지할까요?"));
    $("rb-auto-run").addEventListener("click", () => act("/api/rebalance/auto/run",
        r => `자동 실행: ${r.reason || {sent: "주문을 보냈습니다.", nothing: "보낼 주문이 없습니다.", proposed: "텔레그램으로 승인을 요청했습니다."}[r.outcome] || r.outcome}`,
        "위임 조건 안에서 지금 자동 실행할까요? 조건이 맞으면 실제 주문이 나갑니다."));

    $("rb-plan").addEventListener("click", () => act("/api/rebalance/plan", "계좌를 조회해 새 계획을 만들었습니다. 주문은 보내지 않았습니다."));
    $("rb-refresh").addEventListener("click", () => act(`/api/rebalance/${plan.id}/refresh`, "체결 상태와 잔고를 다시 계산했습니다."));

    function picks() {
        const out = [];
        for (const li of $("rb-orders").children) {
            const box = li.querySelector('[data-o="pick"]');
            if (!box.checked || box.disabled) continue;
            const order = plan.orders.find(o => o.id === li.dataset.id);
            const quantity = li.querySelector('[data-o="qty"]').valueAsNumber;
            if (!Number.isInteger(quantity) || quantity < 1 || quantity > order.quantity) throw Error(`${order.name}: 수량은 1~${order.quantity}주로 입력하세요.`);
            out.push({order, quantity});
        }
        if (!out.length) throw Error("승인할 주문을 고르세요.");
        return out;
    }

    $("rb-approve").addEventListener("click", () => {
        let chosen;
        try { chosen = picks(); } catch (error) { say(error.message); return; }
        const rate = plan.fx ? Number(plan.fx.rate) : 0;
        let total = 0;
        $("rb-dialog-list").replaceChildren(...chosen.sort((a, b) => (a.order.side === "SELL" ? 0 : 1) - (b.order.side === "SELL" ? 0 : 1)).map(({order, quantity}) => {
            const amount = Number(order.price) * quantity;
            total += order.currency === "USD" ? amount * rate : amount;
            return el("li", `${side(order.side)} ${order.name} ${quantity}주 × ${money(order.price, order.currency)} = ${money(amount, order.currency)}`);
        }));
        $("rb-dialog-total").textContent = `합계 약 ${money(total, "KRW")} (원화 환산) · 매도 먼저 전송`;
        $("rb-dialog-check").checked = false;
        dialog.returnValue = "";
        dialog.showModal();
        dialog.onclose = async () => {
            if (dialog.returnValue !== "send") return;
            await act(`/api/rebalance/${plan.id}/approve`, "승인한 주문을 처리했습니다. 각 주문 상태를 확인하세요.", null, {
                confirm: true, orders: chosen.map(({order, quantity}) => ({id: order.id, quantity})),
            });
        };
    });
    $("rb-dialog-form").addEventListener("submit", event => {
        if (event.submitter?.value === "send" && !$("rb-dialog-check").checked) event.preventDefault();
    });

    async function load(quiet = false) {
        try {
            const state = await call("/api/rebalance");
            const server = $("rb-server"), account = $("rb-account");
            server.textContent = state.server_enabled ? "서버 실주문 허용" : "서버 실주문 꺼짐";
            server.dataset.on = state.server_enabled;
            account.textContent = state.account_enabled ? "계정 승인 모드 켜짐" : "계정 승인 모드 꺼짐 (실시간 판단 화면에서 설정)";
            account.dataset.on = state.account_enabled;
            names = {...names, ...state.names};
            if (!quiet) fillSettings(state.settings);
            renderProtected(state.settings.protected);
            renderPlan(state.plan);
            renderUnresolved(state.unresolved);
            renderAuto(state.auto, state.settings);
        } catch (error) { say(error.message); }
    }
    load().then(() => {
        // Opened from the dashboard setup steps: scroll again once the async sections have their height.
        const target = location.hash && document.getElementById(location.hash.slice(1));
        if (target) setTimeout(() => target.scrollIntoView({block: "start"}), 300);
        loadHeld();
    });
    document.addEventListener("rebalance:reload", () => load());   // strategy link rewrote the targets
})();
