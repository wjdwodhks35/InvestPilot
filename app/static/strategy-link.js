"use strict";

// Strategy link on the rebalancing page: it only rewrites targets; orders still need approval below.
(() => {
    const $ = id => document.getElementById(id);
    const form = $("rb-link-form");
    const stamp = new Intl.DateTimeFormat("ko-KR", {timeZone: "Asia/Seoul", month: "numeric", day: "numeric", hour: "2-digit", minute: "2-digit"});
    const el = (tag, text, cls) => { const n = document.createElement(tag); if (text != null) n.textContent = text; if (cls) n.className = cls; return n; };
    let polling = null;
    let wasRunning = false;
    let filled = false;

    function say(text) { const box = $("rb-message"); if (box) box.textContent = text || ""; }

    async function call(url, method = "GET", body) {
        const response = await fetch(url, {method, headers: body ? {"Content-Type": "application/json"} : {},
            body: body ? JSON.stringify(body) : undefined});
        const data = await response.json().catch(() => ({}));
        if (!response.ok) {
            const detail = typeof data.detail === "string" ? data.detail
                : Array.isArray(data.detail) ? data.detail.map(d => d.msg?.replace(/^Value error, /, "")).join(" ") : null;
            throw Error(detail || "요청을 처리하지 못했습니다.");
        }
        return data;
    }

    function render(data) {
        const link = data.link;
        const select = $("rb-link-strategy");
        if (!select.options.length)
            for (const [key, name] of Object.entries(link.catalog)) { const o = el("option", name); o.value = key; select.append(o); }
        if (!filled) {   // keep what the person is editing
            form.strategy.value = link.strategy;
            form.sleeve_pct.value = link.sleeve_pct;
            form.enabled.checked = link.enabled;
            filled = true;
        }
        const chip = $("rb-link-chip");
        chip.dataset.on = String(link.enabled);
        chip.textContent = link.enabled ? `연동 중 · 계좌의 ${link.sleeve_pct}%` : "꺼짐";
        const box = $("rb-link-status");
        box.replaceChildren();
        const job = data.job;
        if (job.running) box.append(el("p", `진행 중: ${job.message || "신호 계산"}`));
        else if (job.error) box.append(el("p", `실패: ${job.error}`));
        if (link.error) box.append(el("p", link.error));
        if (link.enabled || link.targets.length) {
            box.append(el("h3", `${link.strategy_name} 목표 (계좌 대비)`));
            const list = el("ul");
            for (const t of link.targets) list.append(el("li", `${t.name} (${t.symbol}) ${t.pct}%`));
            if (!link.targets.length) list.append(el("li", "아직 신호를 받지 않았습니다."));
            box.append(list);
            if (link.crash) {
                const n = link.crash.numbers || {};
                box.append(el("p", link.crash.escaped
                    ? `급락 대피 중 (${stamp.format(new Date(link.crash.since))}부터): ${link.crash.reason}`
                    : `급락 규칙: 정상${link.crash.checked && n.close ? ` · 마지막 점검 ${link.crash.checked}, 코스피 5거래일 ${(n.drop_5d * 100).toFixed(1)}%` : ""}`));
            }
            const notes = [];
            if (link.signal) notes.push(`${link.signal.month} 신호 (${stamp.format(new Date(link.signal.computed_at))} 계산)`);
            if (link.applied_at) notes.push(`목표 반영 ${stamp.format(new Date(link.applied_at))}`);
            notes.push(data.telegram ? "변경 시 텔레그램 알림" : "텔레그램 미연결: 설정 화면에서 연결하면 변경 알림을 받습니다");
            box.append(el("p", notes.join(" · "), "muted"));
            if (link.events.length) {
                const events = el("ul", null, "rb-runs");
                for (const e of link.events) {
                    const li = el("li"); li.append(el("strong", `${stamp.format(new Date(e.at))} · ${e.reason}`));
                    events.append(li);
                }
                box.append(events);
            }
        }
        box.hidden = !box.children.length;
        $("rb-link-check").disabled = job.running || !link.enabled;
        if (wasRunning && !job.running) {
            say(job.error ? `전략 연동: ${job.error}` : "전략 목표를 반영했습니다. 아래에서 계좌를 조회해 계획을 만들고 승인하세요.");
            document.dispatchEvent(new CustomEvent("rebalance:reload"));
        }
        wasRunning = job.running;
        if (job.running && !polling) polling = setInterval(() => load().catch(e => say(e.message)), 2500);
        if (!job.running && polling) { clearInterval(polling); polling = null; }
    }

    async function load() { render(await call("/api/strategy-link")); }

    form.addEventListener("submit", async event => {
        event.preventDefault();
        const button = event.submitter;
        if (form.enabled.checked && !window.confirm("리밸런싱 목표 비중을 전략 목표로 바꿉니다. 주문은 보내지 않으며, 자동 주문 위임은 다시 승인해야 합니다. 계속할까요?")) return;
        button.disabled = true;
        try {
            render(await call("/api/strategy-link", "PUT", {enabled: form.enabled.checked, strategy: form.strategy.value,
                sleeve_pct: Number(form.sleeve_pct.value)}));
            say(form.enabled.checked ? "전략 연동을 켰습니다. 신호를 계산해 목표에 반영하는 중입니다." : "전략 연동을 껐습니다. 지금 목표 비중은 그대로 둡니다.");
        } catch (error) { say(error.message); } finally { button.disabled = false; }
    });
    $("rb-link-check").addEventListener("click", async event => {
        event.currentTarget.disabled = true;
        try { render(await call("/api/strategy-link/check", "POST")); } catch (error) { say(error.message); }
    });
    load().catch(error => say(error.message));
})();
