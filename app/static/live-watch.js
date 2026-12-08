"use strict";

const cards = new Map();
const grid = document.getElementById("watch-grid");
const status = document.getElementById("watch-status");
const errorBox = document.getElementById("watch-error");
const labels = {
    buy: "매수 검토",
    reduce: "비중 축소 검토",
    hold: "보유 관찰",
    wait: "관망",
    unavailable: "판단 보류",
};
const time = new Intl.DateTimeFormat("ko-KR", {
    timeZone: "Asia/Seoul", month: "numeric", day: "numeric",
    hour: "2-digit", minute: "2-digit", second: "2-digit",
});
const won = price => Number(price).toLocaleString("ko-KR") + "원";

function makeCard(item) {
    const node = document.getElementById("watch-card").content.firstElementChild.cloneNode(true);
    const field = name => node.querySelector(`[data-field="${name}"]`);
    const form = node.querySelector("form");
    field("name").textContent = item.name;
    field("symbol").textContent = item.symbol;
    form.elements.entry.value = item.rule.entry ?? "";
    form.elements.exit.value = item.rule.exit ?? "";
    form.elements.held.checked = item.rule.held;
    form.addEventListener("submit", async event => {
        event.preventDefault();
        const button = form.querySelector("button");
        button.disabled = true;
        try {
            const response = await fetch(`/api/live-watch/${item.symbol}`, {
                method: "PUT",
                headers: {"Content-Type": "application/json"},
                body: JSON.stringify({
                    entry: form.elements.entry.value ? form.elements.entry.valueAsNumber : null,
                    exit: form.elements.exit.value ? form.elements.exit.valueAsNumber : null,
                    held: form.elements.held.checked,
                }),
            });
            if (!response.ok) {
                throw Error(response.status === 422
                    ? "확인 가격을 검토하세요. 축소 확인 가격은 매수 확인 가격보다 낮아야 합니다."
                    : "기준을 저장하지 못했습니다. 연결 및 로그인을 확인하세요.");
            }
            field("message").textContent = "기준을 저장했습니다. 다음 완료 봉부터 다시 확인합니다.";
            field("action").textContent = labels.wait;
            field("action").dataset.action = "wait";
            field("reason").textContent = "새 기준으로 완료 봉을 수집합니다.";
            field("bar").textContent = "";
        } catch (error) {
            field("message").textContent = error.message;
        } finally {
            button.disabled = false;
        }
    });
    grid.append(node);
    return field;
}

function render(item) {
    if (!cards.has(item.symbol)) cards.set(item.symbol, makeCard(item));
    const field = cards.get(item.symbol);
    const {signal} = item;
    field("price").textContent = item.price == null ? "시세 대기" : won(item.price);
    field("time").textContent = item.at
        ? `${item.fresh ? "" : "이전 체결 · "}${time.format(new Date(item.at))}`
        : "최근 체결 없음";
    if (field("action").textContent !== labels[signal.action]) {
        field("action").textContent = labels[signal.action];
    }
    field("action").dataset.action = signal.action;
    field("reason").textContent = signal.reason;
    field("bar").textContent = signal.at
        ? `${time.format(new Date(signal.at))} 봉 마감 · ${won(signal.price)}`
        : "";
    const history = item.history.slice(0, 8).map(row => {
        const li = document.createElement("li");
        li.textContent = `${time.format(new Date(row.at))} · ${labels[row.action]} · ${won(row.price)}`;
        return li;
    });
    if (!history.length) {
        const li = document.createElement("li");
        li.textContent = "아직 기록이 없습니다.";
        history.push(li);
    }
    field("history").replaceChildren(...history);
}

async function refresh() {
    try {
        const response = await fetch("/api/live-watch", {cache: "no-store"});
        if (!response.ok) throw Error("시세 상태를 조회하지 못했습니다. 로그인 및 연결 상태를 확인하세요.");
        const {connection, items} = await response.json();
        const message = connection.connected ? "토스 실시간 연결됨"
            : connection.stream_enabled && connection.configured ? "토스 실시간 연결 대기 중"
                : "토스 실시간 시세 설정 필요";
        if (status.textContent !== message) status.textContent = message;
        errorBox.textContent = "";
        items.forEach(render);
    } catch (error) {
        errorBox.textContent = error.message;
        status.textContent = "연결 확인 필요";
        for (const field of cards.values()) {
            field("action").textContent = labels.unavailable;
            field("action").dataset.action = "unavailable";
            field("reason").textContent = "시세 상태를 다시 확인할 때까지 판단을 보류합니다.";
            field("bar").textContent = "";
            field("time").textContent = "갱신 대기";
        }
    } finally {
        setTimeout(refresh, 4000);
    }
}

refresh();
