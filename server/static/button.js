// 第3周：按键事件面板 —— 板上按键 → 实时出现 → 点"回应/取消" →
// 指令通道下发 notify → 设备播放物理反馈。
(function () {
  'use strict';
  const D = window.DASH;
  if (!D) { console.warn('button.js: window.DASH 不可用，按键面板降级为只读'); }
  const apiFn = (D && D.api) || (p => p);
  const ctlHeaders = () =>
    (D && D.ctlHeaders) ? D.ctlHeaders() : { 'Content-Type': 'application/json' };
  const ctlToken = () => (D ? D.ctlToken : null);
  const setCtlToken = t => { if (D) D.setCtlToken(t); };

  const POLL_MS = 2000;
  const STATE_TEXT = { received:'待回应', acked:'已回应', cancelled:'已取消' };
  const STATE_CLS = { received:'b-pending', acked:'b-done', cancelled:'b-cancelled' };

  let busyId = null;

  function randToken() {
    return 'btn-' + Date.now().toString(36) + '-' +
           Math.random().toString(36).slice(2, 10);
  }

  async function ctlPost(path, body) {
    const fn = () => fetch(apiFn(path), { method:'POST',
      headers: Object.assign({ 'Content-Type':'application/json' },
        ctlToken() ? { 'X-Control-Token':ctlToken() } : {}),
      body: JSON.stringify(body) });
    let r = await fn();
    if (r.status === 401) {
      const t = window.prompt('回应按键需要 CONTROL_TOKEN：');
      if (!t) throw new Error('未提供令牌');
      setCtlToken(t);
      r = await fn();
    }
    return r;
  }

  async function respond(eventId, decision) {
    if (busyId) return;
    busyId = eventId;
    const token = randToken();
    try {
      await ctlPost('/api/v1/button/' + eventId + '/respond', { decision, token });
    } catch (e) {
      alert('回应失败：' + (e && e.message || e));
    } finally { busyId = null; }
  }

  async function refresh() {
    try {
      const [er, sr] = await Promise.all([
        fetch(apiFn('/api/v1/button?limit=20'), { cache:'no-store' }),
        fetch(apiFn('/api/v1/button/stats'), { cache:'no-store' }),
      ]);
      const events = (await er.json()).events || [];
      const stats  = (await sr.json()).stats || {};

      const tbody = document.getElementById('btn_tbody');
      if (!tbody) return;
      tbody.innerHTML = '';

      for (const e of events) {
        const tr = document.createElement('tr');

        const tdSeq = document.createElement('td');
        tdSeq.className = 'l'; tdSeq.textContent = 'seq ' + e.press_seq;
        tr.appendChild(tdSeq);

        const tdMac = document.createElement('td');
        tdMac.className = 'l'; tdMac.textContent = (e.device_mac || '').slice(-9);
        tr.appendChild(tdMac);

        const tdSt  = document.createElement('td');
        tdSt.className = 'l';
        const badge = document.createElement('span');
        badge.className = 'badge ' + (STATE_CLS[e.state] || '');
        badge.textContent = STATE_TEXT[e.state] || e.state;
        tdSt.appendChild(badge);
        tr.appendChild(tdSt);

        const tdAct = document.createElement('td');
        if (e.state === 'received') {
          const bAck = document.createElement('button');
          bAck.className = 'btn mini'; bAck.textContent = '回应';
          bAck.onclick = () => respond(e.id, 'ack');
          tdAct.appendChild(bAck);
          const bCan = document.createElement('button');
          bCan.className = 'btn mini halt'; bCan.textContent = '取消';
          bCan.onclick = () => respond(e.id, 'cancel');
          tdAct.appendChild(bCan);
        } else {
          tdAct.textContent = e.decision || '—';
        }
        tr.appendChild(tdAct);

        tbody.appendChild(tr);
      }

      const statsEl = document.getElementById('btn_stats');
      if (statsEl) statsEl.textContent =
        '按键事件：' + (stats.total || 0) + ' 条（待回应 ' + (stats.received || 0)
        + ' / 已回应 ' + (stats.acked || 0) + ' / 已取消 ' + (stats.cancelled || 0) + '）';
    } catch (e) { /* 轮询失败不打断其它 */ }
  }

  refresh();
  setInterval(refresh, POLL_MS);
})();