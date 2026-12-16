/* Dashboard light for automatic trading: green when every switch and the mandate allow orders.
   Pressing it opens the setup steps in order, each with the button that does or opens that step. */
(() => {
  'use strict';
  const box = document.getElementById('auto-status');
  const panel = document.getElementById('auto-setup');
  if (!box || !panel) return;
  const light = box.querySelector('.auto-status-light');
  const label = box.querySelector('.auto-status-label');
  const detail = box.querySelector('.auto-status-detail');
  const steps = panel.querySelector('.auto-setup-steps');
  const message = panel.querySelector('.auto-setup-message');
  const outcomes = {sent: '주문을 보냈습니다', skipped: '주문하지 않았습니다', halted: '도중에 멈췄습니다', error: '오류가 났습니다', proposed: '텔레그램으로 승인을 요청했습니다', waiting: '텔레그램 승인을 기다리는 중입니다', held: '보류했습니다', nothing: '주문할 것이 없었습니다'};
  const time = value => new Date(value).toLocaleString('ko-KR', {month: 'numeric', day: 'numeric', hour: '2-digit', minute: '2-digit'});
  const node = (tag, cls, text) => { const el = document.createElement(tag); if (cls) el.className = cls; if (text) el.textContent = text; return el; };
  const link = (href, text, external) => { const a = node('a', 'auto-setup-action', text); a.href = href; if (external) { a.target = '_blank'; a.rel = 'noopener'; } return a; };
  let state = null;

  const help = {
    owner: '소유자 계정으로 로그인하면 자동 매매를 설정할 수 있습니다.',
    broker: '설정 화면에서 토스 Open API 키와 계좌를 연결합니다.',
    account: '이 계정에서 실제 주문을 허용합니다. 켜도 위임과 서버 스위치가 없으면 자동 주문은 나가지 않습니다.',
    link: '권장: 전략 신호(매달·급락 대피)가 목표 비중을 알아서 바꾸게 합니다. 위임할 때 "전략 연동 따라가기"를 고르면 손대지 않아도 따라갑니다.',
    mandate: '한도(1회·일일·최소 현금)와 기간을 정해 승인 없이 주문해도 된다고 위임합니다.',
    server_orders: '마지막 단계: Render 대시보드 → 서비스 → Environment에서 INVESTPILOT_REAL_ORDERS 값을 true로 저장합니다. 저장하면 서버가 다시 시작됩니다.',
    server_auto: 'Render 대시보드 → 서비스 → Environment에서 INVESTPILOT_AUTO_REBALANCE 값을 true로 저장합니다. 두 값을 함께 저장하면 재시작이 한 번이면 됩니다.',
  };

  async function turnOnAccount(button) {
    if (!confirm('이 계정에서 실주문 승인 모드를 켭니다. 승인했거나 위임한 주문은 실제 토스 계좌로 전송됩니다. 계속할까요?')) return;
    button.disabled = true;
    try {
      const limits = state.account_limits || {};
      const response = await fetch('/api/real-orders/settings', {
        method: 'PUT', headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({enabled: true, per_order_krw: limits.per_order_krw ?? 300000, daily_buy_krw: limits.daily_buy_krw ?? 1000000}),
      });
      if (!response.ok) throw new Error();
      message.textContent = '계정 실주문 스위치를 켰습니다.';
    } catch {
      message.textContent = '계정 실주문 스위치를 켜지 못했습니다. 다시 시도하세요.';
    }
    button.disabled = false;
    refresh();
  }

  async function copy(text, button) {
    try { await navigator.clipboard.writeText(text); button.textContent = '복사됨'; }
    catch { message.textContent = `${text} 를 직접 입력하세요.`; }
    setTimeout(() => { button.textContent = `${text} 복사`; }, 1500);
  }

  function actions(check) {
    const row = node('div', 'auto-setup-actions');
    if (check.id === 'broker') row.append(link('/settings', '연결 설정 열기'));
    if (check.id === 'account') {
      const button = node('button', 'auto-setup-action', '계정 실주문 켜기'); button.type = 'button';
      button.onclick = () => turnOnAccount(button); row.append(button);
    }
    if (check.id === 'link') row.append(link('/rebalance#strategy-link', '전략 연동 설정하기'));
    if (check.id === 'mandate') row.append(link('/rebalance#rb-auto-title', state.mandate_status === 'active' ? '다시 위임하기' : '위임하러 가기'));
    if (check.id === 'server_orders' || check.id === 'server_auto') {
      const name = check.id === 'server_orders' ? 'INVESTPILOT_REAL_ORDERS' : 'INVESTPILOT_AUTO_REBALANCE';
      const button = node('button', 'auto-setup-action outlined', `${name} 복사`); button.type = 'button';
      button.onclick = () => copy(name, button);
      row.append(link('https://dashboard.render.com/', 'Render 대시보드 열기', true), button);
    }
    return row;
  }

  function renderSteps() {
    steps.replaceChildren();
    const visible = state.checks.filter(c => c.id !== 'owner' || !c.ok);
    const current = visible.find(c => !c.ok && c.required) || visible.find(c => !c.ok);
    visible.forEach((check, index) => {
      const item = node('li', 'auto-setup-step');
      item.dataset.state = check.ok ? 'done' : check === current ? 'current' : check.required ? 'todo' : 'optional';
      const head = node('div', 'auto-setup-head');
      const mark = node('span', 'auto-setup-mark', check.ok ? '✓' : String(index + 1));
      mark.setAttribute('aria-hidden', 'true');
      const badge = check.ok ? '완료' : check === current ? '지금 할 차례' : check.required ? '대기' : '권장';
      head.append(mark, node('strong', '', check.label), node('span', 'auto-setup-badge', badge));
      item.append(head);
      if (!check.ok) {
        const note = check.detail && check.id === 'mandate' ? `${check.detail} ${help.mandate}` : help[check.id];
        const row = actions(check);
        if (check !== current) row.querySelectorAll('.auto-setup-action').forEach(el => el.classList.add('outlined'));
        item.append(node('p', 'auto-setup-help', note), row);
      }
      steps.append(item);
    });
  }

  function render(next) {
    state = next;
    box.dataset.state = state.on ? 'on' : 'off';
    label.textContent = state.on ? '자동 매매 켜짐' : '자동 매매 꺼짐';
    const lines = [];
    if (state.on) {
      lines.push(`${state.follow ? state.follow + ' 전략을 따라 ' : ''}${state.interval_minutes}분마다 점검합니다${state.confirm ? ' · 주문 전 텔레그램 승인' : ''} · 위임 만료 ${new Date(state.expires_at).toLocaleDateString('ko-KR')}`);
      const last = state.last_run;
      // A skip reason describes the state at that run (e.g. a switch that has since been turned on),
      // so label it as past and say when the next check is.
      if (last) {
        const why = last.outcome !== 'sent' && last.reason ? ` (당시 이유: ${last.reason})` : '';
        lines.push(`지난 점검 ${time(last.at)}: ${outcomes[last.outcome] || last.outcome}${why}`);
        const next = new Date(new Date(last.at).getTime() + state.interval_minutes * 60000);
        lines.push(next > new Date() ? `다음 점검 ${time(next)}쯤` : '곧 다음 점검을 합니다.');
      }
      else lines.push('아직 자동 실행 기록이 없습니다.');
    } else {
      const left = state.checks.filter(c => c.required && !c.ok).length;
      lines.push(`${state.reason}`, `남은 단계 ${left}개 · 눌러서 순서대로 설정하기`);
    }
    detail.textContent = lines.join('\n');
    renderSteps();
  }

  async function refresh() {
    try {
      const response = await fetch('/api/rebalance/auto/overview', {cache: 'no-store'});
      if (!response.ok) throw new Error(response.status);
      render(await response.json());
    } catch {
      box.dataset.state = 'unknown';
      label.textContent = '자동 매매 상태 확인 불가';
      detail.textContent = '서버에서 상태를 읽지 못했습니다.';
    }
  }

  box.addEventListener('click', () => {
    const open = panel.hidden;
    panel.hidden = !open;
    box.setAttribute('aria-expanded', String(open));
    if (open) refresh();
  });
  panel.querySelector('.auto-setup-refresh').addEventListener('click', () => { message.textContent = '다시 확인했습니다.'; refresh(); });
  refresh();
  setInterval(refresh, 60_000);
})();
