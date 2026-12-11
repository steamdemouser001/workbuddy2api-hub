/* 会话消息记录设置区（dashboard）。
 *
 * 钉住四件事：
 *   1. 结构：开关、保留天数、保存与导出按钮都在设置页；
 *   2. 保存：开关与天数一次提交，天数留空发 null（= 不自动清理）；
 *   3. 导出：走 /session-log/export，并带上 X-Panel-Token 才请求；
 *   4. 会话失效：401 时走统一的 panelSessionLost 而不是静默失败。
 *
 * Run with Node: node tests/_test_session_log_ui.js
 */
'use strict';

const assert = require('assert');
const {dashboardHtml} = require('./_dashboard_source.js');

const html = dashboardHtml();

// ---- static shape -------------------------------------------------------
for (const needle of [
  'id="setSessionLogEnabled"',
  'id="setSessionLogRetentionDays"',
  'id="setSessionLogState"',
  'onclick="saveSessionLog(this)"',
  'onclick="exportSessionLog(this)"',
  'fillCapInput(\'setSessionLogRetentionDays\'',
  'saveSessionLog',
  'exportSessionLog',
  '会话消息记录',
]) {
  assert.ok(html.includes(needle), 'dashboard.html 缺少会话记录元素：' + needle);
}

// ---- executable helpers ------------------------------------------------
const start = html.indexOf('/* ---- 会话消息记录 ----');
const end = html.indexOf('/* ---- 更新检查与手动安装 ----', start);
assert.ok(start > 0 && end > start, '找不到会话记录设置脚本');

const source = html.slice(start, end);
const calls = [];
const toasts = [];
const lost = [];
let downloadName = '';
const elements = {
  setSessionLogEnabled: {checked: false},
  setSessionLogRetentionDays: {value: ''},
};
const fakeDocument = {
  getElementById: id => elements[id] || null,
  createElement: () => ({
    set href(v) {}, set download(v) { downloadName = v; },
    click() {}, remove() {},
  }),
  body: {appendChild() {}},
};
const postJSON = async (url, body) => { calls.push([url, body]); return {}; };
const toast = (msg, kind) => { toasts.push([msg, kind]); };
const loadSettings = () => { calls.push(['loadSettings']); };
const panelSessionLost = () => { lost.push(true); };
const authHeaders = () => ({'X-Panel-Token': 'tok'});
const capInputValue = id => {
  const raw = String((elements[id] || {}).value || '').trim();
  if(raw === '') return null;
  const n = Number(raw);
  return isFinite(n) && n > 0 ? Math.floor(n) : null;
};
const URLStub = {createObjectURL: () => 'blob:x', revokeObjectURL() {}};
let fetchImpl = null;
const fetchStub = (url, opts) => fetchImpl(url, opts);

const factory = new Function(
  'document', 'postJSON', 'toast', 'loadSettings', 'capInputValue',
  'authHeaders', 'panelSessionLost', 'fetch', 'URL',
  source + '\nreturn {saveSessionLog, exportSessionLog};');
const ui = factory(fakeDocument, postJSON, toast, loadSettings, capInputValue,
  authHeaders, panelSessionLost, fetchStub, URLStub);

(async () => {
  // 1. 开启 + 15 天：一次提交两个键。
  elements.setSessionLogEnabled.checked = true;
  elements.setSessionLogRetentionDays.value = '15';
  calls.length = 0;
  await ui.saveSessionLog(null);
  assert.deepStrictEqual(calls[0], ['/settings/save', {
    session_log_enabled: true,
    session_log_retention_days: 15,
  }]);
  assert.ok(calls.some(c => c[0] === 'loadSettings'), '保存后要回读设置');
  assert.deepStrictEqual(toasts[toasts.length - 1], ['已启用会话记录', 'ok']);

  // 2. 关闭 + 留空：天数发 null（不自动清理）。
  elements.setSessionLogEnabled.checked = false;
  elements.setSessionLogRetentionDays.value = '';
  calls.length = 0;
  await ui.saveSessionLog(null);
  assert.deepStrictEqual(calls[0], ['/settings/save', {
    session_log_enabled: false,
    session_log_retention_days: null,
  }]);
  assert.deepStrictEqual(toasts[toasts.length - 1], ['已关闭会话记录', 'ok']);

  // 3. 导出：带面板头请求接口，文件名取 Content-Disposition。
  let fetchArgs = null;
  fetchImpl = async (url, opts) => {
    fetchArgs = [url, opts];
    return {
      status: 200, ok: true,
      blob: async () => ({size: 1}),
      headers: {get: () => 'attachment; filename="wb-session-log-1.csv"'},
    };
  };
  downloadName = '';
  await ui.exportSessionLog(null);
  assert.strictEqual(fetchArgs[0], '/session-log/export');
  assert.deepStrictEqual(fetchArgs[1].headers, {'X-Panel-Token': 'tok'});
  assert.strictEqual(downloadName, 'wb-session-log-1.csv');
  assert.deepStrictEqual(toasts[toasts.length - 1], ['已导出会话记录', 'ok']);

  // 4. 会话失效：401 走 panelSessionLost。
  lost.length = 0;
  fetchImpl = async () => ({status: 401, ok: false, headers: {get: () => null}});
  await ui.exportSessionLog(null);
  assert.strictEqual(lost.length, 1, '401 必须走统一的会话失效处理');

  console.log('session log UI: 4 checks passed');
})().catch(err => {
  console.error(err);
  process.exit(1);
});
