"""Self-contained admin dashboard (no build step, no external assets)."""

ADMIN_HTML = r"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>claudebridge</title>
<style>
  :root{
    --bg:#0e0f11; --panel:#16181c; --panel-2:#1c1f24; --line:#2a2e36;
    --text:#e8eaed; --muted:#9aa1ac; --accent:#d97757; --ok:#4bb674;
    --warn:#e0b04b; --err:#e06c6c; --radius:12px;
  }
  @media (prefers-color-scheme: light){
    :root{--bg:#f6f6f4;--panel:#fff;--panel-2:#f1f1ee;--line:#e2e2dc;--text:#1b1c1e;--muted:#6a7078}
  }
  *{box-sizing:border-box}
  body{margin:0;background:var(--bg);color:var(--text);
    font:14px/1.5 ui-sans-serif,-apple-system,"Segoe UI",Roboto,sans-serif;padding:28px}
  .wrap{max-width:1040px;margin:0 auto;display:flex;flex-direction:column;gap:18px}
  header{display:flex;align-items:center;justify-content:space-between;gap:12px;flex-wrap:wrap}
  h1{font-size:18px;margin:0;font-weight:600;letter-spacing:-.01em}
  h1 span{color:var(--accent)}
  .sub{color:var(--muted);font-size:12px;margin-top:2px}
  .pills{display:flex;gap:8px;flex-wrap:wrap}
  .pill{background:var(--panel);border:1px solid var(--line);border-radius:999px;
    padding:5px 12px;font-size:12px;color:var(--muted);display:flex;gap:6px;align-items:center}
  .pill b{color:var(--text);font-weight:600}
  .dot{width:7px;height:7px;border-radius:50%;background:var(--ok)}
  .dot.warn{background:var(--warn)} .dot.err{background:var(--err)} .dot.mut{background:var(--muted)}
  .card{background:var(--panel);border:1px solid var(--line);border-radius:var(--radius);overflow:hidden}
  .card h2{font-size:12px;text-transform:uppercase;letter-spacing:.08em;color:var(--muted);
    margin:0;padding:14px 16px;border-bottom:1px solid var(--line);display:flex;
    justify-content:space-between;align-items:center;font-weight:600}
  .card .body{padding:14px 16px}
  table{width:100%;border-collapse:collapse;font-size:13px}
  th{text-align:left;font-weight:500;color:var(--muted);font-size:11px;text-transform:uppercase;
    letter-spacing:.06em;padding:0 10px 8px 0;border-bottom:1px solid var(--line)}
  td{padding:10px 10px 10px 0;border-bottom:1px solid var(--line);vertical-align:middle}
  tr:last-child td{border-bottom:none}
  .name{font-weight:600}
  .tiny{font-size:11px;color:var(--muted)}
  .badge{font-size:11px;padding:2px 8px;border-radius:999px;border:1px solid var(--line);
    background:var(--panel-2);color:var(--muted);white-space:nowrap}
  .badge.ok{color:var(--ok);border-color:color-mix(in oklab,var(--ok) 40%,transparent)}
  .badge.limited,.badge.error{color:var(--warn);border-color:color-mix(in oklab,var(--warn) 40%,transparent)}
  .badge.needs_login{color:var(--err);border-color:color-mix(in oklab,var(--err) 40%,transparent)}
  button{font:inherit;font-size:12px;padding:6px 12px;border-radius:8px;cursor:pointer;
    border:1px solid var(--line);background:var(--panel-2);color:var(--text);transition:.15s}
  button:hover{border-color:var(--muted)}
  button.primary{background:var(--accent);border-color:var(--accent);color:#fff}
  button.primary:hover{filter:brightness(1.08)}
  button.ghost{background:transparent}
  button.danger:hover{color:var(--err);border-color:var(--err)}
  input{font:inherit;font-size:13px;padding:8px 12px;border-radius:8px;border:1px solid var(--line);
    background:var(--panel-2);color:var(--text);outline:none;min-width:180px}
  input:focus{border-color:var(--accent)}
  .row{display:flex;gap:8px;align-items:center;flex-wrap:wrap}
  .empty{padding:22px;text-align:center;color:var(--muted);font-size:13px}
  code{font-family:ui-monospace,SFMono-Regular,Menlo,monospace;font-size:12px;
    background:var(--panel-2);padding:2px 6px;border-radius:5px;border:1px solid var(--line)}
  .log{font-family:ui-monospace,Menlo,monospace;font-size:11.5px;max-height:220px;overflow:auto;color:var(--muted)}
  .log div{padding:3px 0;border-bottom:1px solid var(--line)}
  .log b{color:var(--text)}
  .ok{color:var(--ok)} .warn{color:var(--warn)} .err{color:var(--err)}
  .toast{position:fixed;bottom:20px;right:20px;background:var(--panel);border:1px solid var(--line);
    border-radius:10px;padding:10px 16px;font-size:13px;box-shadow:0 8px 30px rgba(0,0,0,.25);
    opacity:0;transform:translateY(8px);transition:.2s;pointer-events:none}
  .toast.show{opacity:1;transform:none}
  a{color:var(--accent)}
</style>
</head>
<body>
<div class="wrap">
  <header>
    <div>
      <h1>claude<span>bridge</span></h1>
      <div class="sub">Anthropic-compatible endpoint powered by claude.ai web sessions</div>
    </div>
    <div class="pills" id="pills"></div>
  </header>

  <div class="card">
    <h2>Accounts <span class="tiny" id="acct-count"></span></h2>
    <div class="body">
      <div class="row" style="margin-bottom:14px">
        <input id="acct-name" placeholder="account label (e.g. work)">
        <button class="primary" onclick="addAccount()">Add account</button>
        <span class="tiny">opens a real browser window - log in, then it saves itself</span>
      </div>
      <table id="accounts"><thead><tr>
        <th>Name</th><th>Status</th><th>Usage</th><th>Last used</th><th></th>
      </tr></thead><tbody></tbody></table>
      <div id="acct-empty" class="empty" style="display:none">
        No accounts yet. Click <b>Add account</b> and log into claude.ai.
      </div>
    </div>
  </div>

  <div class="card">
    <h2>Models <span class="tiny" id="model-src"></span>
      <button class="ghost" onclick="refreshModels()">Refresh</button></h2>
    <div class="body"><div class="row" id="models"></div></div>
  </div>

  <div class="card">
    <h2>Activity</h2>
    <div class="body"><div class="log" id="log"></div></div>
  </div>

  <div class="card">
    <h2>Connect Claude Code</h2>
    <div class="body tiny" style="line-height:2">
      <div><code>set ANTHROPIC_BASE_URL=http://127.0.0.1:__PORT__</code></div>
      <div><code>set ANTHROPIC_AUTH_TOKEN=__TOKEN__</code></div>
      <div><code>set ANTHROPIC_MODEL=__MODEL__</code></div>
      <div style="margin-top:8px">Backend: <b id="backend"></b> &nbsp;|&nbsp; version <b id="version"></b></div>
    </div>
  </div>
</div>
<div class="toast" id="toast"></div>

<script>
let STATE = null;
let pendingJob = null;

function toast(msg){
  const el = document.getElementById('toast');
  el.textContent = msg; el.classList.add('show');
  clearTimeout(el._t); el._t = setTimeout(()=>el.classList.remove('show'), 2600);
}
function esc(s){ return String(s ?? '').replace(/[&<>"]/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c])); }
function ago(ts){
  if(!ts) return 'never';
  const d = Math.max(0, Date.now()/1000 - ts);
  if(d < 60) return Math.round(d)+'s ago';
  if(d < 3600) return Math.round(d/60)+'m ago';
  if(d < 86400) return Math.round(d/3600)+'h ago';
  return Math.round(d/86400)+'d ago';
}
function dur(sec){
  if(!sec || sec < 1) return '';
  const m = Math.floor(sec/60), s = Math.round(sec%60);
  return m ? m+'m '+(s? s+'s':'') : s+'s';
}

async function api(path, opts){
  const res = await fetch(path, Object.assign({headers:{'content-type':'application/json'}}, opts||{}));
  if(!res.ok){
    let detail = '';
    try { detail = (await res.json()).detail || ''; } catch(e){}
    throw new Error(detail || (path+' -> '+res.status));
  }
  return res.json();
}

function render(){
  const s = STATE; if(!s) return;
  const acc = s.accounts;
  document.getElementById('pills').innerHTML = [
    `<div class="pill"><span class="dot ${acc.summary.usable? '': 'err'}"></span><b>${acc.summary.usable}</b>/${acc.summary.total} accounts ready</div>`,
    `<div class="pill"><span class="dot ${s.stats.errors? 'warn':'mut'}"></span><b>${s.stats.requests}</b> requests</div>`,
    `<div class="pill"><b>${s.stats.tool_calls}</b> tool calls</div>`,
    `<div class="pill"><span class="dot mut"></span>browser <b>${esc(s.backend)}</b></div>`,
  ].join('');
  document.getElementById('acct-count').textContent =
    acc.summary.limited ? `${acc.summary.limited} cooling down` : '';
  document.getElementById('backend').textContent = s.backend;
  document.getElementById('version').textContent = s.version;
  document.getElementById('model-src').textContent = s.models.live ? '(live)' : '(fallback list)';

  const tbody = document.querySelector('#accounts tbody');
  tbody.innerHTML = acc.items.map(a => {
    const cool = a.status === 'limited' && a.cooldown_left ? ' '+dur(a.cooldown_left) : '';
    const quota = a.quota && a.quota.windows && a.quota.windows.length
      ? a.quota.windows.map(w => `<div class="tiny">${esc(w.window)} ${Math.round(w.utilization*100)}% used${w.reset_in ? ' - resets '+dur(w.reset_in) : ''}</div>`).join('')
      : '';
    return `<tr>
      <td><div class="name">${esc(a.name)}</div><div class="tiny">${esc(a.email||a.id)}</div></td>
      <td><span class="badge ${a.status}">${esc(a.status)}${cool}</span>
          ${a.reason? `<div class="tiny" style="margin-top:4px">${esc(a.reason).slice(0,80)}</div>`:''}
          ${quota}</td>
      <td><div>${a.requests} req</div><div class="tiny">${a.input_tokens+a.output_tokens} tok</div></td>
      <td class="tiny">${ago(a.last_used)}</td>
      <td style="text-align:right;white-space:nowrap">
        <button class="ghost" onclick="verify('${a.id}')">Verify</button>
        <button class="ghost" onclick="toggle('${a.id}', ${a.disabled})">${a.disabled? 'Enable':'Disable'}</button>
        <button class="ghost danger" onclick="remove('${a.id}')">Remove</button>
      </td></tr>`;
  }).join('');
  document.getElementById('acct-empty').style.display = acc.items.length ? 'none' : 'block';

  document.getElementById('models').innerHTML = s.models.items.map(m =>
    `<span class="badge ${m.id === s.models.default_id ? 'ok' : ''}" title="${esc(m.description||'')}">${esc(m.display_name)}</span>`
  ).join('');

  document.getElementById('log').innerHTML = (s.recent.length ? s.recent.map(r => {
    const cls = r.event === 'ok' ? 'ok' : (r.event === 'limit' ? 'warn' : 'err');
    const extra = r.event === 'ok'
      ? `${r.mode} · ${r.latency}s${r.tools? ' · tools':''}`
      : esc(r.reason||'');
    return `<div><b class="${cls}">${esc(r.event)}</b> ${esc(r.account||'')} · ${esc(r.session||'').slice(0,28)} · ${extra}</div>`;
  }).join('') : '<div>no activity yet</div>');
}

async function refresh(){
  try { STATE = await api('/admin/api/state'); render(); } catch(e){ console.error(e); }
}

async function addAccount(){
  const input = document.getElementById('acct-name');
  const name = input.value.trim() || ('account-' + (Date.now()%10000));
  try {
    const res = await api('/admin/api/accounts/login', {method:'POST', body: JSON.stringify({name})});
    pendingJob = res.job_id;
    toast('Browser opened - log into claude.ai');
    pollJob();
  } catch(e){ toast('Error: '+e.message); }
}

async function pollJob(){
  if(!pendingJob) return;
  try {
    const res = await api('/admin/api/accounts/login/'+pendingJob);
    if(res.status === 'done'){ pendingJob = null; toast('Account added'); refresh(); return; }
    if(res.status === 'error'){ pendingJob = null; toast('Login failed: '+res.error); return; }
  } catch(e){}
  setTimeout(pollJob, 1500);
}

async function verify(id){
  try { const r = await api('/admin/api/accounts/'+id+'/verify', {method:'POST'}); toast(r.message); refresh(); }
  catch(e){ toast('Error: '+e.message); }
}
async function toggle(id, disabled){
  await api('/admin/api/accounts/'+id+'/disabled', {method:'POST', body: JSON.stringify({disabled: !disabled})});
  refresh();
}
async function remove(id){
  if(!confirm('Remove this account?')) return;
  await api('/admin/api/accounts/'+id, {method:'DELETE'});
  refresh();
}
async function refreshModels(){
  toast('Refreshing models…');
  try { await api('/admin/api/models/refresh', {method:'POST'}); refresh(); toast('Models updated'); }
  catch(e){ toast('Error: '+e.message); }
}

refresh();
setInterval(refresh, 3000);
</script>
</body>
</html>
"""
