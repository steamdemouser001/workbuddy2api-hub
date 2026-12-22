/* Built-in mihomo page: wiring, rendering and localization.

   Run with Node: node tests/_test_mihomo_ui.js
*/
'use strict';

const assert = require('assert');
const {dashboardHtml, dashboardScript} = require('./_dashboard_source.js');
const dom = require('./_dom_stub.js');

const html = dashboardHtml();
const script = dashboardScript();
let checks = 0;
function check(ok, msg){ assert.ok(ok, msg); checks += 1; }

// ---- 1. static wiring ----
check(html.includes('id="pageMihomo"'), '缺少 #pageMihomo 页面');
check(html.includes('id="btnNavMihomo"') && html.includes("switchMainTab('mihomo')"), '缺少 Mihomo 顶部页签');
check(script.includes("'mihomo'") && /MAIN_TABS = \[[^\]]*'mihomo'/.test(script), 'MAIN_TABS 应包含 mihomo');
check(script.includes("var TABS = ['gateway','accounts','tasks','analytics','agents','mihomo','settings','logs']"),
      'head 脚本 TABS 应包含 mihomo');
check(script.includes('accountNodeHtml(a)'), '账号表应显示只读节点列');
check(!script.includes('slotSelectHtml') && !script.includes('autoAssignSlots')
      && !script.includes('PROXY_SLOTS') && !script.includes('loadProxySlots'),
      '代理槽前端代码应已移除');
check(!html.includes('账号代理槽'), '设置页不应再有代理槽区块');
check(script.includes('function loadMihomo(') && script.includes('function renderMihomoAssignments(')
      && script.includes('function testAllMihomoNodes(') && script.includes('function loadMihomoLogs('),
      'Mihomo 管理函数缺失');

// ---- 2. dictionaries ----
const EN = {
  'Mihomo 代理': 'Mihomo proxy',
  '启用内置 mihomo': 'Enable built-in mihomo',
  '订阅管理': 'Subscriptions',
  '账号分配': 'Account assignment',
  '全部直连': 'All direct',
  '节点已分配': 'Node assigned',
};
for(const [zh, en] of Object.entries(EN)){
  const re = new RegExp("'" + zh.replace(/[.*+?^${}()|[\]\\]/g, '\\$&') + "': '" + en.replace(/[.*+?^${}()|[\]\\]/g, '\\$&') + "'");
  check(re.test(html), '英文词典缺少：' + zh);
}
for(const zh of Object.keys(EN)){
  check(html.includes('"' + zh + '":'), '繁体词典缺少：' + zh);
}

// ---- 3. behaviour on the fake DOM ----
const STATUS = {
  enabled: true, running: true, pid: 123, api_ok: true, version: 'v1.19.32',
  binary: {found: true, path: '/usr/local/bin/mihomo'},
  subscriptions: [{id: 'sub-1', name: '机场A', url: 'https://sub.example/x',
    enabled: true, interval_min: 60, format: 'v2ray', updated_at: 1700000000,
    node_count: 1, error: ''}],
  nodes: [{key: 'sub-1::US 01', name: 'US 01', type: 'VMess', sub_id: 'sub-1',
    sub_name: '机场A', delay_ms: 120, exit_ip: '', country: '', country_code: '',
    ip_type: '', isp: '', asn: '', probed_at: 0, assigned: 1}],
  assignments: {'uid-1': 'sub-1::US 01'},
  accounts: [{uid: 'uid-1', nickname: '老王', realm: 'intl', enabled: true,
    node: 'sub-1::US 01', proxy: 'http://127.0.0.1:17901'}],
  port_base: 17901, port_count: 60, api_port: 19091,
  log_path: '/app/accounts/mihomo/mihomo.log',
  config_path: '/app/accounts/mihomo/config.yaml',
};
const CALLS = [];

function reply(payload){
  return Promise.resolve({
    status: 200, ok: true,
    json: () => Promise.resolve(payload),
    text: () => Promise.resolve(JSON.stringify(payload)),
  });
}

dom.installDom({
  confirm: () => true,
  fetch: (url, opts) => {
    const u = String(url);
    let body = null;
    try { body = opts && opts.body ? JSON.parse(opts.body) : null; } catch(e){}
    CALLS.push({url: u, body: body, method: (opts && opts.method) || 'GET'});
    if(u === '/mihomo/status') return reply(STATUS);
    if(u === '/mihomo/logs') return reply({log: 'line1\nline2'});
    if(u === '/mihomo/assign') return reply(STATUS);
    if(u === '/mihomo/save') return reply(STATUS);
    if(u === '/mihomo/test') {
      const results = [{key: 'sub-1::US 01', ok: true, delay_ms: 88, error: ''}];
      return reply({results: results, status: STATUS});
    }
    if(u.indexOf('/accounts') === 0) return reply({accounts: []});
    if(u.indexOf('/usage') === 0) return reply({accounts: [], data: [], rows: []});
    if(u === '/panel/status') return reply({authenticated: true, panel_password_required: true});
    if(u === '/settings') return reply({});
    if(u === '/realm') return reply({current: 'intl'});
    if(u === '/agents/available') return reply({enabled: true});
    return reply({});
  },
});

const api = new Function(script + `
  window.updateUI = updateUI;
  window.toast = toast;
  return {
    loadMihomo, loadMihomoLogs, addMihomoSubRow, saveMihomoSubs,
    assignMihomoAccount, testMihomoNode, clearAllMihomoAssignments,
    subs: () => MIHOMO_SUBS,
    setSub: (i, k, v) => { MIHOMO_SUBS[i][k] = v; },
    status: () => MIHOMO,
  };`)();

(async () => {
  await api.loadMihomo(true);
  const statusHtml = dom.byId('mihomoStatus').innerHTML;
  check(statusHtml.includes('运行中'), '状态区应显示运行中');
  check(statusHtml.includes('v1.19.32'), '状态区应显示版本');
  check(dom.byId('mihomoSubList').innerHTML.includes('机场A'), '订阅表应渲染订阅名称');
  check(dom.byId('mihomoSubList').innerHTML.includes('https://sub.example/x'), '订阅表应渲染订阅地址');
  const nodesHtml = dom.byId('mihomoNodeList').innerHTML;
  check(nodesHtml.includes('US 01') && nodesHtml.includes('120 ms'), '节点表应渲染节点与延迟');
  const assignHtml = dom.byId('mihomoAssignList').innerHTML;
  check(assignHtml.includes('老王'), '账号分配表应渲染账号');
  check(assignHtml.includes('sub-1::US 01'), '账号分配下拉应包含节点 key');

  await api.loadMihomoLogs();
  check(dom.byId('mihomoLog').textContent === 'line1\nline2', '日志窗口应显示日志');

  CALLS.length = 0;
  await api.assignMihomoAccount('uid-1', '');
  const assignCall = CALLS.find(c => c.url === '/mihomo/assign');
  check(assignCall && assignCall.body.uid === 'uid-1' && assignCall.body.node === '',
        '分配请求应提交 uid 与 node');

  CALLS.length = 0;
  api.addMihomoSubRow();
  const subs = api.subs();
  check(subs.length === 2 && subs[1].id === '', '应能新增一行订阅');
  api.setSub(1, 'name', '新机场');
  api.setSub(1, 'url', 'https://new.example/sub');
  await api.saveMihomoSubs();
  const saveCall = CALLS.find(c => c.url === '/mihomo/save');
  check(saveCall && saveCall.body.subscriptions.some(s => s.url === 'https://new.example/sub'),
        '保存订阅应提交订阅列表');

  CALLS.length = 0;
  await api.testMihomoNode('sub-1::US 01');
  const testCall = CALLS.find(c => c.url === '/mihomo/test');
  check(testCall && testCall.body.node === 'sub-1::US 01', '节点测试应提交节点 key');

  CALLS.length = 0;
  await api.clearAllMihomoAssignments();
  const clearCall = CALLS.find(c => c.url === '/mihomo/assign');
  check(clearCall && clearCall.body.assignments && clearCall.body.assignments['uid-1'] === '',
        '全部直连应批量提交空节点');

  console.log('OK ' + checks + ' checks');
})().catch(err => {
  console.error(err && err.stack || err);
  process.exit(1);
});
