"use strict";

(() => {
    const grid = document.getElementById("holding-signals-grid");
    const status = document.getElementById("holding-signals-status");
    const asOf = document.getElementById("holding-signals-time");
    const basis = document.getElementById("holding-signals-basis");
    const button = document.getElementById("holding-signals-refresh");
    const root = document.getElementById("real-area");
    const date = new Intl.DateTimeFormat("ko-KR", {
        timeZone: "Asia/Seoul", month: "numeric", day: "numeric", hour: "2-digit", minute: "2-digit",
    });
    const currency = {
        KRW: new Intl.NumberFormat("ko-KR", {style: "currency", currency: "KRW"}),
        USD: new Intl.NumberFormat("ko-KR", {style: "currency", currency: "USD"}),
    };
    let pending = false;

    function text(tag, value) {
        const node = document.createElement(tag);
        node.textContent = value;
        return node;
    }

    function renderRow(row) {
        const item = document.createElement("li");
        const money = value => currency[row.currency].format(value);
        const link = text("a", row.name);
        link.href = `/live-watch#watch-${encodeURIComponent(row.symbol)}`;
        const movement = row.change != null;
        const label = movement ? `${row.change > 0 ? "+" : ""}${row.change.toFixed(2)}%` : (row.reached ? "도달" : "근접");
        item.append(link, document.createTextNode(" · "), text("strong", label));
        const time = date.format(new Date(row.quote_at));
        item.append(text("small", `시세 ${money(row.price)} · ${time}`));
        if (!movement) {
            item.append(text("small", `접근 범위 ${money(row.lower)} ~ ${money(row.upper)}`));
            const method = row.basis ? ` · ${row.basis}` : "";
            item.append(text("small", `${row.label} ${money(row.level)}${method}`));
        }
        return item;
    }

    function render(data) {
        grid.hidden = !data.holdings_current || !data.holdings_count;
        const priceMissing = data.holdings_count - data.quote_count;
        const previousCloseMissing = data.quote_count - data.movement_count;
        const missingText = [
            priceMissing > 0 ? `최근 시세 미확인 ${priceMissing}종목` : "",
            previousCloseMissing > 0 ? `등락률 계산 자료 부족 ${previousCloseMissing}종목` : "",
        ].filter(Boolean).join(" · ");
        const message = !data.configured ? "설정에서 토스 계좌를 연결하면 보유 종목 알림을 볼 수 있습니다."
            : !data.holdings_current ? "보유 종목을 확인하지 못했습니다. 잠시 후 다시 갱신해 주세요."
            : !data.holdings_count ? "조회된 보유 종목이 없습니다."
            : !data.quote_count ? "거래 시각이 확인된 최근 시세가 없습니다." : missingText;
        if (status.textContent !== message) status.textContent = message;
        asOf.textContent = !grid.hidden && data.at ? `보유내역 조회 ${date.format(new Date(data.at))} · 한국시간` : "";
        basis.textContent = grid.hidden ? "" :
            `급등락은 시세 거래일의 직전 거래일 종가 대비 ±${data.move_percent}% 이상입니다. 매도·익절선 접근 범위는 ${data.near_percent}%입니다.`;
        for (const section of grid.children) {
            const group = section.dataset.signalGroup;
            const rows = data.groups[group];
            const key = JSON.stringify(rows);
            const list = section.querySelector("ul");
            if (list.dataset.key !== key) {
                list.replaceChildren(...rows.map(renderRow));
                list.dataset.key = key;
            }
            section.querySelector("span").textContent = `${rows.length}종목`;
            const evaluated = ["up", "down"].includes(group) ? data.movement_count : data.review_counts[group];
            const empty = section.querySelector("p");
            empty.hidden = rows.length > 0;
            empty.textContent = evaluated ? "해당 종목 없음" : "판단할 자료가 없습니다.";
        }
    }

    async function load(method) {
        const response = await fetch("/api/dashboard/holding-signals", {method, cache: "no-store"});
        if (!response.ok) throw Error("보유 종목 알림을 조회하지 못했습니다.");
        return response.json();
    }

    async function refresh(manual = false) {
        if (pending || document.hidden || root.hidden) return;
        pending = true;
        button.disabled = true;
        try {
            let data = await load(manual ? "POST" : "GET");
            if (!manual && data.refresh_due) {
                if (grid.hidden) status.textContent = "보유 종목 시세를 갱신하고 있습니다.";
                data = await load("POST");
            }
            render(data);
        } catch (error) {
            grid.hidden = true;
            asOf.textContent = basis.textContent = "";
            status.textContent = error.message;
        } finally {
            button.disabled = false;
            pending = false;
        }
    }

    button.addEventListener("click", () => refresh(true));
    document.addEventListener("visibilitychange", () => refresh());
    refresh();
    setInterval(refresh, 30000);
})();
