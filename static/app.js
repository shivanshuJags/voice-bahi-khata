// Munshi ji — mobile voice screen (Siri-style orb + live action cards).
const $ = (s) => document.querySelector(s);
const esc = (v) => String(v ?? '').replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
const rs = (n) => '₹' + Number(n).toLocaleString('en-IN');

let ws, live = false, connecting = false;
let capCtx = null, playCtx = null, micStream = null, worklet = null, wakeLock = null;
let playHead = 0, playing = [];
let micLvl = 0, outLvl = 0, shownLvl = 0;
let thinking = false;
let userTurnOpen = false, agentTurnOpen = false;
// Latency (client clock): end of the user's speech (clean-mic energy) -> first agent audio byte.
let lastVoiceTs = 0, spokeSinceAgent = false, noiseFloor = 0.004;
const latencies = [];
// Demo access code: from ?code= in the link (saved), or asked once if the server rejects it.
const urlCode = new URLSearchParams(location.search).get('code');
if (urlCode) localStorage.setItem('munshi_code', urlCode);
const accessCode = () => localStorage.getItem('munshi_code') || '';
const approvalCards = {};   // approval_id -> card element
const draftCards = {};      // draft_id -> card element

// ------------------------------------------------------------- socket
function connect() {
  ws = new WebSocket(`${location.protocol === 'https:' ? 'wss' : 'ws'}://${location.host}/ws`);
  ws.binaryType = 'arraybuffer';
  ws.onclose = () => { if (live || connecting) hint('Connection toot gaya — dobara tap karein', true); teardown(); setTimeout(connect, 1500); };
  ws.onmessage = (e) => (typeof e.data === 'string' ? onEvent(JSON.parse(e.data)) : playChunk(e.data));
}

function onEvent(m) {
  switch (m.type) {
    case 'config': $('#model').textContent = m.model; break;
    case 'state': onState(m.state); break;
    case 'status':
      if (m.status === 'live') { live = true; connecting = false; hint('Boliye… beech mein kabhi bhi tok sakte hain'); }
      else if (m.status === 'error') {
        hint('⚠️ ' + m.error, true);
        if (m.auth) {
          const c = prompt('Demo access code');
          if (c) { localStorage.setItem('munshi_code', c.trim()); setTimeout(() => hint('Code save ho gaya — ab mic dabaiye'), 300); }
        }
      }
      else if (m.status === 'go_away') { hint('Session jald band hoga — dobara start karna padega', true); }
      else if (m.status === 'closed') {
        // Let the goodbye finish playing before releasing the mic and speakers.
        live = false;
        const wait = playCtx ? Math.max(0, (playHead - playCtx.currentTime) * 1000) : 0;
        setTimeout(() => { teardown(); hint('Session band. Dobara baat karne ke liye mic dabaiye'); }, wait + 150);
      }
      break;
    case 'user_text':
      if (!userTurnOpen) { $('#cap-user').textContent = ''; userTurnOpen = true; }
      agentTurnOpen = false;
      $('#cap-user').textContent += m.text;
      thinking = true;
      break;
    case 'agent_text':
      if (!agentTurnOpen) { $('#cap-agent').textContent = ''; agentTurnOpen = true; }
      userTurnOpen = false;
      $('#cap-agent').textContent += m.text;
      break;
    case 'interrupted':
      stopPlayback();
      agentTurnOpen = false;
      break;
    case 'turn_complete': thinking = false; agentTurnOpen = false; userTurnOpen = false; break;
    case 'first_audio':
      thinking = false;
      if (spokeSinceAgent && lastVoiceTs) {
        const ms = Math.round(performance.now() - lastVoiceTs);
        if (ms > 0 && ms < 20000) showLatency(ms);
      }
      spokeSinceAgent = false;
      if (m.server_ms != null) $('#lat-server').textContent = `${m.server_ms} ms (${m.server_ref})`;
      break;
    case 'tool': thinking = true; toolCard(m); break;
    case 'usage': $('#tokens').textContent = m.tokens_sum.toLocaleString('en-IN'); break;
  }
}

function showLatency(ms) {
  latencies.push(ms);
  const p = $('#lat');
  p.textContent = `⚡ ${ms} ms`;
  p.className = 'pill ' + (ms < 1000 ? 'good' : ms < 1800 ? 'mid' : 'bad');
  const s = [...latencies].sort((a, b) => a - b);
  $('#lat-p50').textContent = `${s[Math.floor(s.length / 2)]} ms (n=${s.length})`;
}

function hint(text, err = false) {
  const h = $('#hint');
  h.textContent = text;
  h.className = 'dock-hint' + (err ? ' err' : '');
}

// -------------------------------------------------------------- cards
function addCard(cls, html) {
  $('.empty-hint')?.remove();
  const c = document.createElement('div');
  c.className = 'card ' + cls;
  c.innerHTML = html;
  const box = $('#cards');
  box.prepend(c);
  while (box.children.length > 8) box.lastChild.remove();
  return c;
}

function chipsHtml(options) {
  return `<div class="chips">${options.map((o) =>
    `<button class="chip" data-say="${esc(o.say)}">${esc(o.label)}${o.sub ? `<small>${esc(o.sub)}</small>` : ''}</button>`).join('')}</div>`;
}

const WARN_TEXT = {
  possible_duplicate: (w) => `Duplicate? ${w.existing_entry_id} ${w.minutes_ago} min pehle`,
  unusual_quantity: (w) => `Zyada quantity: ${w.item} ×${w.quantity}`,
  low_stock_after_sale: (w) => `Stock kam: ${w.item} (${w.stock_after} ${w.unit} bachega)`,
  fuzzy_item_match: (w) => `"${w.heard}" → ${w.matched}`,
  payment_exceeds_due: (w) => `Baaki sirf ${rs(w.due)} — advance?`,
  unusual_amount: (w) => `Badi rakam: ${rs(w.amount)}`,
};

function toolCard({ name, result: r }) {
  if (!r) return;
  if (name === 'find_customer') {
    if (r.status === 'multiple_matches') {
      addCard('warn', `<div class="k">Customer</div><div class="h">Kaunse wale?</div>` +
        chipsHtml(r.matches.map((m) => ({ label: m.name, sub: `${m.note} · baaki ${rs(m.balance)}`, say: `${m.name} — ${m.note}` }))));
    } else if (r.status === 'not_found') {
      addCard('warn', `<div class="k">Customer</div><div class="h">"${esc(r.query)}" ka khata nahi hai</div>` +
        chipsHtml([{ label: 'Naya khata kholo', sub: 'naam padh ke confirm karega', say: `Haan, ${r.query} ka naya khata khol do` }]));
    }
  } else if (name === 'prepare_entry') {
    if (r.status === 'needs_clarification') {
      for (const i of r.issues || []) {
        if (i.type === 'ambiguous_item') {
          addCard('warn', `<div class="k">Item</div><div class="h">"${esc(i.heard)}" — kaunsa?</div>` +
            chipsHtml(i.options.map((o) => ({ label: o.name, sub: `${rs(o.price_per_unit)}/${o.unit}`, say: o.name }))));
        } else if (i.type === 'insufficient_stock') {
          addCard('bad', `<div class="k">Stock</div><div class="h">${esc(i.item)}: sirf ${i.available} ${esc(i.unit)} hai</div>`);
        } else if (i.type === 'unknown_item') {
          addCard('bad', `<div class="k">Item</div><div class="h">"${esc(i.heard)}" dukaan mein nahi hai</div>`);
        }
      }
    } else if (r.status === 'draft_ready') {
      Object.values(draftCards).forEach((c) => c.classList.add('muted'));
      const isPay = r.kind === 'payment';
      const rows = isPay ? `<tr class="total"><td>Payment jama</td><td>−${rs(r.total)}</td></tr>`
        : r.lines.map((l) => `<tr><td>${esc(l.name)} × ${l.quantity} ${esc(l.unit)}</td><td>${rs(l.line_total)}</td></tr>`).join('') +
          `<tr class="total"><td>Udhaar total</td><td>${rs(r.total)}</td></tr>`;
      const tags = (r.warnings || []).map((w) => `<span class="tag">${esc((WARN_TEXT[w.type] || (() => w.type))(w))}</span>`);
      if (r.requires_owner_approval) tags.unshift(`<span class="tag red">Limit ${rs(r.credit_limit)} cross — owner approval chahiye</span>`);
      draftCards[r.draft_id] = addCard(r.requires_owner_approval ? 'warn' : '',
        `<div class="k"><span>Draft ${esc(r.draft_id)} · confirm karein</span><span>${isPay ? '💰' : '🧾'}</span></div>
         <div class="h">${esc(r.customer)}</div>
         <table class="bill">${rows}</table>
         <div class="bal">Baaki: ${rs(r.balance_before)} → <b>${rs(r.balance_after)}</b></div>
         ${tags.length ? `<div class="tags">${tags.join('')}</div>` : ''}
         <div class="actions"><button class="no" data-say="Ruko, kuch badalna hai">Badlo</button>
           <button class="yes" data-say="Haan, likh do">Haan, likho</button></div>`);
    }
  } else if (name === 'request_owner_approval' && (r.status === 'approval_requested' || r.status === 'already_pending')) {
    approvalCards[r.approval_id] = addCard('warn',
      `<div class="k">Owner approval · ${esc(r.approval_id)}</div><div class="h"><span class="spinner"></span>Owner ka jawab aa raha hai…</div>`);
  } else if (name === 'commit_entry' && r.status === 'committed') {
    Object.values(draftCards).forEach((c) => c.classList.add('muted'));
    addCard('ok', `<div class="k"><span>Khate mein likh diya · ${esc(r.entry_id)}</span><span>✓</span></div>
      <div class="h">${esc(r.customer)} · ${rs(r.amount)}</div>
      <div class="bal">Naya baaki <b>${rs(r.new_balance)}</b> · WhatsApp receipt bheji ✓✓</div>
      ${(r.low_stock_alerts || []).length ? `<div class="tags">${r.low_stock_alerts.map((a) => `<span class="tag">Reorder: ${esc(a.item)} (${a.stock} ${esc(a.unit)})</span>`).join('')}</div>` : ''}`);
  } else if (name === 'undo_entry' && r.status === 'undone') {
    addCard('', `<div class="k">Undo</div><div class="h">↩ ${esc(r.entry_id)} cancel kiya</div>
      <div class="bal">${esc(r.customer)} · naya baaki <b>${rs(r.new_balance)}</b> · correction message bheja</div>`);
  } else if (name === 'escalate_to_owner' && r.status === 'escalated') {
    addCard('bad', `<div class="k">Human handoff · ${esc(r.escalation_id)}</div><div class="h">Owner ko bhej diya</div>
      <div class="bal">Khate mein kuch nahi likha gaya</div>`);
  } else if (name === 'create_customer' && r.status === 'created') {
    addCard('ok', `<div class="k"><span>Naya khata · ${esc(r.customer_id)}</span><span>✓</span></div>
      <div class="h">${esc(r.name)}</div><div class="bal">${esc(r.note || '')} · limit <b>${rs(r.credit_limit)}</b></div>`);
  } else if (name === 'list_khatas' && r.status === 'ok') {
    addCard('', `<div class="k"><span>Saare khate · ${r.count}</span><span>Kul baaki ${rs(r.total_due)}</span></div>
      <table class="bill">${r.khatas.map((k) => `<tr><td>${esc(k.name)}${k.near_limit ? ' ⚠️' : ''}<br><small style="color:var(--muted)">${esc(k.note)}</small></td><td>${rs(k.balance_due)}</td></tr>`).join('')}</table>`);
  } else if (name === 'get_customer_account' && r.status === 'ok') {
    addCard('', `<div class="k">Khata</div><div class="h">${esc(r.name)}: baaki ${rs(r.balance_due)}</div>
      <div class="bal">Limit ${rs(r.credit_limit)} · aur udhaar de sakte: <b>${rs(r.available_credit)}</b></div>`);
  } else if (name === 'check_stock' && r.items) {
    addCard(r.items.some((i) => i.low_stock) ? 'warn' : '', `<div class="k">Stock</div>` +
      r.items.map((i) => `<div class="h">${esc(i.name)}: ${i.stock} ${esc(i.unit)}${i.low_stock ? ' ⚠️' : ''}</div>`).join(''));
  }
}

function onState(s) {
  $('#shop').textContent = s.shop;
  for (const a of s.approvals) {
    const card = approvalCards[a.approval_id];
    if (!card || card.dataset.done || a.status === 'pending') continue;
    card.dataset.done = '1';
    card.className = 'card ' + (a.status === 'approved' ? 'ok' : 'bad');
    card.querySelector('.h').textContent = a.status === 'approved'
      ? `Owner ne approve kiya ✓ (${a.customer}, ${rs(a.amount)})` : `Owner ne mana kiya ✕ (${a.customer})`;
  }
}

// ------------------------------------------------------------ audio in
async function start() {
  // Create/resume audio contexts synchronously inside the tap (required on iOS Safari).
  playCtx = new AudioContext({ sampleRate: 24000 });
  // Ask the browser for 16 kHz capture (its resampler is high quality); the worklet filters otherwise.
  try { capCtx = new AudioContext({ sampleRate: 16000 }); } catch { capCtx = new AudioContext(); }
  playCtx.resume(); capCtx.resume();
  connecting = true;
  hint('Mic khul raha hai…');
  try {
    micStream = await navigator.mediaDevices.getUserMedia({
      audio: { channelCount: 1, echoCancellation: true, noiseSuppression: true, autoGainControl: true },
    });
    await capCtx.audioWorklet.addModule('/static/capture-worklet.js');
  } catch (err) {
    const blocked = /system|NotAllowed|Permission/i.test(err.name + err.message);
    hint(blocked ? 'Mic permission blocked — phone/PC settings mein microphone allow karein' : 'Mic error: ' + err.message, true);
    teardown();
    return;
  }
  let src;
  try { src = capCtx.createMediaStreamSource(micStream); } catch {
    // Some browsers (Firefox) refuse a mic source in a context with a different sample rate.
    capCtx.close().catch(() => {});
    capCtx = new AudioContext();
    await capCtx.audioWorklet.addModule('/static/capture-worklet.js');
    src = capCtx.createMediaStreamSource(micStream);
  }
  worklet = new AudioWorkletNode(capCtx, 'pcm-capture', { processorOptions: { chunk: 512 } });
  worklet.port.onmessage = (e) => {
    onLevel(e.data.rms);
    if (live && ws.readyState === 1) ws.send(e.data.pcm);
  };
  const mute = capCtx.createGain();
  mute.gain.value = 0;
  src.connect(worklet).connect(mute).connect(capCtx.destination);
  applyNoise();
  try { wakeLock = await navigator.wakeLock?.request('screen'); } catch {}
  $('#mic').classList.add('on');
  hint('Munshi ji se jud rahe hain…');
  ws.send(JSON.stringify({ type: 'start', code: accessCode() }));
}

function onLevel(rms) {
  micLvl = Math.min(1, rms * 9);
  if (rms < noiseFloor * 2) noiseFloor = 0.97 * noiseFloor + 0.03 * Math.max(rms, 0.001);
  if (rms > Math.max(0.015, noiseFloor * 3.5)) { lastVoiceTs = performance.now(); spokeSinceAgent = true; }
}

function applyNoise() {
  worklet?.port.postMessage({ noise: $('#noise-on').checked ? Number($('#noise-level').value) : 0 });
}

function teardown() {
  live = false; connecting = false; thinking = false;
  stopPlayback();
  micStream?.getTracks().forEach((t) => t.stop());
  capCtx?.close().catch(() => {});
  playCtx?.close().catch(() => {});
  wakeLock?.release?.().catch(() => {});
  micStream = capCtx = playCtx = worklet = wakeLock = null;
  $('#mic').classList.remove('on');
}

// ----------------------------------------------------------- audio out
function playChunk(buf) {
  if (!playCtx || buf.byteLength < 2) return;
  const i16 = new Int16Array(buf, 0, buf.byteLength >> 1);
  const f32 = new Float32Array(i16.length);
  let sum = 0;
  for (let i = 0; i < i16.length; i++) { f32[i] = i16[i] / 32768; sum += f32[i] * f32[i]; }
  const ab = playCtx.createBuffer(1, f32.length, 24000);
  ab.copyToChannel(f32, 0);
  const node = playCtx.createBufferSource();
  node.buffer = ab;
  node.connect(playCtx.destination);
  const now = playCtx.currentTime;
  if (playHead < now + 0.03) playHead = now + 0.03;
  node.start(playHead);
  const lvl = Math.min(1, Math.sqrt(sum / f32.length) * 6);
  setTimeout(() => { outLvl = lvl; }, (playHead - now) * 1000);
  playHead += ab.duration;
  playing.push(node);
  node.onended = () => { playing = playing.filter((x) => x !== node); if (!playing.length) outLvl = 0; };
}
function stopPlayback() {
  playing.forEach((n) => { try { n.stop(); } catch {} });
  playing = []; playHead = 0; outLvl = 0;
}

// ------------------------------------------------------- orb animation
const STATE_TEXT = {
  idle: 'Tap karke boliye', connecting: 'Jud rahe hain…', listening: 'Sun raha hoon…',
  thinking: 'Khata dekh raha hoon…', speaking: 'Bol raha hoon…',
};
let lastState = '';
function frame() {
  const speaking = playing.length > 0;
  const st = !live ? (connecting ? 'connecting' : 'idle') : speaking ? 'speaking' : thinking ? 'thinking' : 'listening';
  if (st !== lastState) {
    $('#orb').className = 'orb ' + st;
    $('#state').textContent = STATE_TEXT[st];
    lastState = st;
  }
  const target = st === 'speaking' ? outLvl : st === 'listening' ? micLvl : 0;
  shownLvl += (target - shownLvl) * 0.25;
  document.documentElement.style.setProperty('--lvl', shownLvl.toFixed(3));
  requestAnimationFrame(frame);
}

// ------------------------------------------------------------- wiring
$('#mic').onclick = () => {
  if (live || connecting) { ws.send(JSON.stringify({ type: 'stop' })); teardown(); hint('Band kiya'); return; }
  start();
};
$('#cards').onclick = (e) => {
  const b = e.target.closest('[data-say]');
  if (!b || !live) return;
  ws.send(JSON.stringify({ type: 'text', text: b.dataset.say }));
  $('#cap-user').textContent = b.dataset.say + ' 👆';
  userTurnOpen = false;
  thinking = true;
};
$('#menu-btn').onclick = () => { $('#sheet').hidden = false; };
$('#sheet-close').onclick = () => { $('#sheet').hidden = true; };
$('#sheet').onclick = (e) => { if (e.target.id === 'sheet') $('#sheet').hidden = true; };
$('#noise-on').onchange = applyNoise;
$('#noise-level').oninput = applyNoise;

const EXAMPLES = ['"Ramesh ko 2 kilo chawal udhaar likho"', '"Sunita ka kitna baaki hai?"', '"Saare khate dikhao"',
  '"Murugan anna 300 rupees kuduthaar"', '"Abdul ko ek litre sarson tel likho"'];
$('#cards').innerHTML = `<div class="empty-hint">Ek baar mein ek kaam boliye, jaise:<br><i>${EXAMPLES[Math.floor(Math.random() * EXAMPLES.length)]}</i></div>`;
connect();
requestAnimationFrame(frame);
