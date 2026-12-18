'use strict';
const $ = id => document.getElementById(id);
let token = sessionStorage.getItem('cad-monitor-token'), account = '', mode = 'tasks', offset = 0;
let session = 0, detailsRequest = 0, appliedRange = '';
const pageSize = 30;
const labels = {pending:'等待执行',planning:'规划中',running:'执行中',waiting_confirmation:'待确认',cancelling:'取消中',succeeded:'成功',failed:'失败',cancelled:'已取消',timed_out:'超时',started:'未结束',truncated:'输出截断'};
const number = value => value == null ? '未知' : Number(value).toLocaleString('zh-CN');
const date = value => value ? new Date(value).toLocaleString('zh-CN') : '—';
const duration = value => value == null ? '未知' : `${(Number(value)/1000).toFixed(1)} s`;
function showError(error) {
  $('error').textContent = error.name === 'TimeoutError' ? '请求超时，请重试'
    : error instanceof TypeError ? '无法连接监控服务，请检查网络后重试' : error.message || '读取失败，请重试';
  $('error').hidden = false;
}

async function api(path, options={}) {
  const owner = session;
  const response = await fetch(path, {
    ...options, signal: AbortSignal.timeout(20000),
    headers: {...options.headers,...(token ? {Authorization: 'Bearer ' + token} : {})},
  });
  const body = await response.json().catch(() => null);
  if (owner !== session) return;
  if (!response.ok) {
    const message = typeof body?.detail === 'string' ? body.detail : '请求失败 (' + response.status + ')';
    if (token && [401,403].includes(response.status)) {
      logout();
      showError(Error('登录已过期或没有访问权限，请重新登录'));
      return;
    }
    throw Error(message);
  }
  if (!body) throw Error('未收到有效数据，请重试');
  return body;
}

function logout() {
  session++;
  detailsRequest++;
  token = null;
  sessionStorage.removeItem('cad-monitor-token');
  $('dashboard').hidden = $('logout').hidden = $('error').hidden = true;
  $('login').hidden = false;
  $('login-form').reset();
  $('login-form').querySelector('button').disabled = false;
  $('clear-account').hidden = true;
  $('details-title').textContent = '全部账号明细';
  for (const id of ['stats','accounts','details','detail-head','coverage','page','updated','detail-state']) {
    $(id).replaceChildren();
  }
  appliedRange = account = '';
  offset = 0;
  setMode('tasks');
}

function range() {
  const start=new Date(`${$('start').value}T00:00:00`), end=new Date(`${$('end').value}T00:00:00`);end.setDate(end.getDate()+1);
  if(!Number.isFinite(start.getTime())||!Number.isFinite(end.getTime())||start>=end) throw Error('请选择有效的日期范围');
  return new URLSearchParams({start:start.toISOString(),end:end.toISOString()});
}
function row(parent, values) { const tr=document.createElement('tr');for(const value of values){const td=document.createElement('td');if(value instanceof Node)td.append(value);else td.textContent=String(value);tr.append(td);}parent.append(tr); }
function status(value) { const span=document.createElement('span');span.textContent=labels[value]||value;span.className=['failed','timed_out','truncated'].includes(value)?'bad':value==='succeeded'?'good':'';return span; }
function details(value) { const el=document.createElement('details'), title=document.createElement('summary'), text=document.createElement('code');title.textContent='查看详情';text.textContent=JSON.stringify(value,null,2);el.append(title,text);return el; }
function setMode(next) {
  mode = next;
  for (const tab of ['tasks','calls']) $(tab + '-tab').setAttribute('aria-pressed',String(tab === mode));
}

function selectAccount(id, name) {
  account = id;
  offset = 0;
  $('details-title').textContent = account ? name + ' · 使用明细' : '全部账号明细';
  $('clear-account').hidden = !account;
  for (const button of $('accounts').querySelectorAll('button')) {
    button.setAttribute('aria-pressed',String(button.dataset.account === account));
  }
  loadDetails();
}

function renderDetails(data) {
  const heads=mode==='tasks'?['账号','任务类型','状态','创建时间','结束时间','错误码','详情']:['账号','模型 / 服务','阶段','结果','输入 / 输出 Token','总 Token','耗时','开始时间','详情'];
  const tr=document.createElement('tr');for(const h of heads){const th=document.createElement('th');th.textContent=h;tr.append(th);}$('detail-head').append(tr);
  for(const item of data.items)row($('details'),mode==='tasks'?[item.name||item.account,item.kind,status(item.status),date(item.created_at),date(item.completed_at),item.error_code||'—',details(item)]:[item.name||item.account,`${item.model} / ${item.provider}`,item.activity_type||'直接调用',status(item.status),`${number(item.prompt_tokens)} / ${number(item.completion_tokens)}`,number(item.total_tokens),duration(item.duration_ms),date(item.started_at),details(item)]);
  if(!data.items.length)row($('details'),['此范围内没有记录']);
  $('prev').disabled = offset === 0;
  $('next').disabled = data.items.length < pageSize || offset + data.items.length >= Number(data.items[0]?.total_rows || 0);
  $('page').textContent = '第 ' + (offset / pageSize + 1) + ' 页';
}

async function loadDetails() {
  const request = ++detailsRequest;
  $('prev').disabled = $('next').disabled = true;
  $('page').textContent = '';
  $('details').replaceChildren();
  $('detail-head').replaceChildren();
  if (!appliedRange) return;
  $('detail-state').textContent = '正在读取明细…';
  const query = new URLSearchParams(appliedRange);
  if (account) query.set('account',account);
  query.set('offset',offset);
  query.set('limit',pageSize);
  try {
    const data = await api('api/monitor/' + mode + '?' + query);
    if (request !== detailsRequest) return;
    if (!Array.isArray(data?.items)) throw Error('未收到完整明细');
    renderDetails(data);
    $('detail-state').textContent = '';
  } catch (error) {
    if (request !== detailsRequest) return;
    $('detail-state').textContent = '明细读取失败 ';
    const retry = document.createElement('button');
    retry.textContent = '重试';
    retry.onclick = loadDetails;
    $('detail-state').append(retry);
  }
}

function renderAccounts(all, firstCall) {
  const sum = key => all.reduce((total, item) => total + Number(item[key] || 0), 0);
  const stats = [
    ['有活动的账号', all.filter(x => x.tasks || x.calls).length],
    ['任务总数', sum('tasks')],
    ['模型调用次数', sum('calls')],
    ['已知总 Token', all.some(x => x.total_tokens != null) ? sum('total_tokens') : null],
  ];
  for (const [label, value] of stats) {
    const card = document.createElement('div'), strong = document.createElement('strong');
    card.textContent = label;
    strong.textContent = number(value);
    card.append(strong);
    $('stats').append(card);
  }
  for (const item of all) {
    const button = document.createElement('button');
    button.textContent = item.name || item.account;
    button.dataset.account = item.account;
    button.setAttribute('aria-pressed',String(item.account === account));
    button.onclick = () => selectAccount(item.account, button.textContent);
    row($('accounts'), [
      button, number(item.tasks), number(item.succeeded) + ' / ' + number(item.failed),
      number(item.active) + ' / ' + number(item.cancelled), number(item.calls),
      number(item.call_failures) + ' / ' + number(item.truncated),
      number(item.prompt_tokens) + ' / ' + number(item.completion_tokens), number(item.total_tokens),
      number(item.unknown_usage_calls), duration(item.avg_duration_ms), date(item.last_used_at),
    ]);
  }
  if (!all.length) row($('accounts'),['尚无账号记录']);
  $('coverage').textContent = firstCall
    ? '模型调用记录始于 ' + date(firstCall) + '。此前任务可查询，历史用量未知。'
    : '尚无模型调用记录。任务历史可查询，历史 Token 用量未知。';
}

async function refresh() {
  const owner = session;
  $('login').hidden = true;
  $('dashboard').hidden = $('logout').hidden = false;
  $('error').hidden = true;
  $('updated').textContent = '正在读取数据…';
  for (const id of ['refresh','start','end','prev','next']) $(id).disabled = true;
  for (const id of ['stats','accounts','details','detail-head','page','coverage','detail-state']) $(id).replaceChildren();
  detailsRequest++;
  appliedRange = '';
  offset = 0;
  try {
    const period = range().toString();
    const data = await api('api/monitor/accounts?' + period);
    if (session !== owner) return;
    if (!Array.isArray(data?.accounts)) throw Error('账号列表不完整，请重试');
    appliedRange = period;
    renderAccounts(data.accounts,data.first_recorded_call);
    $('updated').textContent = '概览更新于 ' + date(new Date());
    if (account && !data.accounts.some(item => item.account === account)) selectAccount('','');
    else loadDetails();
  } catch (error) {
    if (session !== owner) return;
    $('updated').textContent = '未更新，请刷新重试';
    showError(error);
  } finally {
    if (session === owner) for (const id of ['refresh','start','end']) $(id).disabled = false;
  }
}

$('login-form').onsubmit = async event => {
  event.preventDefault();
  const button = event.target.querySelector('button');
  button.disabled = true;
  $('error').hidden = true;
  try {
    const data = await api('api/auth/login/password', {
      method: 'POST', headers: {'Content-Type':'application/json'},
      body: JSON.stringify(Object.fromEntries(new FormData(event.target))),
    });
    if (!data?.user?.is_admin) throw Error('仅平台管理员可访问监控面板');
    if (!data.token) throw Error('登录状态未确认，请重试');
    session++;
    token = data.token;
    sessionStorage.setItem('cad-monitor-token',token);
    event.target.reset();
    await refresh();
  } catch(error) { showError(error); }
  finally { button.disabled = false; }
};
$('logout').onclick = logout;
$('refresh').onclick = refresh;
for (const id of ['start','end']) $(id).oninput = () => {
  $('updated').textContent = '筛选日期已更改，刷新后生效';
};
$('clear-account').onclick = () => selectAccount('','');
for (const tab of ['tasks','calls']) $(tab + '-tab').onclick = () => {
  setMode(tab);
  offset = 0;
  loadDetails();
};
$('prev').onclick = () => { offset = Math.max(0,offset - pageSize); loadDetails(); };
$('next').onclick = () => { offset += pageSize; loadDetails(); };
function localDay(d){return `${d.getFullYear()}-${String(d.getMonth()+1).padStart(2,'0')}-${String(d.getDate()).padStart(2,'0')}`;}
const today=new Date(), start=new Date();start.setDate(start.getDate()-6);$('start').value=localDay(start);$('end').value=localDay(today);if(token)refresh();
