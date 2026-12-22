/* 临期账号轮换的设置面板。
 *
 * 钉住四件事：
 *   1. 两个出口各有独立的开关 / 周期 / 每轮账号数 / 窗口输入；
 *   2. 保存时按出口分别提交，另外带上回退、包含停用账号、切换前刷新三个开关；
 *   3. 「立即轮换」走独立接口，不夹带设置；
 *   4. 账号行会画出「轮换中」徽章，设置页会渲染本轮名单与下次时间。
 *
 * Run with Node: node tests/_test_expiry_rotation_ui.js
 */
'use strict';

const assert = require('assert');
const {dashboardHtml} = require('./_dashboard_source.js');

const html = dashboardHtml();

// ---- static shape -------------------------------------------------------
for (const needle of [
  'id="expiryRotIntlEnabled"',
  'id="expiryRotIntlInterval"',
  'id="expiryRotIntlAccounts"',
  'id="expiryRotIntlWindow"',
  'id="expiryRotCnEnabled"',
  'id="expiryRotCnInterval"',
  'id="expiryRotCnAccounts"',
  'id="expiryRotCnWindow"',
  'id="expiryRotFallback"',
  'id="expiryRotIncludeDisabled"',
  'id="expiryRotRefresh"',
  'id="expiryRotIntlState"',
  'id="expiryRotCnState"',
  'applyExpiryRotation(data);',
  'a.expiryRotation',
  '轮换中',
  '临期账号轮换',
]) {
  assert.ok(html.includes(needle), 'dashboard.html 缺少轮换面板元素：' + needle);
}

// ---- executable helpers ------------------------------------------------
const start = html.indexOf('// ---- 临期账号轮换');
const end = html.indexOf('function limitFormValue', start);
assert.ok(start > 0 && end > start, '找不到轮换设置脚本');

const source = html.slice(start, end);
const calls = [];
const toasts = [];
const elements = {};
function el(id, extra) {
  elements[id] = Object.assign({value: '', checked: false, disabled: false,
    textContent: '', style: {}}, extra || {});
  return elements[id];
}
for (const prefix of ['Intl', 'Cn']) {
  el('expiryRot' + prefix + 'Enabled');
  el('expiryRot' + prefix + 'Interval');
  el('expiryRot' + prefix + 'Accounts');
  el('expiryRot' + prefix + 'Window');
  el('expiryRot' + prefix + 'State');
}
el('expiryRotFallback');
el('expiryRotIncludeDisabled');
el('expiryRotRefresh');
el('setExpiryRotationState');

const fakeDocument = {getElementById: id => elements[id] || null};
const fakeWindow = {WB_I18N: null};
const postJSON = async (url, body) => { calls.push([url, body]); return {}; };
const toast = (msg, kind) => { toasts.push([msg, kind]); };
const loadSettings = () => {};

const factory = new Function('document', 'window', 'postJSON', 'toast',
  'loadSettings',
  source + '\nreturn {expiryRotStatus, applyExpiryRotation, saveExpiryRotation,' +
  ' runExpiryRotation};');
const ui = factory(fakeDocument, fakeWindow, postJSON, toast, loadSettings);

// Status text: selected, standby, next time.
const status = ui.expiryRotStatus({
  enabled: true,
  selected_accounts: [
    {nickname: 'alpha', days: 1.5},
    {nickname: 'beta', days: 3},
  ],
  standby_account: {nickname: 'gamma'},
  next_at: 1_800_000_000,
});
assert.ok(status.includes('本轮') && status.includes('alpha')
          && status.includes('1.5') && status.includes('beta'),
          '状态应列出本轮账号与剩余天数：' + status);
assert.ok(status.includes('备用') && status.includes('gamma'),
          '状态应列出备用账号：' + status);
assert.ok(status.includes('下次'), '状态应给出下次切换时间：' + status);
assert.strictEqual(ui.expiryRotStatus({enabled: false}), '未启用');

// Apply a snapshot to the form.
ui.applyExpiryRotation({
  expiry_rotation: {
    intl: {enabled: true, interval_minutes: 15, accounts: 2, window_days: 5},
    cn: {enabled: false, interval_minutes: 45, accounts: 1, window_days: 0},
    fallback: false, include_disabled: true, refresh_credits: false,
  },
  expiry_rotation_state: {
    realms: {
      intl: {enabled: true, selected_accounts: [{nickname: 'alpha', days: 2}],
             next_at: 1_800_000_000},
      cn: {enabled: false},
    },
  },
});
assert.strictEqual(elements.expiryRotIntlEnabled.checked, true);
assert.strictEqual(elements.expiryRotIntlInterval.value, '15');
assert.strictEqual(elements.expiryRotIntlAccounts.value, '2');
assert.strictEqual(elements.expiryRotIntlWindow.value, '5');
assert.strictEqual(elements.expiryRotCnEnabled.checked, false);
assert.strictEqual(elements.expiryRotCnInterval.value, '45');
assert.strictEqual(elements.expiryRotFallback.checked, false);
assert.strictEqual(elements.expiryRotIncludeDisabled.checked, true);
assert.strictEqual(elements.expiryRotRefresh.checked, false);
assert.ok(elements.expiryRotIntlState.textContent.includes('alpha'),
          '国际版状态应显示本轮账号');
assert.strictEqual(elements.expiryRotCnState.textContent, '未启用');

// Save: one payload, both realms, plus the three global switches.
(async () => {
  elements.expiryRotIntlEnabled.checked = true;
  elements.expiryRotIntlInterval.value = '30';
  elements.expiryRotIntlAccounts.value = '2';
  elements.expiryRotIntlWindow.value = '7';
  elements.expiryRotCnEnabled.checked = true;
  elements.expiryRotCnInterval.value = '90';
  elements.expiryRotCnAccounts.value = '1';
  elements.expiryRotCnWindow.value = '0';
  elements.expiryRotFallback.checked = true;
  elements.expiryRotIncludeDisabled.checked = false;
  elements.expiryRotRefresh.checked = true;

  await ui.saveExpiryRotation({disabled: false});
  assert.deepStrictEqual(calls[0], ['/settings/save', {
    expiry_rotation: {
      intl: {enabled: true, interval_minutes: 30, accounts: 2, window_days: 7},
      cn: {enabled: true, interval_minutes: 90, accounts: 1, window_days: 0},
      fallback: true,
      include_disabled: false,
      refresh_credits: true,
    },
  }], '保存应把两个出口与三个全局开关一起提交');

  // Invalid interval is refused before any network call.
  const before = calls.length;
  elements.expiryRotCnInterval.value = '0';
  await ui.saveExpiryRotation({disabled: false});
  assert.strictEqual(calls.length, before, '非法周期不应发请求');
  assert.ok(toasts.some(item => String(item[0]).includes('切换周期')),
            '非法周期应提示具体字段');

  await ui.runExpiryRotation('', {disabled: false});
  assert.deepStrictEqual(calls[calls.length - 1],
    ['/expiry-rotation/run', {realm: 'all'}],
    '立即轮换应走独立接口');
  await ui.runExpiryRotation('cn', {disabled: false});
  assert.deepStrictEqual(calls[calls.length - 1],
    ['/expiry-rotation/run', {realm: 'cn'}],
    '可以只轮换一个出口');

  console.log('expiry rotation UI assertions passed (' +
              (calls.length + toasts.length) + ' interactions)');
})().catch((err) => { console.error(err); process.exit(1); });
