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
</style>
</head>
<body>
<div class="wrap">
<header>
<h1>机器人语音系统更新</h1>
<span class="badge" id="profile">机型：-</span>
<span class="badge mode" id="mode" style="display:none"></span>
</header>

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

const busy = s.busy;
const tourBusy = s.tour.status === 'busy' || s.tour.status === 'paused';
const btn = $('btn-update');
btn.disabled = busy || tourBusy ||!s.latest;
btn.textContent = tourBusy? '导览进行中，暂不能更新'
: (!s.latest? '未连接更新服务器（可用 U 盘更新）'
: (s.update_available? '一键更新到最新版本': '重新安装当前版本（修复）'));
$('btn-check').disabled = busy;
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

async function refresh() {
try {
const resp = await fetch('/api/status');
render(await resp.json());
} catch (e) { /* server restarting */}
}

$('btn-check').onclick = () => post('/api/check');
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
