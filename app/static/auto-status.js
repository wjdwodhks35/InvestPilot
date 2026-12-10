/* Dashboard light for automatic trading: green when every switch and the mandate allow orders. */
(() => {
  'use strict';
  const box = document.getElementById('auto-status');
  if (!box) return;
  const light = box.querySelector('.auto-status-light');
  const label = box.querySelector('.auto-status-label');
  const detail = box.querySelector('.auto-status-detail');
  const outcomes = {sent: '주문 보냄', skipped: '건너뜀', halted: '멈춤', error: '오류'};
  const time = value => new Date(value).toLocaleString('ko-KR', {month: 'numeric', day: 'numeric', hour: '2-digit', minute: '2-digit'});
  function render(state) {
    box.dataset.state = state.on ? 'on' : 'off';
    label.textContent = state.on ? '자동 매매 켜짐' : '자동 매매 꺼짐';
    const lines = [];
    if (state.on) {
      lines.push(`${state.follow ? state.follow + ' 연동 · ' : ''}${state.interval_minutes}분마다 확인 · 위임 만료 ${new Date(state.expires_at).toLocaleDateString('ko-KR')}`);
      const last = state.last_run;
      if (last) lines.push(`최근 실행 ${time(last.at)} ${outcomes[last.outcome] || last.outcome}${last.outcome !== 'sent' && last.reason ? ': ' + last.reason : ''}`);
      else lines.push('아직 자동 실행 기록이 없습니다.');
    } else {
      lines.push(state.reason);
    }
    detail.textContent = lines.join('\n');
    box.title = state.checks.map(c => `${c.ok ? '✓' : '✗'} ${c.label}`).join('\n');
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
  refresh();
  setInterval(refresh, 60_000);
})();
