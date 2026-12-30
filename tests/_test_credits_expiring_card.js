/* 卡片上的「临期积分」：国际版 / 国内版分开统计，放在总积分旁边。
 *
 * 后端在账号视图里给出 expiringCredits（当前生效临期窗口内会真正作废的剩余
 * 积分之和）与 expiringWindowDays（窗口天数，0 = 未开启）；updateUI 按版本
 * 求和，与总积分同口径（全部账号，含停用）。窗口未开启或没有积分数据时显示
 * 「—」，不猜数。
 *
 * Run with Node: node tests/_test_credits_expiring_card.js
 */
'use strict';
const assert = require('assert');
const {dashboardHtml, dashboardScript} = require('./_dashboard_source.js');
const dom = require('./_dom_stub.js');

const html = dashboardHtml();
const script = dashboardScript();

/* ---- 结构：两张区域卡片都在总积分旁边留了临期积分挂点 --------------- */

const intlStart = html.indexOf('id="tabIntl"');
const cnStart = html.indexOf('id="tabCn"');
const gwStart = html.indexOf('id="cardGatewayCtrl"');
const intlCard = html.slice(intlStart, cnStart);
const cnCard = html.slice(cnStart, gwStart);

assert.ok(/id="tabIntlCredits"[\s\S]*?总积分 · 临期积分 <span id="tabIntlExpiring"/.test(intlCard),
          '国际版卡片应在总积分旁边显示临期积分');
assert.ok(/id="tabCnCredits"[\s\S]*?总积分 · 临期积分 <span id="tabCnExpiring"/.test(cnCard),
          '国内版卡片应在总积分旁边显示临期积分');
assert.ok(html.includes('id="tabIntlExpiring"') && html.includes('id="tabCnExpiring"'),
          '两个版本各自有独立的临期积分节点');
assert.ok(html.includes("'临期积分：全部账号（含停用）在临期窗口内到期且有剩余的积分包之和'"),
          '临期积分提示应有英文词典条目');
assert.ok(html.includes("'临期积分：临期窗口未开启（设置→临期积分优先）'"),
          '窗口未开启提示应有英文词典条目');

/* ---- 行为：updateUI 按版本求和 ------------------------------------- */

dom.installDom({fetch: () => Promise.resolve({ok: true, status: 200,
  json: () => Promise.resolve({}), text: () => Promise.resolve('')})});

const realLog = console.log;
console.log = () => {};
let api;
try {
  api = new Function(script + `
    return { updateUI: updateUI };`)();
} catch(e) {
  console.log = realLog;
  console.error('脚本求值失败:', e.message);
  process.exit(1);
}
console.log = realLog;

const el = id => document.getElementById(id);
const text = id => { const n = el(id); return n ? String(n.textContent) : ''; };

window.ACCOUNTS = [
  // 国际版：启用 100（临期 30）+ 停用 50（临期 20）+ 启用 25（无临期）→ 总 175 / 临期 50
  {uid: 'i1', realm: 'intl', enabled: true,  credits: {remain: 100},
   expiringCredits: 30, expiringWindowDays: 7},
  {uid: 'i2', realm: 'intl', enabled: false, credits: {remain: 50},
   expiringCredits: 20, expiringWindowDays: 7},
  {uid: 'i3', realm: 'intl', enabled: true,  credits: {remain: 25},
   expiringCredits: 0, expiringWindowDays: 7},
  // 国内版：启用 200（临期 15）+ 停用 30（临期 10）→ 总 230 / 临期 25
  {uid: 'c1', realm: 'cn', enabled: true,  credits: {remain: 200},
   expiringCredits: 15, expiringWindowDays: 3},
  {uid: 'c2', realm: 'cn', enabled: false, credits: {remain: 30},
   expiringCredits: 10, expiringWindowDays: 3},
];

api.updateUI();

assert.strictEqual(text('tabIntlCredits'), '175', '国际版总积分不应受影响');
assert.strictEqual(text('tabIntlExpiring'), '50', '国际版临期积分应为全部账号（含停用）之和');
assert.strictEqual(text('tabCnCredits'), '230', '国内版总积分不应受影响');
assert.strictEqual(text('tabCnExpiring'), '25', '国内版临期积分应为全部账号（含停用）之和');
assert.strictEqual(el('tabIntlExpiring').style.color, 'var(--warn)', '有临期积分时用警示色');
assert.strictEqual(el('tabIntlExpiring').title,
                   '临期积分：全部账号（含停用）在临期窗口内到期且有剩余的积分包之和');

// 窗口关闭（0）：显示 —，提示未开启，而不是把 0 当成「没有临期积分」。
window.ACCOUNTS = [
  {uid: 'i1', realm: 'intl', enabled: true, credits: {remain: 100},
   expiringCredits: 0, expiringWindowDays: 0},
  {uid: 'c1', realm: 'cn', enabled: true, credits: {remain: 200},
   expiringCredits: 0, expiringWindowDays: 0},
];
api.updateUI();
assert.strictEqual(text('tabIntlExpiring'), '—', '窗口关闭时国际版显示 —');
assert.strictEqual(text('tabCnExpiring'), '—', '窗口关闭时国内版显示 —');
assert.ok(el('tabIntlExpiring').title.includes('临期窗口未开启'), '窗口关闭时提示未开启');

// 没有积分数据：显示 —，与总积分一致。
window.ACCOUNTS = [
  {uid: 'i1', realm: 'intl', enabled: true, credits: null,
   expiringCredits: 0, expiringWindowDays: 7},
  {uid: 'c1', realm: 'cn', enabled: true, credits: null,
   expiringCredits: 0, expiringWindowDays: 7},
];
api.updateUI();
assert.strictEqual(text('tabIntlCredits'), '—', '没有积分数据时总积分显示 —');
assert.strictEqual(text('tabIntlExpiring'), '—', '没有积分数据时临期积分显示 —');
assert.strictEqual(text('tabCnExpiring'), '—', '没有积分数据时国内版临期积分显示 —');

// 有积分数据但没有临期包：显示 0（不是 —），颜色回到普通前景色。
window.ACCOUNTS = [
  {uid: 'i1', realm: 'intl', enabled: true, credits: {remain: 100},
   expiringCredits: 0, expiringWindowDays: 7},
  {uid: 'c1', realm: 'cn', enabled: true, credits: {remain: 200},
   expiringCredits: 0, expiringWindowDays: 7},
];
api.updateUI();
assert.strictEqual(text('tabIntlExpiring'), '0', '没有临期包但窗口开启时显示 0');
assert.strictEqual(text('tabCnExpiring'), '0', '没有临期包但窗口开启时显示 0');
assert.strictEqual(el('tabIntlExpiring').style.color, 'var(--fg)', '0 不使用警示色');

console.log('_test_credits_expiring_card.js: all assertions passed');
