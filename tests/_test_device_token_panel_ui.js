/* 外部设备令牌（X-Device-Token）面板 UI 契约：
 *
 *   1. 设置页「设备 Token」卡片：状态徽章、文件/全局 token/国际版开关、刷新/重载/
 *      清空/保存按钮、按号推送输入、Windows 本机自动供给器配置与探测/刷新按钮；
 *   2. 账号行「设备令牌」入口与账号设备令牌弹窗：立即检查、复制按号推送 curl、
 *      清空该号推送；
 *   3. 所有 curl 模板只使用 <API_KEY>/<token> 占位符，不包含会话令牌或真实 token；
 *   4. 新增中文文案的英文 i18n 词条齐全。
 *
 * Run with Node: node tests/_test_device_token_panel_ui.js
 */
'use strict';

const assert = require('assert');
const {dashboardHtml, dashboardScript} = require('./_dashboard_source.js');
const dom = require('./_dom_stub.js');

const html = dashboardHtml();
const script = dashboardScript();

/* ---- 1. 结构：设置卡片、弹窗、入口按钮 ---------------------------------- */

for(const id of [
  'setDeviceTokenSection', 'setDeviceTokenState', 'setDeviceTokenMeta', 'setDeviceTokenBadges',
  'setDeviceTokenFile', 'setDeviceToken', 'setDeviceTokenIntl',
  'btnCopyDeviceTokenCurl', 'btnClearDeviceTokenPushes', 'btnClearAllDeviceTokenPushes',
  'btnClearStoredDeviceToken',
  'setDeviceTokenUid', 'setDeviceTokenAccountToken', 'setDeviceTokenAccountTtl',
  'setDeviceTokenFeederBox', 'setDeviceTokenFeederState', 'setDeviceTokenFeederMeta',
  'setDeviceTokenFeederEnabled', 'setDeviceTokenFeederClient', 'setDeviceTokenFeederInterval',
  'setDeviceTokenFeederTtl', 'setDeviceTokenFeederSdkDir',
  'btnDetectLocalSdk', 'btnRefreshLocalSdk', 'btnSaveLocalFeeder',
  'acctDeviceTokenModal', 'acctDevTokTitle', 'acctDevTokUid', 'acctDevTokBadge',
  'acctDevTokSummary', 'acctDevTokCheckBtn', 'acctDevTokCopyCurlBtn', 'acctDevTokClearBtn',
]){
  assert.ok(html.includes('id="' + id + '"'), 'dashboard.html 缺少 #' + id);
}
assert.ok(/onclick="saveDeviceTokenSettings\(this\)"/.test(html),
  '设置卡片保存按钮应接上 saveDeviceTokenSettings(this)');
assert.ok(/onclick="refreshDeviceTokenStatus\(this\)"/.test(html),
  '设置卡片缺少刷新状态按钮');
assert.ok(/onclick="reloadDeviceToken\(this\)"/.test(html),
  '设置卡片缺少重载缓存按钮');
assert.ok(/onclick="clearDeviceTokenPushes\(this, false\)"/.test(html),
  '设置卡片缺少清空全局推送按钮');
assert.ok(/onclick="clearDeviceTokenPushes\(this, true\)"/.test(html),
  '设置卡片缺少清空全部推送按钮');
assert.ok(/onclick="clearStoredDeviceToken\(this\)"/.test(html),
  '设置卡片缺少清除已存静态 Token 按钮');
assert.ok(/onclick="pushDeviceTokenAccount\(this\)"/.test(html),
  '设置卡片缺少按号推送按钮');
assert.ok(/onclick="clearDeviceTokenAccountByUid\(this\)"/.test(html),
  '设置卡片缺少按号清空按钮');
assert.ok(/onclick="detectLocalDeviceTokenSdk\(this\)"/.test(html),
  '供给器缺少探测 SDK 按钮');
assert.ok(/onclick="refreshLocalDeviceTokenFeeder\(this\)"/.test(html),
  '供给器缺少立即刷新按钮');
assert.ok(/onclick="saveDeviceTokenFeeder\(this\)"/.test(html),
  '供给器缺少保存按钮');
assert.ok(/<option value="workbuddy">/.test(html) && /<option value="cli">/.test(html)
  && /<option value="vscode">/.test(html),
  '供给器客户端下拉应提供 workbuddy / cli / vscode');
assert.ok(html.includes('openAccountDeviceTokenModal(&quot;') || script.includes("openAccountDeviceTokenModal(&quot;' + uidAttr + '&quot;)"),
  '账号行缺少「设备令牌」入口');
assert.ok(script.includes('设备令牌</button>'), '账号行入口按钮文案应为「设备令牌」');
// loadSettings 必须把 /settings 的运行时状态接进两块 UI，否则首屏永远显示未配置。
assert.ok(/applyDeviceTokenUpstream\(data\.upstream\)/.test(script),
  'loadSettings 应调用 applyDeviceTokenUpstream(data.upstream)');
assert.ok(/applyDeviceTokenStatus\(dtView && dtView\.device_token_status\)/.test(script),
  'loadSettings 应调用 applyDeviceTokenStatus');
assert.ok(/applyDeviceTokenFeeder\(dtView && dtView\.device_token_feeder\)/.test(script),
  'loadSettings 应调用 applyDeviceTokenFeeder');

// 英文 i18n 词条：卡片标题、关键按钮、配置项、弹窗与状态文案。
for(const [zh, en] of [
  ['设备 Token（X-Device-Token）', 'Device Token (X-Device-Token)'],
  ['刷新状态', 'Refresh status'],
  ['重载缓存', 'Reload cache'],
  ['复制推送命令', 'Copy push command'],
  ['清空全局推送', 'Clear global push'],
  ['清空全部推送', 'Clear all pushes'],
  ['Token 文件或目录路径', 'Token file or directory path'],
  ['全局设备 Token（留空不修改；不会回显）', 'Global device token (blank = keep unchanged; never echoed)'],
  ['国际版启用设备 Token', 'Enable device token for Global'],
  ['按号 HTTP 推送（可选）', 'Per-account HTTP push (optional)'],
  ['推送该号', 'Push for account'],
  ['清空该号推送', 'Clear account push'],
  ['Windows 本机自动供给器', 'Windows local auto-feeder'],
  ['启用自动供给', 'Enable auto-feeder'],
  ['探测 SDK', 'Detect SDK'],
  ['立即刷新', 'Refresh now'],
  ['保存供给器', 'Save feeder'],
  ['刷新间隔（秒，60–1800）', 'Refresh interval (seconds, 60–1800)'],
  ['令牌 TTL（秒，120–86400）', 'Token TTL (seconds, 120–86400)'],
  ['可选手动指定 SDK 目录（留空自动探测）', 'Optional manual SDK directory (blank = auto-detect)'],
  ['账号设备令牌', 'Account device token'],
  ['外部设备令牌（X-Device-Token）', 'External device token (X-Device-Token)'],
  ['立即检查', 'Check now'],
  ['复制按号推送 curl', 'Copy per-account push curl'],
  ['已就绪', 'Ready'],
  ['未就绪', 'Not ready'],
  ['已陈旧', 'Stale'],
  ['未配置', 'Not configured'],
  ['国际版默认关', 'Off for Global by default'],
  ['清除已存静态 Token', 'Clear stored static token'],
  ['确定清除已保存的全局静态设备 Token 吗？', 'Clear the saved global static device token?'],
  ['已清除已存静态设备 Token', 'Cleared the saved static device token'],
]){
  assert.ok(html.includes('"' + zh + '": "' + en + '"'),
    'DICT 里缺少「' + zh + '」的英文词条');
}

// 新增词条不能与原有 DICT 键重名：重复键会被后一个覆盖，静默改掉旧文案。
const dictStart = html.indexOf('var DICT = {');
const dictEnd = html.indexOf('var HANT_PHRASES = {', dictStart);
assert.ok(dictStart > 0 && dictEnd > dictStart, '找不到 DICT 区块');
const dictSrc = html.slice(dictStart, dictEnd);
assert.ok(dictSrc.includes("'文件：': 'File:',"), '应保留原有「文件：」词条');
assert.ok(!dictSrc.includes('"文件：": "File: "'), '不应保留重复的「文件：」词条');
assert.strictEqual((dictSrc.match(/["']检查失败["']\s*:/g) || []).length, 1,
  'DICT 中「检查失败」词条不应重复');

/* ---- 2. 行为：假 DOM + fetch 桩 ----------------------------------------- */

const statusPush = {
  source: 'push', mode: 'push', configured_file: '/etc/workbuddy/device-token',
  loaded: true, ready: true, stale: false, length: 1222, token_prefix: 'v3:abc...',
  updated_at: 1760000000, expires_at: 1760000600, pushed_accounts: 2,
  intl_enabled: false, cached_at: 1760000000,
};
const statusStale = Object.assign({}, statusPush, {stale: true, ready: false, expires_at: 0});
const statusNone = {
  source: 'none', mode: 'none', configured_file: '', loaded: false, ready: false,
  stale: false, length: 0, token_prefix: '', updated_at: 0, expires_at: 0,
  pushed_accounts: 0, intl_enabled: true, cached_at: 0,
};
const feederFound = {
  enabled: false, interval_seconds: 240, ttl_seconds: 900, sdk_dir: '', client: 'cli',
  supported: true, found: true, detected_sdk_dir: '/opt/workbuddy/sdk',
  detected_app_version: '5.13.2', detected_variant: 'domestic',
  detected_runtime_kind: 'electron', state: 'disabled', last_ok_at: 0,
  last_length: 0, last_prefix: '', last_error: '', reason: '',
};
const feederOk = Object.assign({}, feederFound, {
  enabled: true, state: 'ok', last_ok_at: 1760000100, last_length: 1274,
  last_prefix: 'v3:AAA...', next_run_at: 1760000340,
});
const feederUnsupported = {
  enabled: false, interval_seconds: 240, ttl_seconds: 900, sdk_dir: '', client: 'workbuddy',
  supported: false, found: false, detected_sdk_dir: '', detected_app_version: '',
  detected_variant: '', detected_runtime_kind: 'none', state: 'disabled',
  last_ok_at: 0, last_length: 0, last_prefix: '', last_error: '',
  reason: '仅支持 Windows 本机官方 WorkBuddy 客户端',
};
const accountPush = {
  uid: 'acct-1', realm: 'cn', product: 'workbuddy', allowed: true, blocked_reason: '',
  effective_source: 'account_push', ready: true, stale: false, length: 1222,
  token_prefix: 'v3:abc...', updated_at: 1760000000, expires_at: 1760000600,
  has_account_push: true, has_account_saved: false,
  hint: '命中按号 HTTP 推送（1222 字节）',
};
const accountNone = Object.assign({}, accountPush, {
  effective_source: 'none', ready: false, length: 0, token_prefix: '', expires_at: 0,
  has_account_push: false, hint: '未配置外部设备令牌',
});

const calls = [];
const copied = [];
const toasts = [];
const confirms = [];
let confirmResult = true;
let accountHasPush = true;

function jsonResponse(body){
  const text = JSON.stringify(body);
  return Promise.resolve({
    ok: true, status: 200,
    json: async () => body,
    text: async () => text,
  });
}

dom.installDom({
  confirm: (msg) => { confirms.push(String(msg)); return confirmResult; },
  fetch: (url, opts) => {
    const target = String(url);
    const method = (opts && opts.method) || 'GET';
    const body = (opts && opts.body) ? String(opts.body) : '';
    const headers = (opts && opts.headers) || {};
    calls.push({url: target, method, body, headers});
    if(target === '/settings/device-token' && method === 'GET') return jsonResponse(statusPush);
    if(target === '/settings/device-token' && method === 'DELETE') return jsonResponse({ok: true, device_token_status: statusNone});
    if(target === '/settings/device-token?all=1' && method === 'DELETE') return jsonResponse({ok: true, device_token_status: statusNone});
    if(target === '/settings/device-token/reload' && method === 'POST') return jsonResponse({ok: true, device_token_status: statusPush});
    if(target === '/settings/device-token/feeder/detect' && method === 'POST') return jsonResponse({ok: true, device_token_feeder: feederFound});
    if(target === '/settings/device-token/feeder/refresh' && method === 'POST') return jsonResponse({ok: true, device_token_feeder: feederOk, device_token_status: statusPush});
    if(target === '/settings/save' && method === 'POST'){
      let parsed = {};
      try { parsed = JSON.parse(body || '{}'); } catch(e){ parsed = {}; }
      if(parsed.device_token_feeder){
        return jsonResponse({ok: true, device_token_feeder: Object.assign({}, feederOk, parsed.device_token_feeder), device_token_status: statusPush});
      }
      if(parsed.upstream
         && Object.prototype.hasOwnProperty.call(parsed.upstream, 'device_token')
         && parsed.upstream.device_token === ''){
        return jsonResponse({ok: true, device_token_status: statusNone, device_token_feeder: feederFound});
      }
      if(parsed.upstream){
        const st = Object.assign({}, statusPush, {
          configured_file: typeof parsed.upstream.device_token_file === 'string'
            ? parsed.upstream.device_token_file : statusPush.configured_file,
          intl_enabled: parsed.upstream.device_token_intl === true,
        });
        return jsonResponse({ok: true, device_token_status: st, device_token_feeder: feederFound});
      }
      return jsonResponse({ok: true, device_token_status: statusPush, device_token_feeder: feederFound});
    }
    if(target === '/settings/device-token/accounts/acct-1' && method === 'GET'){
      return jsonResponse(accountHasPush ? accountPush : accountNone);
    }
    if(target === '/settings/device-token/accounts/acct-1' && method === 'PUT'){
      return jsonResponse({ok: true, device_token_status: statusPush});
    }
    if(target === '/settings/device-token/accounts/acct-1' && method === 'DELETE'){
      accountHasPush = false;
      return jsonResponse({ok: true, device_token_status: statusNone});
    }
    return jsonResponse({});
  },
});

// 让 authHeaders() 带上一个可辨认的面板会话令牌，同时钉住它不会出现在 curl 模板里。
global.sessionStorage.setItem('wb-proxy-panel-token', 'sess-test');

// clipboard 走 writeClipboard 的安全上下文分支（假 DOM 没有 textarea.select）。
window.isSecureContext = true;
window.navigator.clipboard = { writeText: async value => { copied.push(String(value)); } };

const realLog = console.log;
console.log = () => {};
let api;
try {
  api = new Function(script + `
    toast = function(msg, kind){ global.__dtToasts.push([msg, kind]); };
    return {
      applyDeviceTokenStatus: applyDeviceTokenStatus,
      applyDeviceTokenFeeder: applyDeviceTokenFeeder,
      applyDeviceTokenUpstream: applyDeviceTokenUpstream,
      refreshDeviceTokenStatus: refreshDeviceTokenStatus,
      reloadDeviceToken: reloadDeviceToken,
      copyDeviceTokenCurl: copyDeviceTokenCurl,
      clearDeviceTokenPushes: clearDeviceTokenPushes,
      saveDeviceTokenSettings: saveDeviceTokenSettings,
      clearStoredDeviceToken: clearStoredDeviceToken,
      pushDeviceTokenAccount: pushDeviceTokenAccount,
      clearDeviceTokenAccountByUid: clearDeviceTokenAccountByUid,
      openAccountDeviceTokenModal: openAccountDeviceTokenModal,
      closeAccountDeviceTokenModal: closeAccountDeviceTokenModal,
      renderAccountDeviceToken: renderAccountDeviceToken,
      checkAccountDeviceToken: checkAccountDeviceToken,
      copyAccountDeviceTokenCurl: copyAccountDeviceTokenCurl,
      clearAccountDeviceToken: clearAccountDeviceToken,
      detectLocalDeviceTokenSdk: detectLocalDeviceTokenSdk,
      refreshLocalDeviceTokenFeeder: refreshLocalDeviceTokenFeeder,
      saveDeviceTokenFeeder: saveDeviceTokenFeeder,
    };`)();
} catch(e) {
  console.log = realLog;
  console.error('脚本求值失败:', e && e.stack ? e.stack : e);
  process.exit(1);
}
global.__dtToasts = toasts;

const el = id => document.getElementById(id);
const lastCall = () => calls[calls.length - 1] || {};
const findCall = (method, url) => calls.filter(c => c.method === method && c.url === url);

(async () => {
  // 3a. 推送模式：徽章、文件、国际版开关、清空按钮可见
  api.applyDeviceTokenStatus(statusPush);
  assert.strictEqual(el('setDeviceTokenFile').value, '/etc/workbuddy/device-token');
  assert.strictEqual(el('setDeviceTokenIntl').checked, false);
  let badges = el('setDeviceTokenBadges').innerHTML;
  for(const text of ['已就绪', 'HTTP 推送', 'v3:abc... (1222B)', '按号推送：2',
                     '国际版：默认关闭', '文件：/etc/workbuddy/device-token']){
    assert.ok(badges.includes(text), '推送状态徽章缺少「' + text + '」：' + badges);
  }
  assert.strictEqual(el('btnClearDeviceTokenPushes').hidden, false);
  assert.strictEqual(el('btnClearAllDeviceTokenPushes').hidden, false);
  assert.ok(el('setDeviceTokenState').textContent.includes('HTTP 推送'));
  assert.ok(el('setDeviceTokenMeta').textContent.includes('.wb-device-tokens.state'));

  // 3b. 陈旧态与未配置态
  api.applyDeviceTokenStatus(statusStale);
  assert.ok(el('setDeviceTokenBadges').innerHTML.includes('已陈旧'));
  api.applyDeviceTokenStatus(statusNone);
  badges = el('setDeviceTokenBadges').innerHTML;
  assert.ok(badges.includes('未配置'));
  assert.ok(badges.includes('国际版：已开启'));
  assert.strictEqual(el('btnClearDeviceTokenPushes').hidden, true);
  assert.strictEqual(el('btnClearAllDeviceTokenPushes').hidden, true);
  assert.strictEqual(el('setDeviceTokenState').textContent, '(未配置)');

  // 仅有按号推送（全局未加载）：整体就绪，只显示「清空全部」
  api.applyDeviceTokenStatus(Object.assign({}, statusPush, {
    loaded: false, ready: true, length: 0, token_prefix: '', pushed_accounts: 2,
  }));
  badges = el('setDeviceTokenBadges').innerHTML;
  assert.ok(badges.includes('已就绪'));
  assert.ok(badges.includes('按号推送：2'));
  assert.ok(badges.includes('长度：0B'));
  assert.strictEqual(el('btnClearDeviceTokenPushes').hidden, true);
  assert.strictEqual(el('btnClearAllDeviceTokenPushes').hidden, false);

  // 3c. 复制全局推送 curl：只含占位符，不含面板会话令牌
  await api.copyDeviceTokenCurl();
  assert.strictEqual(copied.length, 1);
  assert.ok(copied[0].includes('/settings/device-token'));
  assert.ok(copied[0].includes('<API_KEY>'));
  assert.ok(copied[0].includes('<token>'));
  assert.ok(!copied[0].includes('sess-test'), 'curl 模板不应包含面板会话令牌');
  assert.ok(!copied[0].includes('v3:abc'), 'curl 模板不应包含真实 token 前缀');

  // 3d. 保存 upstream 配置：空白 token 不发 device_token；填了才发
  calls.length = 0;
  el('setDeviceTokenFile').value = '/tmp/device-token';
  el('setDeviceToken').value = '';
  el('setDeviceTokenIntl').checked = true;
  await api.saveDeviceTokenSettings({});
  assert.strictEqual(calls.length, 1);
  assert.strictEqual(lastCall().url, '/settings/save');
  assert.strictEqual(lastCall().method, 'POST');
  assert.strictEqual(lastCall().headers['X-Panel-Token'], 'sess-test');
  let body = JSON.parse(lastCall().body);
  assert.deepStrictEqual(body.upstream, {device_token_file: '/tmp/device-token', device_token_intl: true});
  assert.ok(!('device_token' in body.upstream), '空白 token 不应覆盖已存值');
  assert.strictEqual(el('setDeviceTokenIntl').checked, true, '响应里的 intl_enabled 应写回开关');

  el('setDeviceToken').value = 'v3:typed-secret';
  await api.saveDeviceTokenSettings({});
  body = JSON.parse(lastCall().body);
  assert.strictEqual(body.upstream.device_token, 'v3:typed-secret');
  assert.strictEqual(body.upstream.device_token_file, '/tmp/device-token');
  assert.strictEqual(el('setDeviceToken').value, '', '保存成功后应清空 token 输入框');

  // 3d2. 清除已存静态 Token：二次确认、显式提交空串、刷新状态
  calls.length = 0;
  confirms.length = 0;
  confirmResult = false;
  el('setDeviceToken').value = 'v3:stale-typed';
  await api.clearStoredDeviceToken({});
  assert.strictEqual(calls.length, 0, '取消确认不应发请求');
  assert.ok(confirms.length === 1
    && confirms[0].includes('确定清除已保存的全局静态设备 Token 吗？'),
    '清除前应弹出二次确认：' + JSON.stringify(confirms));
  confirmResult = true;
  el('setDeviceToken').value = 'v3:stale-typed';
  await api.clearStoredDeviceToken({});
  assert.strictEqual(calls.length, 1);
  assert.strictEqual(lastCall().url, '/settings/save');
  assert.strictEqual(lastCall().method, 'POST');
  assert.strictEqual(lastCall().headers['X-Panel-Token'], 'sess-test');
  body = JSON.parse(lastCall().body);
  assert.deepStrictEqual(body, {upstream: {device_token: ''}},
    '清除按钮必须显式提交空串，不能复用留空不覆盖的保存逻辑');
  assert.strictEqual(el('setDeviceToken').value, '', '清除后应清空 token 输入框');
  assert.strictEqual(el('setDeviceTokenState').textContent, '(未配置)');
  assert.ok(el('setDeviceTokenBadges').innerHTML.includes('未配置'));
  assert.ok(toasts.some(t => String(t[0]).includes('已清除已存静态设备 Token')));

  // 3e. 刷新状态 / 重载缓存 / 清空全局与全部推送
  calls.length = 0;
  await api.refreshDeviceTokenStatus({});
  assert.ok(findCall('GET', '/settings/device-token').length === 1);
  assert.ok(el('setDeviceTokenBadges').innerHTML.includes('已就绪'));

  calls.length = 0;
  await api.reloadDeviceToken({});
  assert.ok(findCall('POST', '/settings/device-token/reload').length === 1);
  assert.strictEqual(lastCall().headers['X-Panel-Token'], 'sess-test');

  calls.length = 0;
  await api.clearDeviceTokenPushes({}, false);
  assert.ok(findCall('DELETE', '/settings/device-token').length === 1);
  assert.strictEqual(lastCall().headers['X-Panel-Token'], 'sess-test');
  assert.ok(el('setDeviceTokenBadges').innerHTML.includes('未配置'));

  calls.length = 0;
  await api.clearDeviceTokenPushes({}, true);
  assert.ok(findCall('DELETE', '/settings/device-token?all=1').length === 1);

  // 3f. 按号推送与按号清空（设置卡片）
  calls.length = 0;
  el('setDeviceTokenUid').value = 'acct-1';
  el('setDeviceTokenAccountToken').value = 'v3:push-secret';
  el('setDeviceTokenAccountTtl').value = '600';
  await api.pushDeviceTokenAccount({});
  assert.strictEqual(calls.length, 1);
  assert.strictEqual(lastCall().method, 'PUT');
  assert.strictEqual(lastCall().url, '/settings/device-token/accounts/acct-1');
  assert.strictEqual(lastCall().headers['X-Panel-Token'], 'sess-test');
  body = JSON.parse(lastCall().body);
  assert.deepStrictEqual(body, {token: 'v3:push-secret', ttl_seconds: 600});
  assert.strictEqual(el('setDeviceTokenAccountToken').value, '');

  calls.length = 0;
  await api.clearDeviceTokenAccountByUid({});
  assert.strictEqual(calls.length, 1);
  assert.strictEqual(lastCall().method, 'DELETE');
  assert.strictEqual(lastCall().url, '/settings/device-token/accounts/acct-1');

  // 3g. 供给器：字段写回、探测/刷新/保存、supported=false 显示原因
  api.applyDeviceTokenFeeder(feederFound);
  assert.strictEqual(el('setDeviceTokenFeederEnabled').checked, false);
  assert.strictEqual(el('setDeviceTokenFeederInterval').value, '240');
  assert.strictEqual(el('setDeviceTokenFeederTtl').value, '900');
  assert.strictEqual(el('setDeviceTokenFeederClient').value, 'cli');
  assert.strictEqual(el('setDeviceTokenFeederState').textContent, '(默认关闭)');
  let feederMeta = el('setDeviceTokenFeederMeta').textContent;
  for(const text of ['WorkBuddy 5.13.2', 'domestic', 'Electron Node', 'SDK 目录：/opt/workbuddy/sdk', '客户端：cli']){
    assert.ok(feederMeta.includes(text), '供给器状态缺少「' + text + '」：' + feederMeta);
  }

  api.applyDeviceTokenFeeder(feederUnsupported);
  assert.strictEqual(el('setDeviceTokenFeederState').textContent, '(当前平台不支持)');
  assert.ok(el('setDeviceTokenFeederMeta').textContent.includes('仅支持 Windows 本机官方 WorkBuddy 客户端'));

  api.applyDeviceTokenFeeder(feederOk);
  assert.ok(el('setDeviceTokenFeederState').textContent.includes('已启用'));
  assert.ok(el('setDeviceTokenFeederState').textContent.includes('1274B'));
  assert.ok(el('setDeviceTokenFeederMeta').textContent.includes('v3:AAA...'));
  assert.ok(el('setDeviceTokenFeederMeta').textContent.includes('下次刷新'));

  calls.length = 0;
  await api.detectLocalDeviceTokenSdk({});
  assert.ok(findCall('POST', '/settings/device-token/feeder/detect').length === 1);
  assert.strictEqual(el('setDeviceTokenFeederEnabled').checked, false);
  assert.strictEqual(el('setDeviceTokenFeederClient').value, 'cli');

  calls.length = 0;
  await api.refreshLocalDeviceTokenFeeder({});
  assert.ok(findCall('POST', '/settings/device-token/feeder/refresh').length === 1);
  assert.ok(el('setDeviceTokenBadges').innerHTML.includes('v3:abc... (1222B)'));

  calls.length = 0;
  el('setDeviceTokenFeederEnabled').checked = true;
  el('setDeviceTokenFeederInterval').value = '180';
  el('setDeviceTokenFeederTtl').value = '600';
  el('setDeviceTokenFeederSdkDir').value = 'C:\\WorkBuddy\\sdk';
  el('setDeviceTokenFeederClient').value = 'vscode';
  await api.saveDeviceTokenFeeder({});
  assert.strictEqual(calls.length, 1);
  assert.strictEqual(lastCall().url, '/settings/save');
  body = JSON.parse(lastCall().body);
  assert.deepStrictEqual(body.device_token_feeder, {
    enabled: true, interval_seconds: 180, ttl_seconds: 600,
    sdk_dir: 'C:\\WorkBuddy\\sdk', client: 'vscode',
  });
  assert.ok(el('setDeviceTokenFeederState').textContent.includes('已启用'));

  calls.length = 0;
  el('setDeviceTokenFeederInterval').value = '10';
  await api.saveDeviceTokenFeeder({});
  assert.strictEqual(calls.length, 0, '非法间隔不应发请求');
  assert.ok(toasts.some(t => String(t[0]).includes('刷新间隔必须是')));

  // 3h. 账号设备令牌弹窗：打开即检查、徽章与摘要、清空该号推送、复制 curl
  window.ACCOUNTS = [{uid: 'acct-1', nickname: '老王', realm: 'cn', product: 'workbuddy'}];
  accountHasPush = true;
  calls.length = 0;
  await api.openAccountDeviceTokenModal('acct-1');
  assert.ok(el('acctDeviceTokenModal').classList.contains('show'));
  assert.strictEqual(el('acctDevTokUid').value, 'acct-1');
  assert.ok(el('acctDevTokTitle').textContent.includes('老王'));
  assert.ok(findCall('GET', '/settings/device-token/accounts/acct-1').length === 1);
  assert.strictEqual(lastCall().headers['X-Panel-Token'], 'sess-test');
  assert.strictEqual(el('acctDevTokBadge').textContent, '已就绪');
  const summary = el('acctDevTokSummary').textContent;
  for(const text of ['按号 HTTP 推送', 'v3:abc... (1222B)', '按号推送：已推送',
                     '账号已存 deviceToken：未保存', '命中按号 HTTP 推送（1222 字节）']){
    assert.ok(summary.includes(text), '账号弹窗摘要缺少「' + text + '」：' + summary);
  }
  assert.strictEqual(el('acctDevTokClearBtn').hidden, false);

  copied.length = 0;
  await api.copyAccountDeviceTokenCurl();
  assert.strictEqual(copied.length, 1);
  assert.ok(copied[0].includes('/settings/device-token/accounts/acct-1'));
  assert.ok(copied[0].includes('<API_KEY>'));
  assert.ok(copied[0].includes('<token>'));
  assert.ok(!copied[0].includes('sess-test'));
  assert.ok(!copied[0].includes('v3:push-secret'));

  calls.length = 0;
  await api.clearAccountDeviceToken({});
  assert.ok(findCall('DELETE', '/settings/device-token/accounts/acct-1').length === 1);
  assert.ok(findCall('GET', '/settings/device-token/accounts/acct-1').length === 1,
    '清空后应重新检查该账号状态');
  assert.strictEqual(el('acctDevTokBadge').textContent, '未配置');
  assert.strictEqual(el('acctDevTokClearBtn').hidden, true);

  // 3i. 弹窗渲染其它状态：国际版禁用 / 陈旧 / 未知
  api.renderAccountDeviceToken({
    allowed: false, blocked_reason: 'intl_disabled', effective_source: 'none',
    ready: false, stale: false, length: 0, token_prefix: '',
    has_account_push: false, has_account_saved: false, hint: '国际版默认关闭',
  });
  assert.strictEqual(el('acctDevTokBadge').textContent, '国际版默认关');
  api.renderAccountDeviceToken({
    allowed: true, effective_source: 'file', ready: false, stale: true,
    length: 0, token_prefix: '', has_account_push: false, has_account_saved: true,
    hint: '全局推送已陈旧',
  });
  assert.strictEqual(el('acctDevTokBadge').textContent, '已陈旧');
  assert.ok(el('acctDevTokSummary').textContent.includes('全局文件'));
  assert.ok(el('acctDevTokSummary').textContent.includes('账号已存 deviceToken：已保存'));
  api.renderAccountDeviceToken(null);
  assert.strictEqual(el('acctDevTokBadge').textContent, '未知');
  assert.ok(el('acctDevTokSummary').textContent.includes('未能读取设备令牌状态'));

  api.closeAccountDeviceTokenModal();
  assert.ok(!el('acctDeviceTokenModal').classList.contains('show'));

  console.log = realLog;
  console.log('ok - device token panel UI (structure + behaviour)');
})().catch(e => {
  console.log = realLog;
  console.error(e && e.stack ? e.stack : e);
  process.exit(1);
});
