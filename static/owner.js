const $ = (s) => document.querySelector(s);
const esc = (v) => String(v ?? '').replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
const rs = (n) => '₹' + Number(n).toLocaleString('en-IN');

function connect() {
  const ws = new WebSocket(`${location.protocol === 'https:' ? 'wss' : 'ws'}://${location.host}/ws`);
  ws.onmessage = (e) => {
    if (typeof e.data !== 'string') return;
    const m = JSON.parse(e.data);
    if (m.type === 'state') renderState(m.state);
  };
  ws.onclose = () => setTimeout(connect, 1500);
}

function renderState(s) {
  const m = s.metrics;
  $('#m-entries').textContent = m.entries_committed - m.entries_undone;
  const handled = m.entries_committed + m.escalations;
  $('#m-auto').textContent = handled ? Math.round(100 * Math.max(0, m.entries_committed - m.approvals_requested) / handled) + '%' : '–';
  $('#m-approvals').textContent = m.approvals_requested;
  $('#m-esc').textContent = m.escalations;
  $('#m-clar').textContent = m.clarifications;
  $('#m-undo').textContent = m.entries_undone;

  $('#approvals').innerHTML = s.approvals.length ? s.approvals.map((a) => `
    <div class="approval ${a.status}">
      <div><b>${esc(a.approval_id)}</b> · ${esc(a.customer)} · udhaar ${rs(a.amount)}<br>
        <small>new balance ${rs(a.balance_after)} &gt; limit ${rs(a.credit_limit)} (${esc(a.reason)})</small></div>
      ${a.status === 'pending'
        ? `<div class="btns"><button data-a="${esc(a.approval_id)}" data-d="approve" class="ok">Approve</button>
           <button data-a="${esc(a.approval_id)}" data-d="reject" class="no">Reject</button></div>`
        : `<span class="pill ${a.status}">${esc(a.status)}</span>`}
    </div>`).join('') : '<p class="empty">No approval requests.</p>';

  const open = s.escalations.filter((x) => x.status === 'open');
  $('#escalations').innerHTML = open.map((x) => `
    <div class="approval escalation"><div><b>${esc(x.id)}</b> · handed to owner (${esc(x.reason)})<br><small>${esc(x.summary)}</small></div>
    <div class="btns"><button data-x="${esc(x.id)}">Resolve</button></div></div>`).join('');

  $('#actions').innerHTML = s.actions.map((a) => `
    <li class="act ${esc(a.actor)} st-${esc(a.status)}">
      <span class="at">${esc(a.at)}</span>
      <span class="nm">${a.actor === 'owner' ? '👤 ' : ''}${esc(a.name)}</span>
      <span class="sm">${esc(a.summary)}</span>
      ${a.ms != null ? `<span class="ms">${a.ms} ms</span>` : ''}
      <details><summary>args</summary><code>${esc(JSON.stringify(a.args))}</code></details>
    </li>`).join('') || '<p class="empty">Munshi ji ke actions yahan dikhenge.</p>';

  $('#entries').innerHTML = '<tr><th>#</th><th>Customer</th><th>Items</th><th>Amount</th></tr>' +
    (s.entries.map((e) => `<tr class="${e.status}">
      <td>${esc(e.entry_id)}<br><small>${esc(e.at)}</small></td><td>${esc(e.customer)}${e.approval_id ? ' <span class="pill approved">owner ok</span>' : ''}</td>
      <td>${e.kind === 'payment' ? '💰 payment' : esc(e.items)}</td>
      <td class="${e.kind}">${e.kind === 'payment' ? '−' : '+'}${rs(e.amount)}${e.status === 'undone' ? '<br><small>undone</small>' : ''}</td></tr>`).join('') ||
      '<tr><td colspan="4" class="empty">No entries yet.</td></tr>');

  $('#customers').innerHTML = '<tr><th>Customer</th><th>Baaki / limit</th></tr>' + s.customers.map((c) => {
    const pct = Math.min(100, (100 * c.balance) / c.credit_limit);
    return `<tr><td>${esc(c.name)}<br><small>${esc(c.note)}</small></td>
      <td>${rs(c.balance)} / ${rs(c.credit_limit)}<div class="bar"><div style="width:${pct}%" class="${pct > 85 ? 'hot' : ''}"></div></div></td></tr>`;
  }).join('');

  $('#items').innerHTML = '<tr><th>Item</th><th>Rate</th><th>Stock</th></tr>' + s.items.map((i) =>
    `<tr class="${i.low ? 'low' : ''}"><td>${esc(i.name)}</td><td>${rs(i.price)}/${esc(i.unit)}</td><td>${i.stock} ${esc(i.unit)}${i.low ? ' ⚠️' : ''}</td></tr>`).join('');

  $('#outbox').innerHTML = s.outbox.map((o) =>
    `<div class="wa"><b>${esc(o.customer)}</b><p>${esc(o.message)}</p><small>${esc(o.at)} ✓✓</small></div>`).join('') ||
    '<p class="empty">No messages yet.</p>';
}

const urlCode = new URLSearchParams(location.search).get('code');
if (urlCode) localStorage.setItem('munshi_code', urlCode);

// POST with the demo access code; ask for it once if the server refuses.
async function post(url, body) {
  const send = () => fetch(url, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json', 'X-Access-Code': localStorage.getItem('munshi_code') || '' },
    body: body ? JSON.stringify(body) : undefined,
  });
  let res = await send();
  if (res.status === 403) {
    const c = prompt('Demo access code');
    if (!c) return res;
    localStorage.setItem('munshi_code', c.trim());
    res = await send();
  }
  return res;
}

document.addEventListener('click', async (e) => {
  const b = e.target.closest('button');
  if (!b) return;
  if (b.dataset.a) {
    b.disabled = true;
    const res = await post(`/api/approvals/${b.dataset.a}`, { decision: b.dataset.d });
    if (!res.ok) b.disabled = false;
  } else if (b.dataset.x) {
    await post(`/api/escalations/${b.dataset.x}/resolve`);
  } else if (b.id === 'reset' && confirm('Reset all demo data (customers, stock, entries)?')) {
    await post('/api/reset');
  }
});

connect();
