/* 账号页与数据页的手动刷新按钮，以及 bfcache 返回时的自动补刷。
 *
 * 用户反馈离开网页再回来时定时器不刷新；除了已有的 visibilitychange 补刷，
 * 这里加两个页面级刷新按钮，并在 pageshow(persisted) 时补一次数据刷新。
 *
 * Run with Node: node tests/_test_page_refresh_buttons.js
 */
'use strict';
const assert = require('assert');
const {dashboardHtml, dashboardScript} = require('./_dashboard_source.js');
const {loadDashboard} = require('./_dashboard_sandbox.js');

const html = dashboardHtml();
const script = dashboardScript();

/* ---- 结构：两个按钮各自挂在对应页面，并接上刷新函数 ------------------ */
const pageAccountsAt = html.indexOf('<div id="pageAccounts"');
const pageAnalyticsAt = html.indexOf('<div id="pageAnalytics"');
const pageSettingsAt = html.indexOf('<div id="pageSettings"');
const btnAccountsAt = html.indexOf('id="btnAccountsRefresh"');
const btnAnalyticsAt = html.indexOf('id="btnAnalyticsRefresh"');
assert.ok(btnAccountsAt > pageAccountsAt && btnAccountsAt < pageAnalyticsAt,
          '账号刷新按钮应位于账号页');
assert.ok(btnAnalyticsAt > pageAnalyticsAt && btnAnalyticsAt < pageSettingsAt,
          '数据刷新按钮应位于数据页');
assert.ok(/id="btnAccountsRefresh"[^>]*onclick="refreshAccountsPage\(this\)"/.test(html),
          '账号刷新按钮应调用 refreshAccountsPage');
assert.ok(/id="btnAnalyticsRefresh"[^>]*onclick="refreshAnalyticsPage\(this\)"/.test(html),
          '数据刷新按钮应调用 refreshAnalyticsPage');
assert.ok(/async function refreshAccountsPage\(btn\)/.test(script),
          '缺少 refreshAccountsPage');
assert.ok(/async function refreshAnalyticsPage\(btn\)/.test(script),
          '缺少 refreshAnalyticsPage');
assert.ok(/addEventListener\('pageshow'/.test(script) && /ev\.persisted/.test(script),
          '缺少 bfcache 返回时的 pageshow 补刷');

(async () => {
  const page = loadDashboard({
    fetch: () => Promise.resolve({status: 200, ok: true,
      json: () => Promise.resolve({}),
      text: () => Promise.resolve('{}')}),
  });
  page.toast = () => {};

  // 账号页刷新：账号列表、签到记录、调度状态与用量一起重载
  const accountsCalls = [];
  page.loadAccounts = async () => { accountsCalls.push('accounts'); };
  page.loadActivityBoard = async () => { accountsCalls.push('activity'); };
  page.loadSchedulerStatus = async () => { accountsCalls.push('scheduler'); };
  page.refresh = async () => { accountsCalls.push('usage'); };
  await page.refreshAccountsPage(null);
  assert.deepStrictEqual(accountsCalls.sort(),
    ['accounts', 'activity', 'scheduler', 'usage'],
    '账号页刷新应重载四类数据: ' + accountsCalls.join(','));

  // 数据页刷新：看板与模型矩阵一起重载
  const analyticsCalls = [];
  page.loadAnalytics = async () => { analyticsCalls.push('analytics'); };
  page.loadAnalyticsMatrix = async () => { analyticsCalls.push('matrix'); };
  await page.refreshAnalyticsPage(null);
  assert.deepStrictEqual(analyticsCalls.sort(), ['analytics', 'matrix'],
    '数据页刷新应重载看板与模型矩阵: ' + analyticsCalls.join(','));

  console.log('_test_page_refresh_buttons.js: all assertions passed');
})().catch((err) => {
  console.error(err.stack || err.message);
  process.exit(1);
});
