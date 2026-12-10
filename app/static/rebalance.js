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
        const pctInput = el("input"); pctInput.name = "weight"; pctInput.type = "number"; pctInput.min = "0"; pctInput.max = "100"; pctInput.step = "0.1";
        pctInput.value = weight; pctInput.setAttribute("aria-label", "목표 비중 (%)");
        const remove = el("button", "삭제", "outlined"); remove.type = "button";
        remove.addEventListener("click", () => { tr.remove(); updateCash(); });
        const cells = [code, pctInput, remove].map(child => { const td = el("td"); td.append(child); return td; });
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
                kr_sell_tax_pct: form.elements.kr_sell_tax_pct.valueAsNumber,
            });
            fillSettings(saved);
            say("목표를 저장했습니다. 계좌를 조회해 새 계획을 만드세요.");
        } catch (error) { say(error.message); }
    });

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
            tr.append(el("td", p.name), el("td", `${p.quantity}주`), el("td", pct(p.pct)), el("td", pct(p.target_pct)));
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
            renderPlan(next);
            say(done);
            return next;
        } catch (error) {
            say(error.message);
            return null;
        } finally { busy = false; }
    }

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

    async function load() {
        try {
            const state = await call("/api/rebalance");
            const server = $("rb-server"), account = $("rb-account");
            server.textContent = state.server_enabled ? "서버 실주문 허용" : "서버 실주문 꺼짐";
            server.dataset.on = state.server_enabled;
            account.textContent = state.account_enabled ? "계정 승인 모드 켜짐" : "계정 승인 모드 꺼짐 (실시간 판단 화면에서 설정)";
            account.dataset.on = state.account_enabled;
            fillSettings(state.settings);
            renderPlan(state.plan);
        } catch (error) { say(error.message); }
    }
    load();
})();
