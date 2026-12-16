"use strict";

window.marketNews = (() => {
    const eventList = document.getElementById("market-events");
    const eventNote = document.getElementById("market-events-note");
    const newsList = document.getElementById("newslist");
    const date = new Intl.DateTimeFormat("ko-KR", {
        timeZone: "Asia/Seoul", month: "short", day: "numeric",
        weekday: "short", hour: "2-digit", minute: "2-digit", hourCycle: "h23",
    });

    const calendar = document.getElementById("market-calendar");
    const monthLabel = document.getElementById("market-month");
    const monthDays = document.getElementById("market-month-days");
    const monthPrevious = document.getElementById("market-month-prev");
    const monthNext = document.getElementById("market-month-next");
    const monthAll = document.getElementById("market-month-all");
    const eventLabel = document.getElementById("market-events-label");
    const koreaDate = new Intl.DateTimeFormat("sv-SE", {
        timeZone: "Asia/Seoul", year: "numeric", month: "2-digit", day: "2-digit",
    });
    const today = koreaDate.format(new Date());
    const months = month => {
        const [year, number] = month.split("-").map(Number);
        return year * 12 + number - 1;
    };
    const initialMonth = months(today.slice(0, 7));
    let shownMonth = initialMonth;
    let lastMonth = initialMonth;
    let selectedDay = null;
    const eventsByDay = new Map();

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

    function showEvents() {
        const visible = selectedDay
            ? eventsByDay.get(selectedDay) ?? []
            : [...eventsByDay].filter(([day]) => months(day.slice(0, 7)) === shownMonth).flatMap(([, events]) => events);
        eventLabel.textContent = selectedDay
            ? `${Number(selectedDay.slice(5, 7))}월 ${Number(selectedDay.slice(8))}일 일정` : "이번 달 일정";
        monthAll.hidden = !selectedDay;
        for (const button of monthDays.querySelectorAll("button")) {
            button.setAttribute("aria-pressed", button.dataset.day === selectedDay);
        }
        eventList.replaceChildren(...visible.map(event => {
            const status = event.upcoming ? "예정" : "예정 시각 경과";
            const row = document.createElement("li");
            row.append(element("small", `${date.format(new Date(event.at))} · ${status}`),
                element("h3", event.title), element("p", event.summary), link(event.url, event.source));
            return row;
        }));
        if (!visible.length) eventList.append(element("li", "등록된 일정이 없습니다.", "muted"));
    }

    function renderMonth() {
        const year = Math.floor(shownMonth / 12);
        const month = shownMonth % 12;
        monthLabel.textContent = `${year}년 ${month + 1}월`;
        monthPrevious.disabled = shownMonth <= initialMonth;
        monthNext.disabled = shownMonth >= lastMonth;
        const firstWeekday = new Date(Date.UTC(year, month, 1)).getUTCDay();
        const days = new Date(Date.UTC(year, month + 1, 0)).getUTCDate();
        monthDays.replaceChildren();
        for (let start = 1 - firstWeekday; start <= days; start += 7) {
            const row = document.createElement("tr");
            for (let offset = 0; offset < 7; offset++) {
                const day = start + offset;
                const cell = document.createElement("td");
                if (day >= 1 && day <= days) {
                    const key = new Date(Date.UTC(year, month, day)).toISOString().slice(0, 10);
                    const count = eventsByDay.get(key)?.length ?? 0;
                    if (count) {
                        const button = element("button", String(day), "market-event-day");
                        button.type = "button";
                        button.dataset.day = key;
                        button.setAttribute("aria-label", `${month + 1}월 ${day}일 일정 ${count}건`);
                        button.onclick = () => {
                            selectedDay = key;
                            showEvents();
                        };
                        cell.append(button);
                    } else {
                        cell.textContent = day;
                    }
                    if (key === today) {
                        cell.classList.add("market-today");
                        cell.setAttribute("aria-current", "date");
                    }
                }
                row.append(cell);
            }
            monthDays.append(row);
        }
        showEvents();
    }

    function stepMonth(step) {
        shownMonth += step;
        selectedDay = null;
        renderMonth();
    }
    monthPrevious.onclick = () => stepMonth(-1);
    monthNext.onclick = () => stepMonth(1);
    monthAll.onclick = () => {
        selectedDay = null;
        showEvents();
    };

    async function loadEvents() {
        try {
            const response = await fetch("/api/market-events", {cache: "no-store"});
            if (!response.ok) throw Error();
            const events = await response.json();
            for (const event of events) {
                const day = koreaDate.format(new Date(event.at));
                if (!eventsByDay.has(day)) eventsByDay.set(day, []);
                eventsByDay.get(day).push(event);
                lastMonth = Math.max(lastMonth, months(day.slice(0, 7)));
            }
            eventNote.textContent = "한국시간 · 테두리로 표시된 날짜를 누르면 해당 일정이 열립니다.";
            calendar.hidden = false;
            renderMonth();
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
            card.append(element("p", `출처 요약·발췌 · ${item.feed_summary}`));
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
