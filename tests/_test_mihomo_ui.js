/* Standalone mihomo page: wiring, rendering and localization.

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
check(!html.includes('订阅管理') && !html.includes('mihomoSubList') && !script.includes('MIHOMO_SUBS'),
      '订阅管理 UI 应已移除（由独立 mihomo 维护）');
check(!script.includes('restartMihomo') && !script.includes('/mihomo/restart')
      && !script.includes('/mihomo/subscriptions/update'),
      '重启与订阅更新接口应已移除');
check(script.includes('function loadMihomo(') && script.includes('function renderMihomoAssignments(')
      && script.includes('function testAllMihomoNodes(') && script.includes('function loadMihomoLogs(')
      && script.includes('function reloadMihomo('),
      'Mihomo 管理函数缺失');

// ---- 2. dictionaries ----
const EN = {
  'Mihomo 代理': 'Mihomo proxy',
  '启用账号代理': 'Enable account proxy',
  '独立 mihomo 服务与账号代理管理：实时导入 mihomo 订阅节点、测速，并把每个账号分配到任意节点。':
    'Standalone mihomo service and account proxy management: import nodes from mihomo live, test latency, and assign any account to any node.',
  '账号分配': 'Account assignment',
  '全部直连': 'All direct',
  '节点已分配': 'Node assigned',
  '服务地址：': 'Service URL: ',
  '已启用账号代理': 'Account proxy enabled',
};
const HANT = {
  'Mihomo 代理': 'Mihomo 代理',
  '启用账号代理': '啟用帳號代理',
  '账号分配': '帳號分配',
  '全部直连': '全部直連',
  '节点已分配': '節點已分配',
};
for(const [zh, en] of Object.entries(EN)){
  check(html.includes(`"${zh}": "${en}"`), '英文词典缺少或不匹配：' + zh);
}
for(const [zh, tw] of Object.entries(HANT)){
  check(html.includes(`"${zh}": "${tw}"`), '繁体词典缺少或不匹配：' + zh);
}

// ---- 3. behaviour on the fake DOM ----
const STATUS = {
  enabled: true, running: true, api_ok: true, version: 'v1.19.35',
  service: {
    url: 'http://mihomo:19091',
    shared_dir: '/app/mihomo',
    base_config_path: '/app/mihomo/config.yaml',
    runtime_config_path: '/app/mihomo/wb-runtime.yaml',
  },
  providers: ['sub1'],
  nodes: [
    {key: 'p:sub1::US 01', name: 'US 01', type: 'VMess', provider: 'sub1',
      source: 'sub1', delay_ms: 120, exit_ip: '', country: '', country_code: '',
      ip_type: '', isp: '', asn: '', probed_at: 0, assigned: 1},
    {key: 'i::Inline A', name: 'Inline A', type: 'SS', provider: '',
      source: '配置内联', delay_ms: 0, exit_ip: '', country: '', country_code: '',
      ip_type: '', isp: '', asn: '', probed_at: 0, assigned: 0},
  ],
  assignments: {'uid-1': 'p:sub1::US 01'},
  accounts: [{uid: 'uid-1', nickname: '老王', realm: 'intl', enabled: true,
    node: 'p:sub1::US 01', proxy: 'http://mihomo:17901'}],
  port_base: 17901, port_count: 60, api_port: 19091,
  api_url: 'http://mihomo:19091',
  log_path: '/app/accounts/mihomo/mihomo.log',
  config_path: '/app/mihomo/wb-runtime.yaml',
  base_config_path: '/app/mihomo/config.yaml',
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
    if(u === '/mihomo/reload') return reply(STATUS);
    if(u === '/mihomo/test') {
      const results = [{key: 'p:sub1::US 01', ok: true, delay_ms: 88, error: ''}];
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
    loadMihomo, loadMihomoLogs, assignMihomoAccount, testMihomoNode,
    testAllMihomoNodes, clearAllMihomoAssignments, reloadMihomo,
    saveMihomoEnabled, renderMihomoNodes,
    status: () => MIHOMO,
  };`)();

(async () => {
  await api.loadMihomo(true);
  const statusHtml = dom.byId('mihomoStatus').innerHTML;
  check(statusHtml.includes('运行中'), '状态区应显示运行中');
  check(statusHtml.includes('v1.19.35'), '状态区应显示版本');
  check(statusHtml.includes('http://mihomo:19091'), '状态区应显示独立服务地址');
  check(statusHtml.includes('/app/mihomo/config.yaml'), '状态区应显示基础配置路径');
  check(!statusHtml.includes('可执行文件'), '状态区不应再显示内置二进制');

  const nodesHtml = dom.byId('mihomoNodeList').innerHTML;
  check(nodesHtml.includes('US 01') && nodesHtml.includes('120 ms'), '节点表应渲染节点与延迟');
  check(nodesHtml.includes('sub1') && nodesHtml.includes('配置内联'), '节点来源列应显示 provider 与内联');
  check(dom.byId('mihomoNodeSub').innerHTML.includes('全部来源')
        && dom.byId('mihomoNodeSub').innerHTML.includes('sub1'),
        '节点筛选应按来源生成选项');

  const assignHtml = dom.byId('mihomoAssignList').innerHTML;
  check(assignHtml.includes('老王'), '账号分配表应渲染账号');
  check(assignHtml.includes('p:sub1::US 01') && assignHtml.includes('http://mihomo:17901'),
        '账号分配应包含节点 key 与当前代理');
  check(assignHtml.includes('optgroup label="sub1"') && assignHtml.includes('optgroup label="配置内联"'),
        '账号下拉应按来源分组');

  await api.loadMihomoLogs();
  check(dom.byId('mihomoLog').textContent === 'line1\nline2', '日志窗口应显示日志');

  CALLS.length = 0;
  await api.assignMihomoAccount('uid-1', '');
  const assignCall = CALLS.find(c => c.url === '/mihomo/assign');
  check(assignCall && assignCall.body.uid === 'uid-1' && assignCall.body.node === '',
        '分配请求应提交 uid 与 node');

  CALLS.length = 0;
  await api.testMihomoNode('p:sub1::US 01');
  const testCall = CALLS.find(c => c.url === '/mihomo/test');
  check(testCall && testCall.body.node === 'p:sub1::US 01', '节点测试应提交节点 key');

  CALLS.length = 0;
  await api.clearAllMihomoAssignments();
  const clearCall = CALLS.find(c => c.url === '/mihomo/assign');
  check(clearCall && clearCall.body.assignments && clearCall.body.assignments['uid-1'] === '',
        '全部直连应批量提交空节点');

  CALLS.length = 0;
  await api.reloadMihomo();
  check(CALLS.some(c => c.url === '/mihomo/reload'), '重载按钮应调用 /mihomo/reload');

  CALLS.length = 0;
  await api.saveMihomoEnabled(false, {disabled: false});
  const saveCall = CALLS.find(c => c.url === '/mihomo/save');
  check(saveCall && saveCall.body.enabled === false && !('subscriptions' in saveCall.body),
        '开关应只提交 enabled');
  await api.saveMihomoEnabled(true, {disabled: false});

  console.log('OK ' + checks + ' checks');
})().catch(err => {
  console.error(err && err.stack || err);
  process.exit(1);
});
