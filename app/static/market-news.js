"use strict";

window.marketNews = (() => {
    const eventList = document.getElementById("market-events");
    const eventNote = document.getElementById("market-events-note");
    const newsList = document.getElementById("newslist");
    const date = new Intl.DateTimeFormat("ko-KR", {
        timeZone: "Asia/Seoul", month: "short", day: "numeric",
        weekday: "short", hour: "2-digit", minute: "2-digit", hourCycle: "h23",
    });

    function element(tag, text, className) {
        const node = document.createElement(tag);
        node.textContent = text;
        if (className) node.className = className;
        return node;
    }

    function link(url, label) {
        const node = element("a", label);
        node.href = url;
        node.target = "_blank";
        node.rel = "noopener noreferrer";
        return node;
    }

    async function loadEvents() {
        try {
            const response = await fetch("/api/market-events", {cache: "no-store"});
            if (!response.ok) throw Error();
            const events = await response.json();
            eventNote.textContent = events.length ? "한국시간 · 공식 발표 일정" : "등록된 예정 일정이 없습니다.";
            eventList.replaceChildren(...events.map(event => {
                const status = event.upcoming ? "예정" : "예정 시각 경과";
                const row = document.createElement("li");
                row.append(element("small", `${date.format(new Date(event.at))} · ${status}`),
                    element("h3", event.title), element("p", event.summary), link(event.url, event.source));
                return row;
            }));
        } catch {
            eventNote.textContent = "주요 일정을 불러오지 못했습니다.";
        }
    }

    function render(items, {canAnalyze, analyze}) {
        const rows = items.map(item => ({item, analysis: JSON.parse(item.analysis)}));
        const official = rows.filter(({item, analysis}) => item.source || analysis.important);
        const other = [...official.slice(12), ...rows.filter(row => !official.includes(row))];
        newsList.replaceChildren();
        if (!official.length) newsList.append(element("p", "수집된 주요 뉴스가 없습니다.", "muted"));
        for (const row of official.slice(0, 12)) newsList.append(article(row, canAnalyze, analyze));
        if (other.length) {
            const details = document.createElement("details");
            details.append(element("summary", "이전·기타 뉴스"));
            for (const row of other) details.append(article(row, canAnalyze, analyze));
            newsList.append(details);
        }
    }

    function article({item, analysis}, canAnalyze, analyze) {
        const card = document.createElement("article");
        card.append(element("h3", item.title));
        const published = item.published_at ? date.format(new Date(item.published_at)) : "발행 시각 미상";
        const source = item.source ? new URL(item.source).hostname.replace(/^www\./, "") : "직접 등록";
        card.append(element("small", `${source} · ${published}`));
        if (item.feed_summary) {
            card.append(element("p", `출처 제공 요약 · ${item.feed_summary}`));
        } else if (analysis.summary) {
            card.append(element("p", `AI 제목 요약 · ${analysis.summary}`));
        } else {
            card.append(element("p", "출처가 제공한 요약이 없습니다.", "muted"));
        }
        if (analysis.method === "openai") {
            const details = document.createElement("details");
            details.append(element("summary", "제목 분석 근거"),
                element("p", `영향 ${analysis.impact} · 중요도 ${analysis.importance} · 불확실성 ${analysis.uncertainty}`));
            card.append(details);
        }
        if (/^https?:\/\//i.test(item.url || "")) card.append(link(item.url, "원문 보기"));
        if (canAnalyze) {
            const button = element("button", "AI 제목 분석", "outlined");
            button.type = "button";
            const message = element("p", "");
            message.setAttribute("role", "status");
            button.onclick = async () => {
                button.disabled = true;
                try { await analyze(item.id); }
                catch (error) { message.textContent = error.message; }
                finally { button.disabled = false; }
            };
            card.append(button, message);
        }
        return card;
    }

    loadEvents();
    return {render};
})();
