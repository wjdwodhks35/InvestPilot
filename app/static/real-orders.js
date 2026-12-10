"use strict";

(() => {
    const section = document.getElementById("real-orders");
    const state = document.getElementById("real-orders-state");
    const message = document.getElementById("real-orders-message");
    const proposals = document.getElementById("real-orders-proposals");
    const history = document.getElementById("real-orders-history");
    const form = document.getElementById("real-orders-settings");
    const won = new Intl.NumberFormat("ko-KR", {style: "currency", currency: "KRW"});
    const clock = new Intl.DateTimeFormat("ko-KR", {timeZone: "Asia/Seoul", month: "numeric", day: "numeric", hour: "2-digit", minute: "2-digit"});
    const statusText = {
        proposed: "승인 대기", dismissed: "거절함", expired: "만료", submitting: "전송 중",
        sent: "토스 접수", refused: "토스 거절", unknown: "응답 확인 필요",
    };
    const brokerText = {
        PENDING: "체결 대기", PARTIAL_FILLED: "부분 체결", FILLED: "체결 완료", CANCELED: "취소됨",
        REJECTED: "거부됨", PENDING_CANCEL: "취소 대기", PENDING_REPLACE: "정정 대기", REPLACED: "정정됨",
    };
    const open = new Set(["PENDING", "PARTIAL_FILLED", "PENDING_CANCEL", "PENDING_REPLACE"]);
    const nodes = new Map();
    let refresh = () => {};
    let formDirty = false;

    form.addEventListener("input", () => { formDirty = true; });
    form.addEventListener("submit", async event => {
        event.preventDefault();
        const body = {
            enabled: form.elements.enabled.checked,
            per_order_krw: form.elements.per_order_krw.valueAsNumber,
            daily_buy_krw: form.elements.daily_buy_krw.valueAsNumber,
        };
        if (body.enabled && !confirm("이 계정에서 실주문 승인 모드를 켭니다. 승인한 주문은 실제 토스 계좌로 전송됩니다. 계속할까요?")) return;
        await call("/api/real-orders/settings", "PUT", body, "설정을 저장했습니다.");
        formDirty = false;
    });

    async function call(url, method, body, done) {
        try {
            const response = await fetch(url, {
                method, headers: {"Content-Type": "application/json"}, body: JSON.stringify(body ?? {}),
            });
            const data = await response.json().catch(() => ({}));
            if (!response.ok) throw Error(data.detail && typeof data.detail === "string" ? data.detail : "요청을 처리하지 못했습니다.");
            message.textContent = done;
            refresh();
            return data;
        } catch (error) {
            message.textContent = error.message;
            return null;
        }
    }

    function makeNode(order) {
        const node = document.getElementById("real-order-item").content.firstElementChild.cloneNode(true);
        const field = name => node.querySelector(`[data-order="${name}"]`);
        field("quantity").value = order.quantity;
        field("quantity").max = order.quantity;
        field("approve").addEventListener("click", async event => {
            const current = nodes.get(order.id).order;
            const quantity = field("quantity").valueAsNumber;
            if (!Number.isInteger(quantity) || quantity < 1 || quantity > current.quantity) {
                message.textContent = `수량은 1~${current.quantity}주로 입력하세요.`;
                return;
            }
            const side = current.side === "BUY" ? "매수" : "매도";
            const text = `실제 계좌로 주문합니다.\n\n${current.name} (${current.symbol})\n${side} ${quantity}주 · 지정가 ${won.format(current.price)}\n예상 금액 ${won.format(quantity * current.price)}\n\n승인할까요?`;
            if (!confirm(text)) return;
            event.target.disabled = true;
            await call(`/api/real-orders/${current.id}/approve`, "POST", {quantity, confirm: true}, "주문을 처리했습니다. 상태를 확인하세요.");
            event.target.disabled = false;
        });
        field("dismiss").addEventListener("click", () => call(`/api/real-orders/${order.id}/dismiss`, "POST", null, "제안을 거절했습니다."));
        field("refresh").addEventListener("click", () => call(`/api/real-orders/${order.id}/refresh`, "POST", null, "주문 상태를 확인했습니다."));
        field("cancel").addEventListener("click", () => {
            if (confirm("토스에 접수된 주문을 취소할까요?")) call(`/api/real-orders/${order.id}/cancel`, "POST", null, "취소를 요청했습니다.");
        });
        return {node, field};
    }

    function update(entry, order) {
        const {field} = entry;
        entry.order = order;
        const side = order.side === "BUY" ? "매수" : "매도";
        const quantity = order.approved_quantity ?? order.quantity;
        field("title").textContent = `${order.name} · ${side} ${quantity}주`;
        const broker = order.broker_status ? ` · ${brokerText[order.broker_status] ?? order.broker_status}` : "";
        const filled = order.filled_quantity && order.filled_quantity !== "0" ? ` · 체결 ${order.filled_quantity}주` : "";
        field("detail").textContent = `지정가 ${won.format(order.price)} · 금액 ${won.format(quantity * order.price)} · ${statusText[order.status] ?? order.status}${broker}${filled}`;
        field("meta").textContent = order.error || (order.status === "proposed"
            ? `${order.reason} · ${clock.format(new Date(order.expires_at))}까지 승인 가능`
            : `제안 ${clock.format(new Date(order.created_at))}`);
        const pending = order.status === "proposed" || order.status === "unknown";
        field("quantity-field").hidden = order.status !== "proposed";
        field("approve").hidden = !pending;
        field("approve").textContent = order.status === "unknown" ? "같은 주문으로 다시 확인" : "승인하고 주문";
        field("dismiss").hidden = order.status !== "proposed";
        field("refresh").hidden = !order.order_id;
        field("cancel").hidden = !order.order_id || (order.broker_status && !open.has(order.broker_status));
    }

    window.renderRealOrders = (data, reload) => {
        if (!data) return;
        refresh = reload;
        section.hidden = false;
        const on = data.server_enabled && data.settings.enabled;
        state.dataset.on = on;
        state.textContent = !data.server_enabled ? "서버에서 꺼짐" : on ? "켜짐" : "꺼짐";
        if (!formDirty) {
            form.elements.enabled.checked = data.settings.enabled;
            form.elements.enabled.disabled = !data.server_enabled;
            form.elements.per_order_krw.value = data.settings.per_order_krw;
            form.elements.daily_buy_krw.value = data.settings.daily_buy_krw;
        }
        const seen = new Set();
        const cursor = new Map([[proposals, proposals.firstElementChild], [history, history.firstElementChild]]);
        for (const order of data.items) {  // newest first; move nodes only when out of place
            seen.add(order.id);
            if (!nodes.has(order.id)) nodes.set(order.id, makeNode(order));
            const entry = nodes.get(order.id);
            update(entry, order);
            const target = order.status === "proposed" ? proposals : history;
            const sibling = cursor.get(target);
            if (entry.node !== sibling) target.insertBefore(entry.node, sibling);
            cursor.set(target, entry.node.nextElementSibling);
        }
        for (const [id, entry] of nodes) {
            if (!seen.has(id)) { entry.node.remove(); nodes.delete(id); }
        }
        const idle = "승인 대기 중인 주문 제안이 없습니다.";
        if (on && !message.textContent && !proposals.childElementCount) message.textContent = idle;
        else if (message.textContent === idle && (proposals.childElementCount || !on)) message.textContent = "";
    };
})();
