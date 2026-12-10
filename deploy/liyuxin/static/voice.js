// 第5周：语音助手前端（按键说话 + 语音播报）。
//
// 口径（延续前几周）：
//   - "播报"必须有回执才算数。浏览器真的把音频播完（onended）才 POST 一条播放回执；
//     没播完 / 被自动播放策略拦下，就停在"已合成、未确认播报"，界面如实显示。
//   - 板子没有喇叭，默认落点 pc_browser（就在这台电脑播放）。落点可切 board_speaker。
//     落点只是"谁放"，接口和流程完全一样。
//   - 六个环节全部可观察：录音 -> 识别 -> 任务 -> 合成 -> 播放 -> 回执。
//   - 错误分类只看 error.code，不解析中文。没有麦克风权限时，文字入口（第4周）不受影响。
//
// 录音怎么变成服务端要的 WAV：
//   浏览器 MediaRecorder 一般给 webm/opus，不是 WAV。服务端只收 RIFF/WAVE（魔数校验），
//   所以在浏览器里解码成 PCM、重采样到 16kHz、自己封一个 16bit 单声道 WAV 再上传。
(function () {
  'use strict';
  const D = window.DASH;
  if (!D) { console.error('voice.js 需要 index.html 暴露 window.DASH'); return; }
  const { $, api, el, ctlHeaders, setCtlToken } = D;

  const SAMPLE_RATE = 16000;          // 与服务端 voice.DEFAULT_SAMPLE_RATE 一致
  const MAX_RECORD_MS = 15000;        // 兜底：一直忘了停就自动停，免得录出一条超长音频
  // PC 录音的"设备号"：优先用服务端认识的设备，让语音日志能和真机对上；
  // 一台都没有时用这个占位 MAC（合法格式），它只做标签，不参与任务解析。
  const PLACEHOLDER_MAC = 'FE:ED:FA:CE:00:01';
  const BOOT_ID = 'PCWEB' + Date.now().toString(36).toUpperCase();

  const LEVEL_CLS = { info: 'bad', warn: 'bad', error: 'err' };
  const STATES = ['RECEIVED', 'TRANSCRIBING', 'THINKING', 'SPEAKING', 'DONE', 'FAILED'];

  let info = null;
  let devMac = PLACEHOLDER_MAC;
  let audioSeq = 0;
  let busy = false;
  let recorder = null;
  let recChunks = [];
  let recStream = null;
  let recTimer = null;
  let lastReceiptFor = null;   // 避免同一次往返重复回执

  // ---- 默认层：电脑浏览器自动播报的状态 ----
  // 板子没有喇叭，所以“语音播报”默认落在这台电脑的浏览器（playback_location=pc_browser）。
  // 下面这三个变量只管这一层：开关、在飞标志、“已处理过的 voice_id”。
  let autoPlayOn = false;      // 只有用户点了「启用电脑播报」才为 true
  let autoPlaying = false;     // 正在播一条（不并发）
  const seenVoiceIds = new Set();  // 已处理的 voice_id（含启用时已就绪的旧记录）
  let lastRows = [];               // 最近一次拉到的日志，供“启用”时建基线

  // ---- 令牌：上传走 X-Ingest-Token，其余写操作走 X-Control-Token（同第4周口径）。
  let ingestToken = null;
  try { ingestToken = localStorage.getItem('ingest_token'); } catch (e) {}
  const ingestHeaders = () =>
    Object.assign({}, ingestToken ? { 'X-Ingest-Token': ingestToken } : {});

  async function fetchRetryAuth(path, opts, headerName, storeKey, label) {
    opts = opts || {};
    let r = await fetch(api(path), opts);
    if (r.status === 401) {
      const t = window.prompt('服务端要求 ' + label + '：');
      if (t) {
        if (headerName === 'X-Control-Token') setCtlToken(t);
        else { ingestToken = t; try { localStorage.setItem(storeKey, t); } catch (e) {} }
        opts.headers = Object.assign({}, opts.headers || {}, authHeaders());
        r = await fetch(api(path), opts);
      }
    }
    return r;
  }
  function authHeaders() {
    return Object.assign({}, ctlHeaders(), ingestHeaders());
  }

  // ---------------------------------------------------------------- WAV 编码
  function resample(input, srcRate, dstRate) {
    if (srcRate === dstRate) return input;
    const ratio = srcRate / dstRate;
    const n = Math.max(0, Math.floor(input.length / ratio));
    const out = new Float32Array(n);
    for (let i = 0; i < n; i++) {
      const x = i * ratio, i0 = Math.floor(x), i1 = Math.min(i0 + 1, input.length - 1);
      const f = x - i0;
      out[i] = input[i0] * (1 - f) + input[i1] * f;
    }
    return out;
  }

  function encodeWav(float32, sampleRate) {
    const n = float32.length;
    const dv = new DataView(new ArrayBuffer(44 + n * 2));
    const wstr = (o, s) => { for (let i = 0; i < s.length; i++) dv.setUint8(o + i, s.charCodeAt(i)); };
    wstr(0, 'RIFF'); dv.setUint32(4, 36 + n * 2, true); wstr(8, 'WAVE');
    wstr(12, 'fmt '); dv.setUint32(16, 16, true); dv.setUint16(20, 1, true);
    dv.setUint16(22, 1, true); dv.setUint32(24, sampleRate, true);
    dv.setUint32(28, sampleRate * 2, true); dv.setUint16(32, 2, true);
    dv.setUint16(34, 16, true);
    wstr(36, 'data'); dv.setUint32(40, n * 2, true);
    let o = 44;
    for (let i = 0; i < n; i++) {
      const s = Math.max(-1, Math.min(1, float32[i]));
      dv.setInt16(o, s < 0 ? s * 0x8000 : s * 0x7fff, true);
      o += 2;
    }
    return new Blob([dv], { type: 'audio/wav' });
  }

  async function blobToWav16k(blob) {
    const AC = window.AudioContext || window.webkitAudioContext;
    const ac = new AC();
    try {
      const ab = await blob.arrayBuffer();
      const buf = await ac.decodeAudioData(ab);
      if (!buf.numberOfChannels) throw new Error('解码后没有声道');
      const mono = buf.getChannelData(0);
      const rs = resample(mono, buf.sampleRate, SAMPLE_RATE);
      const ms = Math.round(rs.length * 1000 / SAMPLE_RATE);
      return { blob: encodeWav(rs, SAMPLE_RATE), ms: ms, srcRate: buf.sampleRate };
    } finally {
      if (ac.close) ac.close();
    }
  }

  // ---------------------------------------------------------------- 录音
  function setClock(text) { $('vc_clock').textContent = text; }

  async function startRecording() {
    if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia) {
      throw new Error('这个浏览器不支持麦克风录音（getUserMedia 不可用）');
    }
    recStream = await navigator.mediaDevices.getUserMedia({ audio: true });
    recChunks = [];
    recorder = new MediaRecorder(recStream);
    recorder.ondataavailable = e => { if (e.data && e.data.size) recChunks.push(e.data); };
    recorder.onstop = onRecordStop;
    recorder.start();
    const t0 = Date.now();
    setClock('● 录音中 … 再点一次结束');
    recTimer = setInterval(() => {
      const s = (Date.now() - t0) / 1000;
      setClock('● 录音中 ' + s.toFixed(1) + 's … 再点一次结束');
      if (Date.now() - t0 > MAX_RECORD_MS) stopRecording();
    }, 100);
  }

  function stopRecording() {
    if (recTimer) { clearInterval(recTimer); recTimer = null; }
    if (recorder && recorder.state !== 'inactive') recorder.stop();
  }

  async function onRecordStop() {
    if (recStream) { recStream.getTracks().forEach(t => t.stop()); recStream = null; }
    const raw = new Blob(recChunks, { type: recChunks[0] ? recChunks[0].type : 'audio/webm' });
    recChunks = [];
    if (!raw.size) { renderError('没录到声音（0 字节）——请再试，或改用文字入口。', 'no_audio'); return; }
    setClock('正在转成 WAV …');
    let wav;
    try {
      wav = await blobToWav16k(raw);
    } catch (e) {
      renderError('浏览器解码录音失败：' + (e.message || e) + '（可改用「上传一段现成 WAV」）', 'decode_failed');
      return;
    }
    setClock('录到约 ' + wav.ms + ' ms（原始 ' + wav.srcRate + ' Hz → 16k）');
    await uploadAndAsk(wav.blob, 'pc_mic', wav.ms);
  }

  // ---------------------------------------------------------------- 上传 + 往返
  function uploadParams(source, ms) {
    const p = new URLSearchParams();
    p.set('device_mac', devMac);
    p.set('boot_id', BOOT_ID);
    p.set('audio_seq', String(audioSeq++));
    p.set('fw_version', 'pc-web');
    p.set('source', source);
    p.set('sample_rate', String(SAMPLE_RATE));
    p.set('channels', '1');
    p.set('bits_per_sample', '16');
    if (ms != null) p.set('hold_ms', String(ms));
    p.set('ntp_synced', 'true');   // 电脑时钟本身就同步过，作为参考值如实标出
    return p;
  }

  async function uploadAndAsk(wavBlob, source, ms) {
    if (busy) return;
    busy = true;
    $('vc_rec').disabled = true;
    const out = $('vc_out');
    out.innerHTML = '';
    out.appendChild(el('div', 'nl-answer', '① 上传录音 → ② 识别 → ③ 执行任务 → ④ 合成 …'));

    let audioId;
    try {
      const r = await fetchRetryAuth('/api/v1/audio?' + uploadParams(source, ms).toString(),
        { method: 'POST', headers: Object.assign({ 'Content-Type': 'audio/wav' }, authHeaders()),
          body: wavBlob }, 'X-Ingest-Token', 'ingest_token',
        '上传录音要用 X-Ingest-Token');
      const j = await r.json().catch(() => null);
      if (!r.ok || !j || !j.ok) {
        const code = (j && (j.error || j.detail) && (j.error || j.detail).code) || ('http_' + r.status);
        const msg = (j && (j.error || j.detail) && (j.error || j.detail).message) || ('上传失败 HTTP ' + r.status);
        renderError(msg, code);
        return;
      }
      audioId = j.audio_id;
    } catch (e) {
      renderError('上传录音失败（没连上服务端）：' + (e.message || e), 'network');
      return;
    } finally {
      busy = false;
      $('vc_rec').disabled = false;
    }

    await askWithAudio(audioId, source, ms);
  }

  async function askWithAudio(audioId, source, ms) {
    const engine = $('vc_engine').value;
    const body = { audio_id: audioId, engine: engine, intent_engine: 'auto',
                   playback_location: $('vc_where').value };
    if ($('vc_where').value) body.playback_location = $('vc_where').value;
    if (engine !== 'service') body.tts_engine = (engine === 'stub' ? 'stub' : 'auto');
    if (engine === 'stub') body.stub_text = ($('vc_stub').value || '查看上次数据').trim();
    let r;
    try {
      r = await fetchRetryAuth('/api/v1/voice/ask',
        { method: 'POST', headers: Object.assign({ 'Content-Type': 'application/json' }, authHeaders()),
          body: JSON.stringify(body) }, 'X-Control-Token', 'ctl_token',
        '语音任务要用 X-Control-Token');
      var j = await r.json();
    } catch (e) {
      renderError('调用语音接口失败（不是被拒绝，是根本没连上）：' + (e.message || e), 'network');
      return;
    }
    renderResult(j, audioId, source, ms);
    refreshLog();
  }

  // ---------------------------------------------------------------- 渲染
  function chip(text, cls) { return el('span', 'nl-chip' + (cls ? ' ' + cls : ''), text); }

  function renderTimeline(timeline) {
    const box = $('vc_states');
    box.innerHTML = '';
    if (!timeline || !timeline.length) return;
    let prev = -1;
    for (const st of timeline) {
      const i = STATES.indexOf(st.state);
      const cls = st.state === 'FAILED' ? 'err' : (st.state === 'DONE' ? 'read' : '');
      box.appendChild(chip(st.state + ' @' + st.at_ms + 'ms', cls));
      prev = i;
    }
  }

  function renderResult(j, audioId, source, ms) {
    const out = $('vc_out');
    out.innerHTML = '';
    renderTimeline(j.state_timeline);

    const verdict = j.ok ? 'ok' : (j.error ? (LEVEL_CLS[j.error.level] || 'bad') : 'bad');
    const box = el('div', 'nl-answer ' + verdict);
    box.appendChild(el('div', null, j.answer || '（无回复）'));
    out.appendChild(box);

    const meta = el('div', 'nl-meta');
    // ① 录音（来源 + 时长，逐条可见）
    meta.appendChild(chip('录音 ' + (source === 'pc_mic' ? '电脑麦克风' : source)
      + (ms != null ? ' ' + ms + 'ms' : '')));
    // ② 识别
    if (j.asr) meta.appendChild(chip('听到「' + j.asr.text + '」(' + j.asr.engine + ')'));
    else if (j.error) meta.appendChild(chip('识别 ' + j.error.code, 'err'));
    // ③ 任务
    meta.appendChild(chip('意图 ' + (j.intent || '—'),
      j.intent === 'request_capture' ? 'write' : 'read'));
    if (j.action && j.action.endpoint) {
      meta.appendChild(chip((j.action.method || '') + ' ' + j.action.endpoint,
        j.intent === 'request_capture' ? 'write' : 'read'));
      if (j.action.state) meta.appendChild(chip('状态 ' + j.action.state));
      if (j.action.request_id) meta.appendChild(chip(j.action.request_id));
    }
    // ④ 合成
    if (j.tts && j.tts.ok) meta.appendChild(chip('合成 ' + j.tts.engine + ' ' + j.tts.bytes + 'B'));
    else if (j.tts && j.tts.error) meta.appendChild(chip('合成失败 ' + j.tts.error.code, 'err'));
    if (j.error) meta.appendChild(chip('错误码 ' + j.error.code, 'err'));
    out.appendChild(meta);

    // ⑤ 播放 + ⑥ 回执
    const play = el('div', 'note');
    if (j.tts && j.tts.ok && j.tts.audio_url) {
      const where = (j.playback && j.playback.location) || $('vc_where').value;
      const btn = el('button', 'btn go', '▶ 播放播报（' + where + '）');
      btn.type = 'button';
      btn.addEventListener('click', () => playVoice(j.voice_id, j.tts.audio_url, where, btn));
      play.appendChild(btn);
      play.appendChild(el('span', 'note', '  播完才会回一条回执；「已播报」一列据此翻成"是"。'));
    } else {
      play.appendChild(el('span', 'note',
        '这次没有可播放的合成音频（合成通道不可用或失败）——文字回答仍然有效。'));
    }
    out.appendChild(play);

    const det = el('details');
    det.appendChild(el('summary', null, '原始返回（结构化契约）'));
    const pre = el('div', 'nl-json');
    pre.textContent = JSON.stringify(j, null, 2);
    det.appendChild(pre);
    out.appendChild(det);
  }

  // 一条播放回执。只有浏览器真的把音频播完（onended）才会调用它；
  // verified=true 必须带真实证据，没证据就不发——“发了音频”不等于“播出去了”。
  async function sendReceipt(voiceId, where) {
    if (lastReceiptFor === voiceId) return true;   // 同一次往返的重复回执直接算过
    lastReceiptFor = voiceId;
    try {
      const r = await fetchRetryAuth('/api/v1/voice/' + voiceId + '/playback',
        { method: 'POST', headers: Object.assign({ 'Content-Type': 'application/json' }, authHeaders()),
          body: JSON.stringify({ verified: true, location: where || 'pc_browser' }) },
        'X-Control-Token', 'ctl_token', '播放回执要用 X-Control-Token');
      const j = await r.json().catch(() => null);
      if (j && j.ok) { setClock('播报完成，已回执'); return true; }
    } catch (e) { /* 回执发不出去不改已播报状态，界面下次刷新会如实显示 */ }
    lastReceiptFor = null;   // 失败就不占用“已回执”名额，允许下次重试
    return false;
  }

  // 手动播放“本次问答”的合成音频（vc_out 里那个按钮）。
  function playVoice(voiceId, audioUrl, where, btn) {
    const a = $('vc_audio');
    a.src = api(audioUrl);
    a.onended = async () => {
      a.onended = null;
      const ok = await sendReceipt(voiceId, where);
      if (ok) { if (btn) btn.textContent = '▶ 已播放并回执'; refreshLog(); }
    };
    a.play().then(() => { if (btn) btn.textContent = '▶ 正在播放 …'; })
      .catch(err => {
        if (btn) btn.textContent = '▶ 点此播放（浏览器拦了自动播放，请手动点）';
        console.warn('自动播放被拦：', err);
      });
  }

  // ---------------------------------------------------------------- 默认层：电脑浏览器自动播报
  // 板子没有喇叭：板端说完一句话、服务端出了最终答复与合成音频后，
  // 这台电脑就把它放出来并在播完后回执。三个必须守住的点：
  //   a. 只播 pc_browser 上、来源是板端麦克风（board_mic）的记录：
  //      电脑自己发的问在页面上已经有按钮，不该再自动重播一遍。
  //   b. 只播“真有合成音频且还没回执”的记录。“还在等采集结果”的记录服务端
  //      刻意不合成（tts_ok=false），等到终态才补上合成音频，所以它会在完成那一刻被播出。
  //   c. 浏览器拦下自动播放时，停在“未确认播报”并给一个手动按钮，
  //      绝不伪造回执。
  function isBoardBroadcast(v) {
    return v.audio_source === 'board_mic'
        && v.playback_location === 'pc_browser'
        && !!v.tts_ok && !!v.tts_url
        && !v.playback_verified;
  }

  function feedAutoPlay(rows) {
    if (!autoPlayOn || autoPlaying) return;
    const cand = rows.filter(v => !seenVoiceIds.has(v.id) && isBoardBroadcast(v))
                     .sort((a, b) => a.id - b.id)[0];
    if (cand) playBoardVoice(cand);
  }

  function offerManualPlay(v, why) {
    setAutoStatus(why + '：点下面的按钮手动播一次（手动点击本身就是一次用户操作，浏览器不会再拦）。', 'bad');
    const box = $('vc_auto_list');
    const line = el('div', 'note');
    const btn = el('button', 'btn go', '▶ 手动播报：' + (v.answer || v.asr_text || '板端语音'));
    btn.type = 'button';
    btn.addEventListener('click', () => { if (line.parentNode) line.remove(); playBoardVoice(v); });
    line.appendChild(btn);
    box.appendChild(line);
  }

  function playBoardVoice(v) {
    seenVoiceIds.add(v.id);   // 先记下，不管成不成都不再重复发起自动播放
    autoPlaying = true;
    const label = v.answer || v.asr_text || '板端语音';
    const a = $('vc_audio');
    a.onended = null; a.onerror = null;
    setAutoStatus('正在播报：' + label);
    a.onended = async () => {
      a.onended = null; a.onerror = null;
      autoPlaying = false;
      const ok = await sendReceipt(v.id, 'pc_browser');
      setAutoStatus(ok ? ('已播报并回执：' + label)
                       : '播完了，但回执没发出去：服务端仍会如实显示“未确认播完”',
                   ok ? null : 'bad');
      refreshLog();
    };
    a.onerror = () => {
      a.onended = null; a.onerror = null;
      autoPlaying = false;
      offerManualPlay(v, '音频取不回来（服务端这份 TTS 可能已经不在了）');
    };
    a.src = api(v.tts_url);
    const p = a.play();
    if (p && p.catch) p.catch(err => {
      a.onended = null; a.onerror = null;
      autoPlaying = false;
      offerManualPlay(v, '浏览器拦下了自动播放（' + ((err && err.name) || err) + '）');
    });
  }

  function setAutoStatus(text, cls) {
    const s = $('vc_auto_status');
    if (!s) return;
    s.textContent = text;
    s.className = 'note' + (cls ? ' ' + cls : '');
  }

  // 借“启用”那次点击解锁自动播放（浏览器要求先有一次用户交互）：
  // 先放一段极短的无声 WAV。放不了就说明没拿到播放许可，开关不转为开。
  function unlockAudio() {
    const a = $('vc_audio');
    a.onended = null; a.onerror = null;
    const silent = encodeWav(new Float32Array(Math.round(SAMPLE_RATE * 0.05)), SAMPLE_RATE);
    a.src = URL.createObjectURL(silent);
    const p = a.play();
    if (!p || !p.then) return Promise.resolve();
    return p.then(() => { a.pause(); });
  }

  $('vc_enable').addEventListener('click', async () => {
    if (autoPlayOn) {
      autoPlayOn = false;
      $('vc_enable').textContent = '▶ 启用电脑播报';
      setAutoStatus('已停止自动播报（板端语音仍会显示在上面，只是不再自动出声；已有的播报回执不受影响）');
      return;
    }
    $('vc_enable').disabled = true;
    try {
      await refreshLog();   // 先拿一份最新日志建基线
      // 已经就绪、有音频的旧记录记为已处理：刷新页面不会把历史重播一遍。
      // 刻意**不**标记“还没有音频”的记录（比如正在等采集结果的板端问答）：
      // 它完成那一刻才该被播报。
      for (const v of lastRows) if (v.tts_ok && v.tts_url) seenVoiceIds.add(v.id);
      await unlockAudio();
      autoPlayOn = true;
      $('vc_enable').textContent = '■ 停止电脑播报';
      setAutoStatus('电脑播报已启用：板端按说话并出结果后，这台电脑会自动播报，并只在真的播完后回执。');
      feedAutoPlay(lastRows);
    } catch (e) {
      setAutoStatus('浏览器没给播放权限：' + ((e && e.message) || e) + '。请先在页面任意处点一下再试。', 'bad');
    } finally {
      $('vc_enable').disabled = false;
    }
  });

  function renderError(msg, code) {
    const out = $('vc_out');
    out.innerHTML = '';
    const box = el('div', 'nl-answer ' + (LEVEL_CLS[(info && info.errors && info.errors[code] || {}).level] || 'err'));
    box.appendChild(el('div', null, msg));
    out.appendChild(box);
    if (code) {
      const meta = el('div', 'nl-meta');
      meta.appendChild(chip('错误码 ' + code, 'err'));
      if (info && info.errors && info.errors[code]) meta.appendChild(chip('等级 ' + info.errors[code].level));
      out.appendChild(meta);
    }
    if (code === 'asr_unavailable' || code === 'tts_unavailable') {
      out.appendChild(el('div', 'note',
        '这是"没配置语言服务"的如实反馈，不是故障：文字入口（第4周）现在就能用。'
        + ' 想启用真语音，在 server/.env 里配 OPENAI_API_KEY（ASR_MODEL / TTS_MODEL 可选）。'));
    }
  }

  // ---------------------------------------------------------------- 日志表
  async function refreshLog() {
    try {
      const r = await fetch(api('/api/v1/voice/log?limit=20'));
      if (!r.ok) return;
      const j = await r.json();
      lastRows = j.voices || [];
      renderLog(lastRows);
      feedAutoPlay(lastRows);   // 默认层：顺手看看有没有该自动播的板端语音
    } catch (e) { /* 主面板报警条统一报 */ }
  }

  function renderLog(rows) {
    const tb = $('vc_tbody');
    tb.innerHTML = '';
    for (const v of rows) {
      const tr = el('tr');
      tr.appendChild(el('td', 'l', D.fmtTime(v.t_server_recv_ms) + ' ' + D.fmtAge(v.t_server_recv_ms)));
      tr.appendChild(el('td', 'l', v.audio_source || '—'));
      tr.appendChild(el('td', 'l', v.asr_text || '—'));
      tr.appendChild(el('td', 'l', v.intent || '—'));
      tr.appendChild(el('td', 'l', v.answer || '—'));
      tr.appendChild(el('td', null, v.tts_ok ? ((v.tts_engine || '') + ' ok') : '—'));
      tr.appendChild(el('td', 'l', v.playback_location || '—'));
      const played = el('td', 'l', v.playback_verified ? '是' : '否（未确认播完）');
      if (!v.playback_verified) played.style.color = D.COL.dim;
      tr.appendChild(played);
      tb.appendChild(tr);
    }
    if (!rows.length) {
      const tr = el('tr'); const td = el('td', 'l', '还没有语音往返记录。');
      td.colSpan = 8; tr.appendChild(td); tb.appendChild(tr);
    }
  }

  // ---------------------------------------------------------------- 信息 / 交互
  async function loadInfo() {
    try {
      const r = await fetch(api('/api/v1/voice/info'));
      if (!r.ok) return;
      info = await r.json();
      const ir = await fetch(api('/api/v1/assistant/info'));
      if (ir.ok) {
        const ai = await ir.json();
        if (ai.allowed_devices && ai.allowed_devices.length) devMac = ai.allowed_devices[0];
      }
      const asr = info.asr || {}, tts = info.tts || {};
      $('vc_info').textContent =
        '识别：' + (asr.available ? ('已启用 ' + asr.model) : '未配置（用 stub 离线演示）')
        + '；合成：' + (tts.available ? ('已启用 ' + tts.model) : '未配置（用 stub 本地合成）')
        + '。板子喇叭：' + (info.board_speaker ? '有' : '无（播报默认落电脑浏览器）')
        + '。本次录音设备号：' + devMac + '。';
    } catch (e) { /* 主面板统一报 */ }
  }

  function toggleStubRow() {
    $('vc_stub_row').style.display = ($('vc_engine').value === 'stub') ? 'flex' : 'none';
  }

  $('vc_rec').addEventListener('click', async () => {
    if (recorder && recorder.state === 'recording') { stopRecording(); return; }
    try { await startRecording(); }
    catch (e) {
      renderError('打不开麦克风：' + (e.message || e) + '。可改用「上传一段现成 WAV」，'
        + '或直接用上面的文字入口。', 'mic_denied');
    }
  });

  $('vc_file').addEventListener('change', async (ev) => {
    const f = ev.target.files && ev.target.files[0];
    if (!f) return;
    ev.target.value = '';
    if (f.size > 2 * 1024 * 1024) { renderError('文件超过 2MB 上限，请换一小段录音。', 'audio_too_large'); return; }
    // 现成 WAV 直接原样上传（服务端会校验 RIFF/WAVE 魔数）；非 WAV 会被结构化拒收。
    await uploadAndAsk(f, 'pc_mic', null);
  });

  $('vc_engine').addEventListener('change', toggleStubRow);
  $('vc_stub_last').addEventListener('click', () => { $('vc_stub').value = '查看上次数据'; $('vc_stub_last').focus(); });
  $('vc_stub_new').addEventListener('click', () => { $('vc_stub').value = '重新采集一次'; });

  refreshLog();
  loadInfo();
  toggleStubRow();
  setInterval(refreshLog, 5000);
})();