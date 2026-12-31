/* 卡片上的「临期积分」：国际版 / 国内版分开统计，放在总积分旁边。
 *
 * 后端在账号视图里给出 expiringCredits（当前生效临期窗口内会真正作废的剩余
 * 积分之和）与 expiringWindowDays（窗口天数，0 = 未开启）；updateUI 按版本
 * 求和，与总积分同口径（全部账号，含停用）。窗口未开启或没有积分数据时显示
 * 「—」，不猜数。
 *
 * 鼠标移到临期积分数字上弹出明细（data-tip，多语言版本放 data-tip-en /
 * data-tip-hant）：逐包列出到期时间、剩余积分与账号昵称，按到期时间升序；
 * 卡片右下角显示该版本最近一个将作废积分包的倒计时与积分数量
 * （soonestExpiring，不受临期窗口限制）。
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
assert.ok(html.includes('id="tabIntlNearestExpiry"') && html.includes('id="tabCnNearestExpiry"'),
          '两个版本各自有最近到期倒计时节点（卡片右下角）');
assert.ok(intlCard.includes('id="tabIntlNearestExpiry"') && cnCard.includes('id="tabCnNearestExpiry"'),
          '最近到期节点应位于对应版本卡片内');
assert.ok(html.includes("'临期积分：全部账号（含停用）在临期窗口内到期且有剩余的积分包之和'"),
          '临期积分提示应有英文词典条目');
assert.ok(html.includes("'临期积分：临期窗口未开启（设置→临期积分优先）'"),
          '窗口未开启提示应有英文词典条目');
assert.ok(html.includes("'临期积分：{sum}（{win} 天内到期，全部账号含停用）'"),
          '悬浮窗明细模板应有英文词典条目');
assert.ok(html.includes("'最近 {when} 天后 · {remain} 积分过期'"),
          '最近到期倒计时模板应有英文词典条目');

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
const tip = (id, attr) => {
  const n = el(id);
  return n ? String(n.getAttribute(attr || 'data-tip') || '') : '';
};

window.ACCOUNTS = [
  // 国际版：启用 100（临期 30）+ 停用 50（临期 20）+ 启用 25（无临期）→ 总 175 / 临期 50
  {uid: 'i1', nickname: '国际甲', realm: 'intl', enabled: true,  credits: {remain: 100},
   expiringCredits: 30, expiringWindowDays: 7,
   expiringPackages: [
     {days_left: 5, remain: 30, expire_time: '2027-01-05 12:00:00', name: 'pkgA'},
   ],
   soonestExpiring: {days_left: 5, remain: 30, expire_time: '2027-01-05 12:00:00', name: 'pkgA'}},
  {uid: 'i2', nickname: '国际乙', realm: 'intl', enabled: false, credits: {remain: 50},
   expiringCredits: 20, expiringWindowDays: 7,
   expiringPackages: [
     {days_left: 2.5, remain: 20, expire_time: '2027-01-02 08:30:00', name: 'pkgB'},
   ],
   soonestExpiring: {days_left: 2.5, remain: 20, expire_time: '2027-01-02 08:30:00', name: 'pkgB'}},
  {uid: 'i3', nickname: '国际丙', realm: 'intl', enabled: true,  credits: {remain: 25},
   expiringCredits: 0, expiringWindowDays: 7,
   expiringPackages: [],
   soonestExpiring: {days_left: 20, remain: 25, expire_time: '2027-01-20 12:00:00', name: 'pkgC'}},
  // 国内版：启用 200（临期 15）+ 停用 30（临期 10）→ 总 230 / 临期 25
  {uid: 'c1', nickname: '国内甲', realm: 'cn', enabled: true,  credits: {remain: 200},
   expiringCredits: 15, expiringWindowDays: 3,
   expiringPackages: [
     {days_left: 1, remain: 15, expire_time: '2027-01-01 00:00:00', name: 'pkgD'},
   ],
   soonestExpiring: {days_left: 1, remain: 15, expire_time: '2027-01-01 00:00:00', name: 'pkgD'}},
  {uid: 'c2', nickname: '国内乙', realm: 'cn', enabled: false, credits: {remain: 30},
   expiringCredits: 10, expiringWindowDays: 3,
   expiringPackages: [
     {days_left: 2, remain: 10, expire_time: '2027-01-02 00:00:00', name: 'pkgE'},
   ],
   soonestExpiring: {days_left: 2, remain: 10, expire_time: '2027-01-02 00:00:00', name: 'pkgE'}},
];

api.updateUI();

assert.strictEqual(text('tabIntlCredits'), '175', '国际版总积分不应受影响');
assert.strictEqual(text('tabIntlExpiring'), '50', '国际版临期积分应为全部账号（含停用）之和');
assert.strictEqual(text('tabCnCredits'), '230', '国内版总积分不应受影响');
assert.strictEqual(text('tabCnExpiring'), '25', '国内版临期积分应为全部账号（含停用）之和');
assert.strictEqual(el('tabIntlExpiring').style.color, 'var(--warn)', '有临期积分时用警示色');

// 悬浮窗：逐包列出到期时间、剩余积分、账号昵称，按到期时间升序。
const intlTip = tip('tabIntlExpiring');
assert.ok(intlTip.startsWith('临期积分：50（7 天内到期，全部账号含停用）'),
          '悬浮窗首行应给出窗口与合计，实得: ' + JSON.stringify(intlTip));
assert.ok(intlTip.includes('\n2027-01-02 08:30 到期 · 20 积分 · 国际乙\n2027-01-05 12:00 到期 · 30 积分 · 国际甲'),
          '悬浮窗应按到期时间升序列出每个积分包，实得: ' + JSON.stringify(intlTip));
assert.ok(!intlTip.includes('pkgC'), '窗口外的包不应出现在悬浮窗里');
const cnTip = tip('tabCnExpiring');
assert.ok(cnTip.startsWith('临期积分：25（3 天内到期，全部账号含停用）'), '国内版悬浮窗应使用自己的窗口');
assert.ok(cnTip.includes('2027-01-01 00:00 到期 · 15 积分 · 国内甲'));
assert.ok(cnTip.includes('2027-01-02 00:00 到期 · 10 积分 · 国内乙'));

// 多语言版本：英文与正体中文（换行保留，昵称不参与翻译）。
const intlTipEn = tip('tabIntlExpiring', 'data-tip-en');
assert.ok(intlTipEn.startsWith('Expiring credits: 50 (7-day window, all accounts including disabled)'),
          '英文悬浮窗首行，实得: ' + JSON.stringify(intlTipEn));
assert.ok(intlTipEn.includes('\n2027-01-02 08:30 expires · 20 credits · 国际乙'),
          '英文悬浮窗应保留换行与昵称原文');
const intlTipHant = tip('tabIntlExpiring', 'data-tip-hant');
assert.ok(intlTipHant.startsWith('臨期積分：50（7 天內到期，全部帳號含停用）'),
          '正體中文悬浮窗首行，实得: ' + JSON.stringify(intlTipHant));

// 卡片右下角：最近一个将作废积分包的倒计时 + 积分数量（含停用账号）。
assert.strictEqual(text('tabIntlNearestExpiry'), '最近 2.5 天后 · 20 积分过期',
                   '国际版右下角应显示最近到期的倒计时与积分');
assert.strictEqual(el('tabIntlNearestExpiry').style.color, 'var(--bad)', '3 天内到期用警示色');
assert.strictEqual(text('tabCnNearestExpiry'), '最近 1.0 天后 · 15 积分过期',
                   '国内版右下角应显示最近到期的倒计时与积分');

// 窗口关闭（0）：临期积分显示 —，提示未开启；右下角最近到期照常显示。
window.ACCOUNTS = [
  {uid: 'i1', nickname: '国际甲', realm: 'intl', enabled: true, credits: {remain: 100},
   expiringCredits: 0, expiringWindowDays: 0, expiringPackages: [],
   soonestExpiring: {days_left: 12, remain: 40, expire_time: '2027-01-12 00:00:00', name: 'pkg'}},
  {uid: 'c1', nickname: '国内甲', realm: 'cn', enabled: true, credits: {remain: 200},
   expiringCredits: 0, expiringWindowDays: 0, expiringPackages: [],
   soonestExpiring: {days_left: 4, remain: 8, expire_time: '2027-01-04 00:00:00', name: 'pkg'}},
];
api.updateUI();
assert.strictEqual(text('tabIntlExpiring'), '—', '窗口关闭时国际版显示 —');
assert.strictEqual(text('tabCnExpiring'), '—', '窗口关闭时国内版显示 —');
assert.ok(tip('tabIntlExpiring').includes('临期窗口未开启'), '窗口关闭时提示未开启');
assert.strictEqual(text('tabIntlNearestExpiry'), '最近 12 天后 · 40 积分过期',
                   '窗口关闭时右下角仍显示最近到期（不受窗口限制）');
assert.strictEqual(text('tabCnNearestExpiry'), '最近 4.0 天后 · 8 积分过期',
                   '窗口关闭时国内版右下角仍显示最近到期');

// 没有积分数据：显示 —，悬浮窗说明暂无数据，右下角显示无临期积分。
window.ACCOUNTS = [
  {uid: 'i1', realm: 'intl', enabled: true, credits: null,
   expiringCredits: 0, expiringWindowDays: 7, expiringPackages: [], soonestExpiring: null},
  {uid: 'c1', realm: 'cn', enabled: true, credits: null,
   expiringCredits: 0, expiringWindowDays: 7, expiringPackages: [], soonestExpiring: null},
];
api.updateUI();
assert.strictEqual(text('tabIntlCredits'), '—', '没有积分数据时总积分显示 —');
assert.strictEqual(text('tabIntlExpiring'), '—', '没有积分数据时临期积分显示 —');
assert.strictEqual(text('tabCnExpiring'), '—', '没有积分数据时国内版临期积分显示 —');
assert.ok(tip('tabIntlExpiring').includes('暂无积分数据'), '没有积分数据时悬浮窗说明暂无数据');
assert.strictEqual(text('tabIntlNearestExpiry'), '无临期积分', '没有最近到期包时显示无临期积分');
assert.strictEqual(text('tabCnNearestExpiry'), '无临期积分');

// 有积分数据但没有临期包：显示 0（不是 —），颜色回到普通前景色；
// 悬浮窗说明窗口内没有将作废的积分包；右下角仍显示最近到期（窗口外）。
window.ACCOUNTS = [
  {uid: 'i1', nickname: '国际甲', realm: 'intl', enabled: true, credits: {remain: 100},
   expiringCredits: 0, expiringWindowDays: 7, expiringPackages: [],
   soonestExpiring: {days_left: 20, remain: 25, expire_time: '2027-01-20 12:00:00', name: 'pkg'}},
  {uid: 'c1', realm: 'cn', enabled: true, credits: {remain: 200},
   expiringCredits: 0, expiringWindowDays: 7, expiringPackages: [],
   soonestExpiring: null},
];
api.updateUI();
assert.strictEqual(text('tabIntlExpiring'), '0', '没有临期包但窗口开启时显示 0');
assert.strictEqual(text('tabCnExpiring'), '0', '没有临期包但窗口开启时显示 0');
assert.strictEqual(el('tabIntlExpiring').style.color, 'var(--fg)', '0 不使用警示色');
assert.ok(tip('tabIntlExpiring').includes('窗口内没有将作废的积分包'),
          '窗口内没有临期包时悬浮窗应说明');
assert.strictEqual(text('tabIntlNearestExpiry'), '最近 20 天后 · 25 积分过期',
                   '最近到期不受临期窗口限制');
assert.strictEqual(text('tabCnNearestExpiry'), '无临期积分');

// 相同到期时间聚合：同一账号多包 + 不同账号同一时刻合并为一行，积分合计、昵称去重。
window.ACCOUNTS = [
  {uid: 'i1', nickname: '甲', realm: 'intl', enabled: true, credits: {remain: 100},
   expiringCredits: 117.78, expiringWindowDays: 7,
   expiringPackages: [
     {days_left: 0.2, remain: 75, expire_time: '2026-12-31 23:59:59', name: 'a'},
     {days_left: 0.2, remain: 25, expire_time: '2026-12-31 23:59:59', name: 'b'},
     {days_left: 0.2, remain: 17.78, expire_time: '2026-12-31 23:59:59', name: 'c'},
   ],
   soonestExpiring: {days_left: 0.2, remain: 75, expire_time: '2026-12-31 23:59:59', name: 'a'}},
  {uid: 'i2', nickname: '乙', realm: 'intl', enabled: true, credits: {remain: 50},
   expiringCredits: 16.31, expiringWindowDays: 7,
   expiringPackages: [
     {days_left: 0.2, remain: 16.31, expire_time: '2026-12-31 23:59:59', name: 'd'},
   ],
   soonestExpiring: {days_left: 0.2, remain: 16.31, expire_time: '2026-12-31 23:59:59', name: 'd'}},
];
api.updateUI();
const agg = tip('tabIntlExpiring');
assert.ok(agg.includes('\n2026-12-31 23:59 到期 · 134.09 积分 · 甲、乙'),
          '相同到期时间应聚合为一行（积分合计、昵称去重），实得: ' + JSON.stringify(agg));
assert.strictEqual(agg.split('\n').length, 2, '同时间多包多号只留一行（首行 + 1 行明细）');
const aggEn = tip('tabIntlExpiring', 'data-tip-en');
assert.ok(aggEn.includes('\n2026-12-31 23:59 expires · 134.09 credits · 甲, 乙'),
          '英文聚合行昵称用逗号分隔，实得: ' + JSON.stringify(aggEn));
assert.ok(!agg.includes('75 积分') && !agg.includes('25 积分'), '同时间的原始包不应重复列出');

// 没有到期时间戳的包：用「N 天后到期」兜底。
window.ACCOUNTS = [
  {uid: 'i1', nickname: '国际甲', realm: 'intl', enabled: true, credits: {remain: 100},
   expiringCredits: 30, expiringWindowDays: 7,
   expiringPackages: [{days_left: 2.3, remain: 30, expire_time: '', name: 'pkg'}],
   soonestExpiring: {days_left: 2.3, remain: 30, expire_time: '', name: 'pkg'}},
];
api.updateUI();
assert.ok(tip('tabIntlExpiring').includes('2.3 天后到期 · 30 积分 · 国际甲'),
          '缺到期时间戳时用天数兜底，实得: ' + JSON.stringify(tip('tabIntlExpiring')));

console.log('_test_credits_expiring_card.js: all assertions passed');
