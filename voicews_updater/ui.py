"""Single-page Chinese UI, embedded so it works fully offline."""

HTML_TEMPLATE = """<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="updater-token" content="__TOKEN__">
<title>机器人语音系统更新</title>
<style>
* { box-sizing: border-box;}
body { margin: 0; font-family: "Noto Sans CJK SC", "Microsoft YaHei", sans-serif;
background: #10151d; color: #f2f5f9;}
.wrap { max-width: 860px; margin: 0 auto; padding: 20px 16px 40px;}
header { display: flex; align-items: center; gap: 12px; flex-wrap: wrap;}
h1 { font-size: 30px; margin: 8px 0;}
.badge { background: #1e6fd9; color: #fff; border-radius: 999px;
padding: 6px 14px; font-size: 16px;}
.badge.mode { background: #8a5a00;}
.card { background: #1a2230; border: 1px solid #2c3a4f; border-radius: 16px;
padding: 20px; margin: 16px 0; font-size: 19px; line-height: 1.9;}
.card b { color: #9fc3ff; font-weight: 600;}
.ok { color: #4ade80;}.warn { color: #fbbf24;}.bad { color: #f87171;}
button { font-family: inherit; cursor: pointer; border: 0; border-radius: 14px;
min-height: 56px; padding: 14px 22px; font-size: 20px;}
button:disabled { opacity:.45; cursor: not-allowed;}
#btn-update { width: 100%; min-height: 84px; font-size: 30px; font-weight: 700;
background: #16a34a; color: #fff; margin: 8px 0 16px;}
.row { display: flex; gap: 12px; flex-wrap: wrap;}
.row button { flex: 1 1 240px; background: #263449; color: #f2f5f9;}
#btn-rollback { background: #4a2c14; color: #ffd9ae;}
.local { display: flex; gap: 12px; margin-top: 12px; flex-wrap: wrap;}
.local input { flex: 1 1 320px; min-height: 56px; font-size: 18px; padding: 10px 14px;
border-radius: 12px; border: 1px solid #2c3a4f;
background: #0d1219; color: #f2f5f9;}
.progress-wrap { margin: 20px 0 6px;}
.bar { height: 26px; background: #263449; border-radius: 999px; overflow: hidden;}
.bar > div { height: 100%; width: 0%; background: #22c55e; transition: width.4s;}
#stage { font-size: 22px; margin-top: 10px;}
#result { display: none; border-radius: 16px; padding: 20px; font-size: 24px;
line-height: 1.6; margin: 16px 0;}
#result.success { display: block; background: #14532d;}
#result.failure { display: block; background: #7f1d1d;}
#result.rolled { display: block; background: #713f12;}
details { margin-top: 22px; background: #141b27; border-radius: 14px; padding: 14px 18px;}
summary { font-size: 19px; cursor: pointer; min-height: 40px;}
#logs { white-space: pre-wrap; word-break: break-all; font-size: 14px;
max-height: 320px; overflow: auto; color: #b8c4d6;}
.foot { display: flex; gap: 12px; flex-wrap: wrap; margin-top: 14px;}
.foot a,.foot button { font-size: 17px; min-height: 48px;}
.foot a { color: #9fc3ff; align-self: center;}
select { min-height: 56px; font-size: 18px; border-radius: 12px; padding: 8px;
background: #0d1219; color: #f2f5f9; border: 1px solid #2c3a4f;}
.conn-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(180px, 1fr));
gap: 12px; margin-top: 10px;}
.conn-grid label { display: block; font-size: 16px; color: #b8c4d6; margin-bottom: 6px;}
.conn-grid input, .conn-grid select { width: 100%; min-height: 56px; font-size: 19px;
padding: 10px 14px; border-radius: 12px; border: 1px solid #2c3a4f;
background: #0d1219; color: #f2f5f9;}
.conn-grid input:disabled, .conn-grid select:disabled { opacity: .55;}
#btn-connect { background: #1e6fd9; color: #fff; font-weight: 700;}
#btn-disconnect { background: #4a2c14; color: #ffd9ae;}
.conn-actions { display: flex; gap: 12px; margin-top: 14px; flex-wrap: wrap;}
.conn-actions button { flex: 1 1 200px;}
#conn-status { font-size: 20px;}
.conn-note { font-size: 15px; color: #93a5bd; line-height: 1.6;}
#btn-verify { background: #155e75; color: #cffafe; font-weight: 700;}
#verify-panel { display: none;}
#verify-panel h2 { font-size: 24px; margin: 4px 0 10px;}
.verify-overall { font-size: 22px; font-weight: 700;}
.verify-cat { font-size: 16px; color: #9fc3ff; margin: 16px 0 6px;
text-transform: uppercase; letter-spacing: .04em;}
.verify-item { border-top: 1px solid #2c3a4f; padding: 10px 0; font-size: 17px;
line-height: 1.55;}
.verify-item .st { font-weight: 800; margin-right: 8px;}
.st-PASS { color: #4ade80;} .st-WARN { color: #fbbf24;}
.st-FAIL { color: #f87171;} .st-SKIPPED { color: #93a5bd;}
.verify-detail { color: #b8c4d6; font-size: 15px;}
.verify-fix { color: #ffd9ae; font-size: 15px;}
</style>
</head>
<body>
<div class="wrap">
<header>
<h1>机器人语音系统更新</h1>
<span class="badge" id="profile">机型：-</span>
<span class="badge mode" id="mode" style="display:none"></span>
</header>

<div class="card" id="conn-card">
<div>更新服务器：<b id="conn-status">未连接</b></div>
<div class="conn-grid">
<div><label for="conn-preset">选择服务器 IP</label>
<select id="conn-preset"></select></div>
<div><label for="conn-host">服务器 IP / 主机名</label>
<input id="conn-host" type="text" inputmode="decimal" autocomplete="off"
placeholder="例如 192.0.2.10"></div>
<div><label for="conn-user">用户名</label>
<input id="conn-user" type="text" autocomplete="off" value="ubuntu"></div>
<div><label for="conn-port">端口</label>
<input id="conn-port" type="number" min="1" max="65535" value="22"></div>
<div><label for="conn-password">服务器密码</label>
<input id="conn-password" type="password" autocomplete="current-password"
placeholder="输入密码连接（不保存）"></div>
</div>
<div class="conn-actions">
<button id="btn-connect">连接服务器</button>
<button id="btn-disconnect" disabled>断开连接</button>
</div>
<div class="conn-note">密码只用于建立一条连接，之后检查与下载都复用这条连接，
不会保存密码，也不需要配置密钥。连接失效时重新输入密码连接即可；
不用服务器时也可以直接用下方 U 盘/本地目录更新。</div>
</div>

<div class="card" id="status-card">
<div>当前版本：<b id="cur">检查中…</b></div>
<div>运行状态：<b id="service">-</b></div>
<div>导览状态：<b id="tour">-</b></div>
<div>服务器版本：<b id="latest">检查中…</b></div>
<div>磁盘剩余：<b id="disk">-</b></div>
</div>

<div id="result"></div>

<button id="btn-update" disabled>一键更新到最新版本</button>
<div class="row">
<button id="btn-check">重新检查更新</button>
<button id="btn-verify">系统巡检</button>
<button id="btn-rollback" disabled>回滚到上一版本</button>
</div>
<div class="local">
<input id="local-path" type="text" placeholder="U 盘/本地更新目录路径，例如 /media/hoson/USB/voicews-release">
<button id="btn-local" style="background:#263449;color:#f2f5f9">从 U 盘/本地目录更新</button>
</div>
<div class="local" id="backup-row" style="display:none">
<select id="backup-select" aria-label="选择备份"></select>
</div>

<div class="progress-wrap">
<div class="bar"><div id="bar-fill"></div></div>
<div id="stage">待命</div>
</div>

<div class="card" id="verify-panel">
<h2>系统巡检报告</h2>
<div class="verify-overall" id="verify-overall"></div>
<div id="verify-items"></div>
<div class="foot">
<button id="btn-verify-export" style="background:#263449;color:#f2f5f9">导出巡检报告 JSON</button>
</div>
<div class="conn-note">巡检为只读检查，不重启服务、不修改配置。更新后自动巡检中，
只有核心项（运行依赖、语音服务、核心进程、8091 探活）失败才会自动回滚；
非核心问题（如热点、内核锁、导航未起）会标红提示但不会回滚。</div>
</div>

<details>
<summary>查看详细日志</summary>
<div id="logs"></div>
<div class="foot">
<button id="btn-copy" style="background:#263449;color:#f2f5f9">复制日志</button>
<a href="/api/logs" download="voicews-updater-diagnostics.txt">导出诊断日志</a>
</div>
</details>
</div>
<script>
const token = document.querySelector('meta[name="updater-token"]').content;
let last = null;
let connInitialized = false;
const $ = id => document.getElementById(id);

async function post(path, body) {
const resp = await fetch(path, {
method: 'POST',
headers: {'Content-Type': 'application/json', 'X-Updater-Token': token},
body: JSON.stringify(body || {})
});
const data = await resp.json().catch(() => ({}));
if (!resp.ok) alert(data.error || ('操作失败（' + resp.status + '）'));
if (data.state) render(data);
return data;
}

function applyPreset(preset) {
$('conn-host').value = preset.host;
$('conn-user').value = preset.user;
$('conn-port').value = preset.port;
}

function fmtDisk(bytes) {
if (bytes == null) return '-';
return (bytes / 1073741824).toFixed(1) + ' GB';
}

function render(s) {
last = s;
$('profile').textContent = '机型：' + s.profile_label;
if (s.mode!== 'normal') {
$('mode').style.display = '';
$('mode').textContent = s.mode === 'mock'
? '模拟模式（' + s.mock_scenario + '）': '沙箱演练模式';
}
$('cur').textContent = s.current_version
? s.current_version + (s.current_commit? '（commit ' + s.current_commit + '）': '')
: '未检测到已安装版本';
$('service').innerHTML = s.service.active
? '<span class="ok">● ' + s.service.label + '</span>'
: '<span class="warn">○ ' + s.service.label + '</span>';
const tourClass = (s.tour.status === 'busy' || s.tour.status === 'paused')? 'bad'
: (s.tour.status === 'unknown'? 'warn': 'ok');
$('tour').innerHTML = '<span class="' + tourClass + '">' + s.tour.label + '</span>';
if (s.latest) {
let text = s.latest.version;
if (s.latest.uploaded_at) text += '（' + s.latest.uploaded_at + '）';
if (s.latest.wakeword) text += ' 唤醒词：' + s.latest.wakeword;
text += s.update_available? ' ': ' ';
$('latest').innerHTML = '<span class="' + (s.update_available? 'warn': 'ok') + '">' + text + '</span>';
} else {
$('latest').innerHTML = '<span class="warn">' + (s.latest_error || '尚未检查') + '</span>';
}
$('disk').textContent = fmtDisk(s.disk_free_bytes);

const conn = s.connection || {connected: false, presets: []};
const connStatus = $('conn-status');
connStatus.innerHTML = conn.connected
? '<span class="ok">● ' + conn.label + '</span>'
: '<span class="warn">○ ' + conn.label + '</span>';
const presetSel = $('conn-preset');
if (!connInitialized) {
connInitialized = true;
presetSel.innerHTML = '';
const manual = document.createElement('option');
manual.value = '';
manual.textContent = (conn.presets && conn.presets.length)
? '手动输入…' : '（无预置，手动输入）';
presetSel.appendChild(manual);
(conn.presets || []).forEach((preset, idx) => {
const opt = document.createElement('option');
opt.value = String(idx);
opt.textContent = preset.user + '@' + preset.host + ':' + preset.port;
presetSel.appendChild(opt);
});
if (conn.presets && conn.presets.length) {
presetSel.value = '0';
applyPreset(conn.presets[0]);
} else {
$('conn-user').value = conn.default_user || 'ubuntu';
$('conn-port').value = conn.default_port || 22;
}
if (conn.host) $('conn-host').value = conn.host;
if (conn.user) $('conn-user').value = conn.user;
if (conn.port) $('conn-port').value = conn.port;
}
const connBusy = s.busy;
$('btn-connect').disabled = connBusy || conn.connected;
$('btn-connect').textContent = conn.connected ? '已连接服务器' : '连接服务器';
$('btn-disconnect').disabled = connBusy || !conn.connected;
['conn-preset','conn-host','conn-user','conn-port','conn-password']
.forEach(id => { $(id).disabled = connBusy || conn.connected; });

const busy = s.busy;
const tourBusy = s.tour.status === 'busy' || s.tour.status === 'paused';
const btn = $('btn-update');
const needsConn = s.connection && s.connection.required && !s.connection.connected
&& !(s.latest && s.latest.source === 'local');
btn.disabled = busy || tourBusy ||!s.latest || needsConn;
btn.textContent = tourBusy? '导览进行中，暂不能更新'
: (needsConn? '请先连接更新服务器（或用 U 盘更新）'
: (!s.latest? '暂无可用新版本（可用 U 盘更新）'
: (s.update_available? '一键更新到最新版本': '重新安装当前版本（修复）')));
$('btn-check').disabled = busy;
$('btn-verify').disabled = busy || s.verify_running;
$('btn-verify').textContent = s.verify_running ? '巡检中…' : '系统巡检';
renderVerify(s);
$('btn-local').disabled = busy || tourBusy;
$('btn-rollback').disabled = busy ||!s.backups.length;

const sel = $('backup-select');
const prev = sel.value;
sel.innerHTML = '';
s.backups.forEach(b => {
const opt = document.createElement('option');
opt.value = b.name;
opt.textContent = '备份：' + (b.version || b.name);
sel.appendChild(opt);
});
if (prev) sel.value = prev;
$('backup-row').style.display = s.backups.length > 1? '': 'none';

$('bar-fill').style.width = s.progress + '%';
$('stage').textContent = s.stage_label + ' · ' + s.progress + '%'
+ (s.message? ' — ' + s.message: '');

const result = $('result');
if (s.state === 'SUCCEEDED') { result.className = 'success'; result.textContent = s.message;}
else if (s.state === 'FAILED') { result.className = 'failure'; result.textContent = s.error || s.message;}
else if (s.state === 'ROLLED_BACK') { result.className = 'rolled'; result.textContent = s.error || s.message;}
else { result.className = ''; result.style.display = 'none';}
if (['SUCCEEDED','FAILED','ROLLED_BACK'].includes(s.state)) result.style.display = 'block';

$('logs').textContent = s.logs.join('\\n');
$('logs').scrollTop = $('logs').scrollHeight;
}

const VERIFY_CATS = {
base_environment: 'A 基础环境与目录权限',
runtime_dependencies: 'B 运行依赖',
version_service_process: 'C 版本、服务与核心进程',
ports_audio_api: 'D 端口与 8091 音频接口',
tour_ros: 'E 导览链路与 ROS 服务',
audio_cloud: 'F 音频、唤醒与云端连通',
network_kernel: 'G 热点、驱动与内核防护'
};

function renderVerify(s) {
const panel = $('verify-panel');
const report = s.verify_report;
if (!report && !s.verify_running) { panel.style.display = 'none'; return; }
panel.style.display = 'block';
const overall = $('verify-overall');
if (s.verify_running && !report) {
overall.textContent = '正在巡检，请稍候…';
$('verify-items').innerHTML = '';
return;
}
if (!report) return;
const counts = report.counts || {};
overall.innerHTML = '';
const span = document.createElement('span');
span.className = 'st-' + report.overall_status;
span.textContent = '总体：' + report.overall_status;
overall.appendChild(span);
overall.appendChild(document.createTextNode(
'（PASS ' + (counts.pass || 0) + ' / WARN ' + (counts.warn || 0) +
' / FAIL ' + (counts.fail || 0) + ' / SKIPPED ' + (counts.skipped || 0) +
'）' + (s.verify_running ? ' 正在重新巡检…' : '')));
const box = $('verify-items');
box.innerHTML = '';
let category = null;
(report.checks || []).forEach(check => {
if (check.category !== category) {
category = check.category;
const head = document.createElement('div');
head.className = 'verify-cat';
head.textContent = VERIFY_CATS[category] || category;
box.appendChild(head);
}
const item = document.createElement('div');
item.className = 'verify-item';
const st = document.createElement('span');
st.className = 'st st-' + check.status;
st.textContent = check.id + ' ' + check.status;
item.appendChild(st);
item.appendChild(document.createTextNode(check.name + '：' + check.summary));
if (check.detail) {
const detail = document.createElement('div');
detail.className = 'verify-detail';
detail.textContent = check.detail;
item.appendChild(detail);
}
if (check.fix_hint) {
const fix = document.createElement('div');
fix.className = 'verify-fix';
fix.textContent = '修复建议：' + check.fix_hint +
(check.requires_sudo ? '（需 sudo）' : '');
item.appendChild(fix);
}
box.appendChild(item);
});
}

async function refresh() {
try {
const resp = await fetch('/api/status');
render(await resp.json());
} catch (e) { /* server restarting */}
}

$('conn-preset').onchange = () => {
const presets = (last && last.connection && last.connection.presets) || [];
const idx = $('conn-preset').value;
if (idx !== '' && presets[Number(idx)]) applyPreset(presets[Number(idx)]);
};
$('btn-connect').onclick = async () => {
const host = $('conn-host').value.trim();
const password = $('conn-password').value;
if (!host) { alert('请先选择或填写服务器 IP'); return; }
if (!password) { alert('请输入服务器密码'); return; }
$('btn-connect').disabled = true;
$('btn-connect').textContent = '正在连接…';
try {
const data = await post('/api/connect', {
host: host,
user: $('conn-user').value.trim() || 'ubuntu',
port: Number($('conn-port').value || 22),
password: password
});
if (data && data.connection && data.connection.connected) post('/api/check');
} finally {
$('conn-password').value = '';
}
};
$('conn-password').addEventListener('keydown', ev => {
if (ev.key === 'Enter') $('btn-connect').click();
});
$('btn-disconnect').onclick = () => post('/api/disconnect');
$('btn-check').onclick = () => post('/api/check');
$('btn-verify').onclick = () => post('/api/verify');
$('btn-verify-export').onclick = () => {
if (!last || !last.verify_report) { alert('尚未运行巡检'); return; }
const blob = new Blob([JSON.stringify(last.verify_report, null, 2)],
{type: 'application/json'});
const a = document.createElement('a');
a.href = URL.createObjectURL(blob);
a.download = 'voicews-updater-verify.json';
a.click();
URL.revokeObjectURL(a.href);
};
$('btn-update').onclick = () => {
if (confirm('更新过程约需 1～3 分钟，期间机器人语音将暂时停止，更新完成后自动恢复并校验。是否继续？'))
post('/api/update', {source: 'remote'});
};
$('btn-local').onclick = () => {
const path = $('local-path').value.trim();
if (!path) { alert('请先填写 U 盘/本地更新目录的路径'); return;}
if (confirm('将从本地目录更新，期间机器人语音将暂时停止。是否继续？'))
post('/api/update', {source: 'local', local_path: path});
};
$('btn-rollback').onclick = () => {
if (confirm('确定要回滚到上一版本吗？期间机器人语音将暂时停止。'))
post('/api/rollback', {backup: $('backup-select').value || null});
};
$('btn-copy').onclick = async () => {
try { await navigator.clipboard.writeText($('logs').textContent); alert('日志已复制');}
catch (e) { alert('复制失败，请使用导出诊断日志');}
};

refresh().then(() => { if (last && last.state === 'IDLE') post('/api/check');});
try {
const events = new EventSource('/api/events');
events.onmessage = ev => render(JSON.parse(ev.data));
events.onerror = () => setInterval(refresh, 3000);
} catch (e) { setInterval(refresh, 2000);}
</script>
</body>
</html>
"""


def render_html(token: str) -> str:
    return HTML_TEMPLATE.replace("__TOKEN__", token)
