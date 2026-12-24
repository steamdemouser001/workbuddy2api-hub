/* Standalone mihomo page + proxy-slot wiring, rendering and localization.

   mihomo no longer assigns accounts to nodes: it exposes one HTTP listener
   port per selected node, and the gateway registers those listener ports as
   proxy slots. The account table binds proxySlot, never proxyNode.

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
check(html.includes('id="mihomoPortsSection"'), '缺少节点监听端口区块');
check(html.includes('id="btnSyncMihomoSlots"')
      && html.includes('syncMihomoPortsToSlots(this)'),
      '缺少「同步监听端口到代理槽」按钮');
check(html.includes('pruneStaleMihomoSlots(this)')
      && script.includes('function pruneStaleMihomoSlots('),
      '缺少「清理失效代理槽」按钮或处理函数');
check(html.includes('id="proxySlotsSection"') && html.includes('id="slotState"'),
      '缺少账号代理槽设置区块');
check(html.includes('一键分配代理') && html.includes('autoAssignSlots(this)'),
      '缺少账号工具栏「一键分配代理」按钮');
check(html.includes('id="btnNavMihomo"') && html.includes("switchMainTab('mihomo')"), '缺少 Mihomo 顶部页签');
check(script.includes("'mihomo'") && /MAIN_TABS = \[[^\]]*'mihomo'/.test(script), 'MAIN_TABS 应包含 mihomo');
check(script.includes("var TABS = ['gateway','accounts','tasks','analytics','agents','mihomo','settings','logs']"),
      'head 脚本 TABS 应包含 mihomo');
check(script.includes('slotSelectHtml(a)') && script.includes('PROXY_SLOTS')
      && script.includes('function loadProxySlots('),
      '代理槽前端代码应已恢复');
check(!script.includes('proxyNode'), '账号表不应再引用 proxyNode');
check(!script.includes('assignMihomoAccount') && !script.includes("'/mihomo/assign'")
      && !script.includes('"/mihomo/assign"'),
      '账号直绑节点的旧 UI/接口调用应已移除');
check(!script.includes('restartMihomo') && !script.includes('/mihomo/restart')
      && !script.includes('/mihomo/subscriptions/update'),
      '重启与订阅更新接口应已移除');
check(script.includes('function loadMihomo(') && script.includes('function renderMihomoPorts(')
      && script.includes('function saveMihomoListeners(')
      && script.includes('function syncMihomoPortsToSlots(')
      && script.includes('function testMihomoNode(')
      && script.includes('function testAllMihomoNodes(')
      && script.includes('function loadMihomoLogs(')
      && script.includes('function reloadMihomo('),
      'Mihomo 管理函数缺失');

// ---- 2. dictionaries ----
const EN = {
  'Mihomo 代理': 'Mihomo proxy',
  '账号代理槽': 'Account proxy slots',
  '一键分配代理': 'Assign proxy exits',
  '节点监听端口（生成代理槽）': 'Node listener ports (proxy slot source)',
  '同步监听端口到代理槽': 'Sync listener ports to proxy slots',
  '全选当前搜索结果': 'Select all filtered results',
  '保存并应用监听': 'Save & apply listeners',
  '清理失效代理槽': 'Prune stale proxy slots',
  '没有失效的 mihomo 代理槽': 'No stale mihomo proxy slots',
};
const HANT = {
  'Mihomo 代理': 'Mihomo 代理',
  '账号代理槽': '帳號代理槽',
  '一键分配代理': '一鍵分配代理',
  '节点监听端口（生成代理槽）': '節點監聽埠（產生代理槽）',
  '同步监听端口到代理槽': '同步監聽埠到代理槽',
  '全选当前搜索结果': '全選目前搜尋結果',
  '保存并应用监听': '儲存並套用監聽',
  '清理失效代理槽': '清理失效代理槽',
  '没有失效的 mihomo 代理槽': '沒有失效的 mihomo 代理槽',
};
for(const [zh, en] of Object.entries(EN)){
  check(html.includes(`"${zh}": "${en}"`), '英文词典缺少或不匹配：' + zh);
}
for(const [zh, tw] of Object.entries(HANT)){
  check(html.includes(`"${zh}": "${tw}"`), '繁体词典缺少或不匹配：' + zh);
}

// ---- 3. behaviour on the fake DOM ----
const STATUS = {
  enabled: true, running: true, ok: true, api_ok: true, version: 'v1.19.35',
  api_url: 'http://mihomo:19091',
  service: {
    url: 'http://mihomo:19091',
    shared_dir: '/app/mihomo',
    base_config_path: '/app/mihomo/config.yaml',
    runtime_config_path: '/app/mihomo/wb-runtime.yaml',
  },
  providers: ['sub1'],
  nodes: [
    {key: 'p:sub1::US 01', name: 'US 01', type: 'VMess', provider: 'sub1',
      source: 'sub1', delay_ms: 120, exit_ip: '198.51.100.7', country: 'United States',
      country_code: 'US', ip_type: 'residential', isp: '', asn: '', probed_at: 1,
      listen: true, port: 17901},
    {key: 'i::Inline A', name: 'Inline A', type: 'SS', provider: '',
      source: '配置内联', delay_ms: 0, exit_ip: '', country: '', country_code: '',
      ip_type: '', isp: '', asn: '', probed_at: 0, listen: false, port: 0},
  ],
  ports: [{key: 'p:sub1::US 01', name: 'US 01', port: 17901, url: 'http://mihomo:17901'}],
  enabled_nodes: ['p:sub1::US 01'],
  port_base: 17901, port_count: 60, api_port: 19091,
  log_path: '/app/accounts/mihomo/mihomo.log',
  config_path: '/app/mihomo/wb-runtime.yaml',
  base_config_path: '/app/mihomo/config.yaml',
  error: '',
};
const SLOT_ROW = {id: 'slot-1', name: 'US 01', url: 'http://mihomo:17901',
                  enabled: true, bound: 0, label: 'US 01'};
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
    if(u === '/mihomo/save') return reply(STATUS);
    if(u === '/mihomo/reload') return reply(STATUS);
    if(u === '/mihomo/test') {
      const results = [{key: 'p:sub1::US 01', ok: true, delay_ms: 88, error: ''}];
      return reply({results: results, status: STATUS});
    }
    if(u === '/proxy/slots/import-mihomo') return reply({slots: [SLOT_ROW], added: 1, removed: 0, unbound: 0});
    if(u === '/proxy/slots/prune-mihomo') return reply({slots: [], removed: 2, unbound: 1, ids: ['slot-2', 'slot-3']});
    if(u === '/proxy/slots') return reply({slots: [SLOT_ROW]});
    if(u.indexOf('/accounts') === 0) return reply({accounts: []});
    if(u.indexOf('/usage') === 0) return reply({accounts: [], data: [], rows: []});
    if(u === '/panel/status') return reply({authenticated: true, panel_password_required: true});
    if(u === '/settings') return reply({});
    if(u === '/realm') return reply({current: 'intl'});
    if(u === '/agents/available') return reply({enabled: true});
    if(u === '/activity/history') return reply({rows: [], total: 0});
    return reply({});
  },
});

const api = new Function(script + `
  window.updateUI = updateUI;
  window.toast = toast;
  return {
    loadMihomo, loadMihomoLogs, testMihomoNode, testAllMihomoNodes,
    reloadMihomo, saveMihomoEnabled, saveMihomoListeners, toggleMihomoListenNode,
    mihomoSelectFilteredListeners, syncMihomoPortsToSlots, renderMihomoNodes,
    pruneStaleMihomoSlots,
    status: () => MIHOMO,
    slots: () => PROXY_SLOTS,
    listenDirty: () => MIHOMO_LISTEN_DIRTY,
  };`)();

(async () => {
  await api.loadMihomo(true);
  const statusHtml = dom.byId('mihomoStatus').innerHTML;
  check(statusHtml.includes('运行中'), '状态区应显示运行中');
  check(statusHtml.includes('v1.19.35'), '状态区应显示版本');
  check(statusHtml.includes('http://mihomo:19091'), '状态区应显示独立服务地址');
  check(statusHtml.includes('/app/mihomo/config.yaml'), '状态区应显示基础配置路径');
  check(statusHtml.includes('17901-17960'), '状态区应显示端口池范围');
  check(!statusHtml.includes('可执行文件'), '状态区不应再显示内置二进制');

  const nodesHtml = dom.byId('mihomoNodeList').innerHTML;
  check(nodesHtml.includes('US 01') && nodesHtml.includes('120 ms'), '节点表应渲染节点与延迟');
  check(nodesHtml.includes('sub1') && nodesHtml.includes('配置内联'), '节点来源列应显示 provider 与内联');
  check(nodesHtml.includes('17901'), '节点表应显示监听端口');
  check(nodesHtml.includes('198.51.100.7') && nodesHtml.includes('住宅'),
        '节点表应显示出口 IP 与类型');
  check(dom.byId('mihomoNodeSub').innerHTML.includes('全部来源')
        && dom.byId('mihomoNodeSub').innerHTML.includes('sub1'),
        '节点筛选应按来源生成选项');

  const portsHtml = dom.byId('mihomoPortsList').innerHTML;
  check(portsHtml.includes('US 01') && portsHtml.includes('Inline A'),
        '监听端口表应渲染全部节点');
  check(portsHtml.includes('http://mihomo:17901'), '已监听节点应显示监听地址');
  check(portsHtml.includes('保存后分配'), '未监听节点应提示保存后分配');
  check(/data-key="p:sub1::US 01"\s+checked/.test(portsHtml),
        '已开启监听的节点复选框应勾选');
  check(!/data-key="i::Inline A"\s+checked/.test(portsHtml),
        '未开启监听的节点复选框不应勾选');
  check(dom.byId('mihomoPortsState').textContent.includes('已选 1')
        && dom.byId('mihomoPortsState').textContent.includes('1 监听中'),
        '监听端口区块应显示已选/监听计数');

  await api.loadMihomoLogs();
  check(dom.byId('mihomoLog').textContent === 'line1\nline2', '日志窗口应显示日志');

  CALLS.length = 0;
  await api.testMihomoNode('p:sub1::US 01');
  const testCall = CALLS.find(c => c.url === '/mihomo/test');
  check(testCall && testCall.body.node === 'p:sub1::US 01', '节点测试应提交节点 key');

  CALLS.length = 0;
  await api.testAllMihomoNodes();
  const testAllCall = CALLS.find(c => c.url === '/mihomo/test');
  check(testAllCall && Object.keys(testAllCall.body || {}).length === 0,
        '测试全部应提交空对象');

  CALLS.length = 0;
  await api.reloadMihomo();
  check(CALLS.some(c => c.url === '/mihomo/reload'), '重载按钮应调用 /mihomo/reload');

  CALLS.length = 0;
  await api.saveMihomoEnabled(false, {disabled: false});
  const saveCall = CALLS.find(c => c.url === '/mihomo/save');
  check(saveCall && saveCall.body.enabled === false
        && Array.isArray(saveCall.body.enabled_nodes)
        && saveCall.body.enabled_nodes.join(',') === 'p:sub1::US 01',
        '开关保存应提交 enabled 与当前监听节点');
  await api.saveMihomoEnabled(true, {disabled: false});

  // 勾选变更只改工作副本并标脏，等保存才提交
  api.toggleMihomoListenNode('i::Inline A', true);
  check(api.listenDirty() === true, '勾选节点应标记监听选择未保存');
  check(dom.byId('mihomoPortsState').textContent.includes('未保存'),
        '监听端口标题应提示未保存');

  CALLS.length = 0;
  await api.saveMihomoListeners({disabled: false});
  const listenerSave = CALLS.find(c => c.url === '/mihomo/save');
  check(listenerSave && listenerSave.body.enabled === true
        && listenerSave.body.enabled_nodes.slice().sort().join(',')
           === 'i::Inline A,p:sub1::US 01',
        '保存监听应提交全部已选节点');
  check(CALLS.some(c => c.url === '/mihomo/status'),
        '保存监听后应重新拉取状态');

  api.toggleMihomoListenNode('p:sub1::US 01', false);
  await api.loadMihomo(true);
  check(api.listenDirty() === false, '重新加载后监听选择应回到服务端状态');

  CALLS.length = 0;
  await api.syncMihomoPortsToSlots({disabled: false, textContent: ''});
  const importCall = CALLS.find(c => c.url === '/proxy/slots/import-mihomo');
  check(importCall && importCall.body.ports && importCall.body.ports.length === 1
        && importCall.body.ports[0].url === 'http://mihomo:17901'
        && importCall.body.ports[0].port === 17901,
        '同步到代理槽应提交当前监听端口列表');
  check(api.slots().length === 1 && api.slots()[0].id === 'slot-1',
        '同步后应刷新本地代理槽列表');

  CALLS.length = 0;
  const pruneBtn = {disabled: false, textContent: ''};
  await api.pruneStaleMihomoSlots(pruneBtn);
  const pruneCall = CALLS.find(c => c.url === '/proxy/slots/prune-mihomo');
  check(pruneCall && pruneCall.method === 'POST',
        '清理按钮应调用 /proxy/slots/prune-mihomo');
  check(CALLS.some(c => c.url === '/proxy/slots'),
        '清理后应刷新代理槽列表');
  check(pruneBtn.disabled === false && pruneBtn.textContent === '清理失效代理槽',
        '清理后按钮应恢复可用状态');

  console.log('OK ' + checks + ' checks');
})().catch(err => {
  console.error(err && err.stack || err);
  process.exit(1);
});
