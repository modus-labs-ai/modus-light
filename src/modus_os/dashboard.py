"""
Modus OS — Live Control Plane HTML Dashboard
============================================
Zero-dependency single-page dashboard served at `/` by ModusGatewayServer.
Renders all untrusted telemetry via DOM `textContent` (no innerHTML sinks).
"""

DASHBOARD_HTML = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<title>Modus Light OS — Sovereign Kernel Control Plane</title>
<style>
  :root {
    --bg: #0b0f14; --panel: #121922; --border: #223042;
    --text: #e6edf3; --muted: #8b9bb0; --accent: #38bdf8;
    --ok: #22c55e; --warn: #f59e0b; --err: #ef4444;
  }
  * { box-sizing: border-box; }
  body {
    margin: 0; font-family: ui-sans-serif, system-ui, -apple-system, sans-serif;
    background: var(--bg); color: var(--text); padding: 24px;
  }
  .wrap { max-width: 1180px; margin: 0 auto; }
  header {
    display: flex; flex-wrap: wrap; justify-content: space-between; align-items: center;
    gap: 12px; border-bottom: 1px solid var(--border); padding-bottom: 16px; margin-bottom: 20px;
  }
  h1 { margin: 0; font-size: 20px; letter-spacing: 0.02em; }
  .badge {
    display: inline-block; padding: 4px 10px; border-radius: 999px; font-size: 12px;
    font-weight: 600; background: #162534; color: var(--accent); border: 1px solid var(--border);
  }
  .badge.ok { color: var(--ok); }
  .badge.err { color: var(--err); }
  .grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(230px, 1fr)); gap: 14px; }
  .card {
    background: var(--panel); border: 1px solid var(--border); border-radius: 10px; padding: 16px;
  }
  .label { font-size: 12px; color: var(--muted); text-transform: uppercase; letter-spacing: 0.05em; }
  .val { font-size: 24px; font-weight: 700; margin-top: 6px; }
  .sub { font-size: 12px; color: var(--muted); margin-top: 4px; }
  .bar { height: 8px; background: #1c2734; border-radius: 999px; overflow: hidden; margin-top: 10px; }
  .bar > div { height: 100%; background: var(--accent); transition: width 0.25s ease; }
  .cols { display: grid; grid-template-columns: 1.1fr 0.9fr; gap: 16px; margin-top: 16px; }
  @media (max-width: 900px) { .cols { grid-template-columns: 1fr; } }
  textarea, input, select {
    width: 100%; background: #0d131a; color: var(--text); border: 1px solid var(--border);
    border-radius: 8px; padding: 10px; font-family: inherit; font-size: 13px;
  }
  button {
    background: var(--accent); color: #04121d; border: 0; border-radius: 8px;
    padding: 9px 14px; font-weight: 700; cursor: pointer; font-size: 13px;
  }
  button.secondary { background: #1d2b3a; color: var(--text); }
  button:hover { opacity: 0.92; }
  pre {
    background: #0d131a; border: 1px solid var(--border); border-radius: 8px; padding: 12px;
    font-size: 12px; overflow: auto; max-height: 240px; white-space: pre-wrap;
  }
  table { width: 100%; border-collapse: collapse; font-size: 12px; margin-top: 10px; }
  th, td { text-align: left; padding: 8px 6px; border-bottom: 1px solid var(--border); }
  th { color: var(--muted); font-weight: 600; }
</style>
</head>
<body>
<div class="wrap">
  <header>
    <div>
      <h1>Modus Light OS — Sovereign Kernel Control Plane</h1>
      <div class="sub">
        OpenAI-compatible proxy at <code>/v1/chat/completions</code> • Streaming SSE • Dual-Custody Queue
      </div>
    </div>
    <div>
      <span id="status-badge" class="badge">LOADING</span>
      <span id="persist-badge" class="badge">-</span>
      <span id="upstream-badge" class="badge">-</span>
    </div>
  </header>

  <div class="grid">
    <div class="card">
      <div class="label">Step 5 Token Budget</div>
      <div class="val" id="budget-val">-</div>
      <div class="sub" id="budget-sub">-</div>
      <div class="bar"><div id="budget-bar" style="width:0%"></div></div>
    </div>
    <div class="card">
      <div class="label">Measured Overdraft</div>
      <div class="val" id="overdraft-val">$0.00</div>
      <div class="sub" id="breach-sub">Ceiling breaches: 0</div>
    </div>
    <div class="card">
      <div class="label">Linda Tuple Space</div>
      <div class="val" id="tuple-val">0</div>
      <div class="sub" id="tuple-sub">Pending / Leased / Completed / Failed</div>
    </div>
    <div class="card">
      <div class="label">OTP Actors</div>
      <div class="val" id="actor-val">0</div>
      <div class="sub" id="actor-sub">Running / Tripped</div>
    </div>
  </div>

  <div class="cols">
    <div class="card">
      <div class="label">Interactive Kernel Gate Test (/v1/chat/completions)</div>
      <div style="display:grid; grid-template-columns:1fr 1fr 1fr 1fr; gap:8px; margin-top:10px;">
        <input id="api_key" type="password" value="" placeholder="Gateway Bearer Key (optional)" />
        <input id="role" value="" placeholder="X-Modus-Role (e.g. operator)" />
        <input id="sector" value="inference" placeholder="X-Modus-Sector" />
        <input id="max_tokens" type="number" value="120" placeholder="max_tokens" />
      </div>
      <textarea id="prompt" rows="3" style="margin-top:8px;">Summarize invoice for
ops@example.com from 192.0.2.44 with key sk-ant-live-0123456789abcdef</textarea>
      <div style="margin-top:8px; display:flex; gap:8px; align-items:center;">
        <button onclick="sendTest()">Dispatch Through Kernel</button>
        <span class="sub" id="req-status"></span>
      </div>
      <pre id="resp-box">Click "Dispatch Through Kernel" to test TokenShield + ReBAC + Step 5 FinOps live.</pre>
    </div>

    <div class="card">
      <div class="label">Recent Linda Tuples</div>
      <table>
        <thead><tr><th>ID</th><th>Topic</th><th>Status</th><th>Owner</th></tr></thead>
        <tbody id="tuples-body"><tr><td colspan="4" class="sub">Loading...</td></tr></tbody>
      </table>
    </div>
  </div>
</div>

<script>
function authHeaders() {
  const h = {};
  const key = (document.getElementById('api_key').value || '').trim();
  const role = (document.getElementById('role').value || '').trim();
  if (key) h['Authorization'] = 'Bearer ' + key;
  if (role) h['X-Modus-Role'] = role;
  return h;
}

function renderEmptyRow(tbody, text) {
  tbody.replaceChildren();
  const tr = document.createElement('tr');
  const td = document.createElement('td');
  td.colSpan = 4;
  td.className = 'sub';
  td.textContent = text;
  tr.appendChild(td);
  tbody.appendChild(tr);
}

function renderTupleRows(tbody, tuples) {
  tbody.replaceChildren();
  for (const t of tuples.slice(0, 8)) {
    const tr = document.createElement('tr');
    const cId = document.createElement('td');
    cId.textContent = '#' + String(t.id ?? '');
    const cTopic = document.createElement('td');
    cTopic.textContent = String(t.topic ?? '');
    const cStatus = document.createElement('td');
    cStatus.textContent = String(t.status ?? '');
    const cOwner = document.createElement('td');
    cOwner.textContent = t.lease_owner ? String(t.lease_owner) : '-';
    tr.appendChild(cId);
    tr.appendChild(cTopic);
    tr.appendChild(cStatus);
    tr.appendChild(cOwner);
    tbody.appendChild(tr);
  }
}

async function refresh() {
  try {
    const r = await fetch('/api/telemetry', { headers: authHeaders() });
    if (!r.ok) {
      document.getElementById('status-badge').textContent = 'AUTH (' + r.status + ')';
      return;
    }
    const d = await r.json();
    const sb = document.getElementById('status-badge');
    sb.textContent = d.status;
    sb.className = 'badge ' + (d.status === 'HEALTHY' ? 'ok' : 'err');
    document.getElementById('persist-badge').textContent = d.persistence;
    document.getElementById('upstream-badge').textContent = 'UPSTREAM: ' + d.upstream;

    const f = d.finops;
    document.getElementById('budget-val').textContent =
      f.remaining_tokens.toLocaleString() + ' / ' + f.spend_cap_tokens.toLocaleString();
    document.getElementById('budget-sub').textContent =
      `Consumed: ${f.consumed_tokens.toLocaleString()} • ` +
      `Reserved: ${f.reserved_tokens.toLocaleString()} • ` +
      `Requests: ${f.total_requests}`;
    const pct = f.spend_cap_tokens > 0
      ? Math.min(100, Math.round((f.consumed_tokens / f.spend_cap_tokens) * 100))
      : 0;
    document.getElementById('budget-bar').style.width = pct + '%';

    document.getElementById('overdraft-val').textContent = '$' + Number(f.overdraft_amount || 0).toFixed(2);
    document.getElementById('breach-sub').textContent = 'Ceiling breaches: ' + (f.ceiling_breaches || 0);

    document.getElementById('tuple-val').textContent = d.pending_tuples;
    document.getElementById('tuple-sub').textContent =
      `Pending: ${d.pending_tuples} • Leased: ${d.leased_tuples} • ` +
      `Completed: ${d.completed_tuples} • Failed: ${d.failed_tuples || 0}`;

    document.getElementById('actor-val').textContent = d.actors.actors_total;
    document.getElementById('actor-sub').textContent =
      `Running: ${d.actors.actors_running} • Tripped: ${d.actors.actors_tripped}`;

    const tb = document.getElementById('tuples-body');
    if (!d.recent_tuples || d.recent_tuples.length === 0) {
      renderEmptyRow(tb, 'No tuples recorded yet');
    } else {
      renderTupleRows(tb, d.recent_tuples);
    }
  } catch (e) {
    document.getElementById('status-badge').textContent = 'OFFLINE';
  }
}

async function sendTest() {
  const statusEl = document.getElementById('req-status');
  const box = document.getElementById('resp-box');
  statusEl.textContent = 'Sending...';
  try {
    const headers = {
      'Content-Type': 'application/json',
      'X-Modus-Sector': document.getElementById('sector').value || 'inference',
      ...authHeaders(),
    };
    const res = await fetch('/v1/chat/completions', {
      method: 'POST',
      headers,
      body: JSON.stringify({
        model: 'modus-auto',
        max_tokens: Number(document.getElementById('max_tokens').value || 120),
        messages: [{ role: 'user', content: document.getElementById('prompt').value }]
      })
    });
    const data = await res.json();
    statusEl.textContent = 'HTTP ' + res.status;
    box.textContent = JSON.stringify(data, null, 2);
    refresh();
  } catch (err) {
    statusEl.textContent = 'Error';
    box.textContent = String(err);
  }
}

refresh();
setInterval(refresh, 2000);
</script>
</body>
</html>
"""
