/* 第13周：运行位置清单与本地/联网能力表（capability.js）
 *
 * 只读轮询 /api/v1/capability，渲染：功能 | 运行位置 | 是否可用 | 说明。
 * 口径（与后端一致）：
 *   - device = 板端；edge = 近端边缘（含本机浏览器与本地规则推理）；
 *   - 本地规则推理明确标"非模型 / 目标设备待补"，不冒充端侧模型；
 *   - 外部服务未配置时如实显示"不可用"，并给出提示而不是假装在线。
 */
(() => {
  const D = window.DASH || null;
  const api = (D && D.api) || (p => p);
  const PANEL = document.getElementById('cap_panel');
  if (!PANEL) return;

  const LOC_TEXT = { device: '板端', edge: '近端边缘', server: '服务器',
                     external: '外部服务' };
  const LOC_CLS = { device: 'b-ntp_fresh', edge: 'b-running', server: 'b-running',
                    external: 'b-pending' };

  function el(tag, cls, text) {
    const e = document.createElement(tag);
    if (cls) e.className = cls;
    if (text !== undefined) e.textContent = text;
    return e;
  }

  async function refresh() {
    try {
      const r = await fetch(api('/api/v1/capability'), { cache: 'no-store' });
      if (!r.ok) throw new Error('HTTP ' + r.status);
      const j = await r.json();
      PANEL.innerHTML = '';

      const box = el('div', 'cap-table');
      for (const m of (j.manifest || [])) {
        const row = el('div', 'cap-row');
        row.id = 'cap_' + m.function;
        row.appendChild(el('span', 'cap-fn', m.function));
        const badge = el('span', 'badge ' + (LOC_CLS[m.location] || ''),
                         LOC_TEXT[m.location] || m.location);
        row.appendChild(badge);
        row.appendChild(el('span', 'cap-avail', m.available ? '可用' : '不可用'));
        let detail = m.detail || '';
        if (m.target_device === 'pending') detail += '（目标设备验收待补）';
        row.appendChild(el('span', 'cap-detail', detail));
        box.appendChild(row);
      }
      PANEL.appendChild(box);

      const answer = el('div', 'src-answer', j.answer || '');
      answer.id = 'cap_answer';
      PANEL.appendChild(answer);

      const perf = j.perf && j.perf.local_infer;
      if (perf && perf.count) {
        PANEL.appendChild(el('div', 'src-answer',
          '本地推理实测：p50 ' + perf.p50_ms + ' ms / p95 ' + perf.p95_ms +
          ' ms（样本 ' + perf.count + '，引擎 ' + (j.vision_engine || '—') + '）'));
      }
    } catch (e) {
      PANEL.textContent = '能力清单加载失败：' + (e && e.message || e);
    }
  }

  const btn = document.getElementById('cap_refresh');
  if (btn) btn.addEventListener('click', refresh);
  refresh();
  setInterval(refresh, 5000);
})();