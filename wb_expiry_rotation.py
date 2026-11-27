# -*- coding: utf-8 -*-
"""wb_expiry_rotation.py —— 临期积分账号轮换 (Expiry rotation)

「临期积分优先」是软加权：临期账号分到的流量更多，其他账号仍然照常接单。
本模块是它的硬版本：按出口独立开关、独立周期，每轮从「积分最早到期」的账号
里挑 N 个，这一轮只让它们优先接单；名单全不可用时按配置回退到其他账号
（默认开启），关闭功能立即回到原来的派发行为。

规则
----
* 候选账号：该出口下凭证可用的账号。`include_disabled` 打开（默认）时手动
  停用的账号也参与；被选中时临时把 LLM 开关打开，轮换移出或功能关闭时恢复
  原来的开关状态。签到福利（tasksEnabled）永远不碰。
* 排序：按账号「最早会真正作废的积分包」剩余天数升序；没有积分数据的账号
  不参与判断（不猜）。窗口天数 > 0 时只收窗口内的账号；填 0 表示不限窗口。
* 名额：每轮最多 N 个；窗口内不足 N 个就有几个用几个；一个都没有时清空
  名单，派发回到完整账号池（不硬撑一个已经不该轮换的批次）。
* 下一轮：本轮结束时刻 + 周期（分钟）。状态落盘，重启后继续沿用当前名单和
  下一轮时刻，不会一重启就换一批。

与「临期积分优先」的关系：软加权仍然生效，但只在轮换名单内部决定先后；轮换
名单为空的出口完全回到原有逻辑。只依赖标准库。
"""

import json
import os
import random
import threading
import time

import wb_settings

STATE_NAME = "expiry_rotation.json"
STATE_VERSION = 1
REALMS = ("intl", "cn")

#: 每一轮最多刷新几个账号的积分快照。账号多时靠多轮补齐，避免一次全量刷。
REFRESH_LIMIT = 6
#: 刷新请求之间的拟人间隔（秒）。
REFRESH_GAP_MIN = 0.8
REFRESH_GAP_MAX = 1.2
#: 积分快照至少按这个年龄才算「旧」。credits_refresh_hours 更小也不会比它更勤。
MIN_REFRESH_AGE = 6 * 3600.0

_lock = threading.RLock()
_run_lock = threading.Lock()
_state = {"dir": None, "realms": {}}


def realm_label(realm):
    return "国际版" if realm == "intl" else "国内版"


# --------------------------------------------------------------- 状态存取

def _state_path(accounts_dir):
    return os.path.join(accounts_dir, STATE_NAME)


def _empty_realm_state():
    return {
        "selected": [],
        # 回退开启时额外保持启用的一个次优账号；不进入轮换名单，只在名单
        # 全不可用时被普通派发层选中。
        "standby": "",
        # uid -> 被轮换接管前的 enabled 值（只记被临时打开的账号）。
        "auto_enabled": {},
        "days": {},
        "selected_at": 0.0,
        "next_at": 0.0,
        "last_at": 0.0,
        "last_result": "",
        "last_detail": "",
    }


def _normalize_realm_state(raw):
    state = _empty_realm_state()
    if not isinstance(raw, dict):
        return state
    selected = []
    for uid in (raw.get("selected") or []):
        uid = str(uid or "")
        if uid and uid not in selected:
            selected.append(uid)
    state["selected"] = selected
    state["standby"] = str(raw.get("standby") or "")
    auto = {}
    for uid, value in (raw.get("auto_enabled") or {}).items():
        if isinstance(value, bool):
            auto[str(uid)] = value
    state["auto_enabled"] = auto
    days = {}
    for uid, value in (raw.get("days") or {}).items():
        try:
            days[str(uid)] = round(float(value), 2)
        except (TypeError, ValueError):
            continue
    state["days"] = days
    for key in ("selected_at", "next_at", "last_at"):
        try:
            state[key] = float(raw.get(key) or 0)
        except (TypeError, ValueError):
            state[key] = 0.0
    state["last_result"] = str(raw.get("last_result") or "")[:40]
    state["last_detail"] = str(raw.get("last_detail") or "")[:300]
    return state


def _clone_state(state):
    """A detached copy of one realm's state.

    The portable runtime trims stdlib modules aggressively (see
    release/portable_runtime.py), so this avoids `copy.deepcopy`: the state is
    only flat lists/dicts/scalars and a hand-written copy is exact.
    """
    state = state if isinstance(state, dict) else {}
    return {
        "selected": list(state.get("selected") or []),
        "standby": str(state.get("standby") or ""),
        "auto_enabled": dict((str(uid), bool(value))
                             for uid, value in
                             (state.get("auto_enabled") or {}).items()),
        "days": dict((str(uid), float(value))
                     for uid, value in (state.get("days") or {}).items()),
        "selected_at": float(state.get("selected_at") or 0),
        "next_at": float(state.get("next_at") or 0),
        "last_at": float(state.get("last_at") or 0),
        "last_result": str(state.get("last_result") or ""),
        "last_detail": str(state.get("last_detail") or ""),
    }


def _clone_realms(realms):
    return dict((realm, _clone_state((realms or {}).get(realm)))
                for realm in REALMS)


def _load(accounts_dir, now=None):
    """Return a detached copy of the per-realm state, loading once per dir."""
    with _lock:
        if _state["dir"] != accounts_dir:
            realms = {}
            try:
                with open(_state_path(accounts_dir), encoding="utf-8-sig") as fh:
                    raw = json.load(fh)
                stored = raw.get("realms") if isinstance(raw, dict) else raw
                if isinstance(stored, dict):
                    realms = stored
            except FileNotFoundError:
                pass
            except Exception:
                # 状态文件坏掉不该拖垮网关：当作没有轮换，下一轮重新选。
                realms = {}
            _state["dir"] = accounts_dir
            _state["realms"] = dict(
                (realm, _normalize_realm_state(realms.get(realm)))
                for realm in REALMS)
        return _clone_realms(_state["realms"])


def _save(accounts_dir, realms):
    """Persist the state atomically and refresh the in-memory copy."""
    payload = {
        "version": STATE_VERSION,
        "saved_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "realms": realms,
    }
    with _lock:
        _state["dir"] = accounts_dir
        _state["realms"] = _clone_realms(realms)
        path = _state_path(accounts_dir)
        tmp = path + ".tmp"
        try:
            os.makedirs(accounts_dir, exist_ok=True)
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(payload, fh, ensure_ascii=False, indent=2)
            os.replace(tmp, path)
            return True
        except Exception:
            return False


def reset_state():
    """Drop the module cache (tests simulating a restart)."""
    with _lock:
        _state["dir"] = None
        _state["realms"] = {}


# --------------------------------------------------------------- 候选与排序

def _candidates(pool, realm, cfg, now=None):
    """Accounts of one realm that may be rotated, in pool order.

    Disabled accounts are included only when `include_disabled` is on; the
    selection step temporarily enables the ones it picks. Accounts the
    upstream has restricted, or that are parked by a breaker / cooldown /
    balance guard right now, are skipped: they could not serve this round, so
    spending a slot on them would just waste the rotation.
    """
    now = time.time() if now is None else now
    include_disabled = bool(cfg.get("include_disabled", True))
    out = []
    for account in list(getattr(pool, "accounts", ()) or ()):
        if getattr(account, "realm", "") != realm:
            continue
        if not getattr(account, "access_token", ""):
            continue
        if getattr(account, "token_expired", False):
            continue
        if not include_disabled and not getattr(account, "enabled", False):
            continue
        penalties = (
            getattr(account, "restricted_until", 0.0),
            getattr(account, "breaker_until", 0.0),
            getattr(account, "degrade_until", 0.0),
            getattr(account, "cooldown_until", 0.0),
            getattr(account, "balance_until", 0.0),
        )
        if max([float(value or 0) for value in penalties] + [0.0]) > now:
            continue
        try:
            if account.daily_limit_blocked():
                continue
        except Exception:
            pass
        out.append(account)
    return out


def _refresh_ttl(accounts_dir):
    """How old a credit snapshot may be before this module refreshes it."""
    try:
        hours = float(wb_settings.credits_refresh_hours(accounts_dir))
    except (TypeError, ValueError):
        hours = 12.0
    # 后台刷新被关掉（0）时仍然刷新，否则排序会永远基于旧数据；但也不会比
    # MIN_REFRESH_AGE 更勤。
    if hours <= 0:
        hours = 12.0
    return max(MIN_REFRESH_AGE, hours * 3600.0)


def _credits_age(account, now=None):
    now = time.time() if now is None else now
    credits = getattr(account, "credits", None)
    updated = credits.get("updated_at") if isinstance(credits, dict) else None
    try:
        return max(0.0, now - float(updated))
    except (TypeError, ValueError):
        return float("inf")


def _refresh_stale(accounts_dir, candidates, log, now=None):
    """Refresh the oldest stale credit snapshots, at most REFRESH_LIMIT.

    The sort is by age so an account that has never been read is refreshed
    first. One network failure never aborts the round; the account simply
    keeps its older snapshot and is judged on it.
    """
    now = time.time() if now is None else now
    ttl = _refresh_ttl(accounts_dir)
    stale = [a for a in candidates if _credits_age(a, now) >= ttl]
    stale.sort(key=lambda a: _credits_age(a, now), reverse=True)
    refreshed = 0
    for index, account in enumerate(stale[:REFRESH_LIMIT]):
        if index:
            time.sleep(random.uniform(REFRESH_GAP_MIN, REFRESH_GAP_MAX))
        try:
            account.fetch_credits()
            refreshed += 1
        except Exception as exc:
            log("临期轮换：刷新账号 [%s] 积分失败: %s"
                % (str(account.uid)[:8], exc))
    if refreshed:
        log("临期轮换：已刷新 %d 个账号的积分快照" % refreshed)
    return refreshed


def _ranked(candidates, window_days, now=None):
    """(days_left, uid, account) for accounts whose credits really expire.

    `window_days` 0 means no upper bound (sort by soonest anyway); a positive
    window drops accounts whose soonest package is farther out. Accounts with
    no usable expiry data are not guessed at - they stay out of the ranking.
    """
    rows = []
    for account in candidates:
        try:
            days = account.soonest_expiring_days()
        except Exception:
            days = None
        if days is None:
            continue
        try:
            days = float(days)
        except (TypeError, ValueError):
            continue
        if window_days > 0 and days > window_days:
            continue
        rows.append((days, str(account.uid or ""), account))
    rows.sort(key=lambda item: (item[0], item[1]))
    return rows


# --------------------------------------------------------------- 启用状态

def _apply_selection(pool, realm, chosen_uids, auto, log):
    """Enable this round's accounts and restore the ones that left the list.

    Only `enabled` (LLM dispatch) is touched; `tasksEnabled` is a different
    switch and must keep whatever the operator set. The previous value of an
    account this module enabled is kept in `auto` and restored when the
    account leaves the rotation or the feature is turned off.
    """
    chosen = set(chosen_uids)
    auto = dict(auto or {})
    restored = []
    for uid in sorted(auto):
        if uid in chosen:
            continue
        baseline = bool(auto[uid])
        account = pool.get(uid)
        if account is not None and bool(getattr(account, "enabled", False)) != baseline:
            account.enabled = baseline
            try:
                account.save(pool.dir)
                restored.append(uid)
            except Exception as exc:
                log("临期轮换：恢复账号 [%s] 的 LLM 开关失败: %s"
                    % (uid[:8], exc))
                continue
        auto.pop(uid, None)
    enabled = []
    for uid in sorted(chosen):
        account = pool.get(uid)
        if account is None or getattr(account, "enabled", False):
            continue
        auto[uid] = False
        account.enabled = True
        try:
            account.save(pool.dir)
            enabled.append(uid)
        except Exception as exc:
            auto.pop(uid, None)
            log("临期轮换：临时启用账号 [%s] 失败: %s" % (uid[:8], exc))
    if restored:
        log("临期轮换[%s]：恢复 %d 个账号原来的 LLM 开关"
            % (realm_label(realm), len(restored)))
    if enabled:
        log("临期轮换[%s]：临时启用 %d 个临期账号"
            % (realm_label(realm), len(enabled)))
    return auto


# --------------------------------------------------------------- 单轮执行

def _run_realm(pool, realm, cfg, state, log, now):
    """Choose and apply one realm's round; returns the selected uid set."""
    window_days = max(0, int(cfg.get("window_days") or 0))
    interval = max(1, int(cfg.get("interval_minutes") or 60))
    limit = max(1, int(cfg.get("accounts") or 1))
    candidates = _candidates(pool, realm, cfg, now=now)
    if cfg.get("refresh_credits", True) and candidates:
        _refresh_stale(pool.dir, candidates, log, now=now)
    ranked = _ranked(candidates, window_days, now=now)
    picked = ranked[:limit]
    chosen = [str(account.uid) for _, _, account in picked]
    days = dict((str(account.uid), round(days_left, 2))
                for days_left, _, account in picked)
    # 回退开启时多留一个「次优临期」账号并保持启用：它不进入轮换名单（正常
    # 派发绝不会先选它），只在名单全不可用（冷却 / 达日限额 / 凭证失效）时
    # 被普通派发层选中。这样只选 1 个号也不会让整个出口空转。窗口内的账号
    # 不够时，备用从窗口外按同一「最早到期」顺序继续取。
    standby_uid = ""
    if cfg.get("fallback", True):
        pool_ranked = ranked
        if len(ranked) <= limit:
            pool_ranked = _ranked(candidates, 0, now=now)
        for _, uid, _account in pool_ranked:
            if uid not in chosen:
                standby_uid = uid
                break
    keep = chosen + ([standby_uid] if standby_uid else [])
    auto = _apply_selection(pool, realm, keep, state.get("auto_enabled"), log)
    if picked:
        detail = "选中 " + "、".join(
            "%s(%.1f 天)" % (str(account.uid)[:8], days_left)
            for days_left, _, account in picked)
        if standby_uid:
            detail += "，备用 %s" % standby_uid[:8]
        result = "selected"
    elif window_days > 0:
        detail = "窗口 %d 天内没有积分临期账号" % window_days
        result = "none"
    else:
        detail = "没有可判断到期时间的账号"
        result = "none"
    state.update({
        "selected": chosen,
        "standby": standby_uid,
        "auto_enabled": auto,
        "days": days,
        "selected_at": now,
        "next_at": now + interval * 60.0,
        "last_at": now,
        "last_result": result,
        "last_detail": detail,
    })
    log("临期轮换[%s]：%s；%d 分钟后下一轮"
        % (realm_label(realm), detail, interval))
    return set(chosen)


def run(pool, log=None, realm=None, force=False, refresh=None, now=None):
    """Advance every due realm (or just `realm` when given).

    `force` ignores the next-run clock (panel button / settings save);
    `refresh` overrides the config's refresh-before-choose switch when not
    None. Returns the read-only snapshot the API hands to the panel.
    """
    log = log or (lambda msg: None)
    accounts_dir = (getattr(pool, "dir", "") or "") if pool is not None else ""
    if pool is None or not accounts_dir:
        return snapshot(pool)
    if not _run_lock.acquire(blocking=False):
        return snapshot(pool)
    try:
        cfg = wb_settings.expiry_rotation_config(accounts_dir)
        if refresh is not None:
            cfg["refresh_credits"] = bool(refresh)
        stamp = time.time() if now is None else now
        realms = _load(accounts_dir, now=stamp)
        selection = {}
        dirty = False
        for target in REALMS:
            state = realms.setdefault(target, _empty_realm_state())
            if realm and target != realm:
                selection[target] = set(state.get("selected") or ())
                continue
            # 把全局开关合进这一出口的配置，_run_realm 只读一个字典。
            settings = dict(cfg[target])
            settings["fallback"] = cfg.get("fallback", True)
            settings["include_disabled"] = cfg.get("include_disabled", True)
            settings["refresh_credits"] = cfg.get("refresh_credits", True)
            if not settings.get("enabled"):
                if (state.get("selected") or state.get("standby")
                        or state.get("auto_enabled")):
                    _apply_selection(pool, target, [], state.get("auto_enabled"), log)
                    state["selected"] = []
                    state["standby"] = ""
                    state["days"] = {}
                    state["next_at"] = 0.0
                    state["last_result"] = "disabled"
                    state["last_detail"] = "开关已关闭，已恢复账号原来的开关"
                    log("临期轮换[%s]：已关闭，恢复账号原来的 LLM 开关"
                        % realm_label(target))
                    dirty = True
                selection[target] = set()
                continue
            due = (force or not state.get("next_at")
                   or stamp >= float(state.get("next_at") or 0))
            if not due:
                selection[target] = set(state.get("selected") or ())
                continue
            selection[target] = _run_realm(pool, target, settings, state, log,
                                           stamp)
            dirty = True
        if dirty:
            _save(accounts_dir, realms)
        pool.apply_expiry_rotation(selection, fallback=cfg.get("fallback", True))
        return snapshot(pool)
    finally:
        _run_lock.release()


def run_due(pool, log=None):
    """The scheduler's cheap 30-second entry point."""
    return run(pool, log, force=False)


def run_now(pool, log=None, realm=None):
    """Panel's "立即轮换": ignore the clock for one/all realms."""
    return run(pool, log, realm=realm, force=True)


def apply_config(pool, log=None):
    """Apply a just-saved config immediately.

    Uses the cached credit snapshots (no upstream calls) so a settings save
    stays fast; the scheduler's next due cycle refreshes them as configured.
    Disabled realms are restored here, not at the next tick.
    """
    return run(pool, log, force=True, refresh=False)


def boot(pool, log=None):
    """Restore the persisted selection when the gateway starts.

    A selection that was active before the restart keeps its accounts enabled
    and its remaining interval. Realms whose config is now off have their
    temporary switches restored here, before the first request is served.
    """
    log = log or (lambda msg: None)
    accounts_dir = (getattr(pool, "dir", "") or "") if pool is not None else ""
    if pool is None or not accounts_dir:
        return {}
    cfg = wb_settings.expiry_rotation_config(accounts_dir)
    realms = _load(accounts_dir)
    selection = {}
    changed = False
    for realm in REALMS:
        state = realms.setdefault(realm, _empty_realm_state())
        if not cfg[realm].get("enabled"):
            if (state.get("selected") or state.get("standby")
                    or state.get("auto_enabled")):
                _apply_selection(pool, realm, [], state.get("auto_enabled"), log)
                state["selected"] = []
                state["standby"] = ""
                state["days"] = {}
                state["next_at"] = 0.0
                state["last_result"] = "disabled"
                state["last_detail"] = "启动时开关关闭，已恢复账号原来的开关"
                changed = True
            selection[realm] = set()
            continue
        selected = []
        for uid in (state.get("selected") or []):
            account = pool.get(uid)
            if account is None or account.realm != realm:
                continue
            selected.append(uid)
            if not getattr(account, "enabled", False):
                # 状态里记着它是被轮换打开的（baseline=False），重启后账号
                # 文件理论上也是 True；这里兜住「文件被手工改回关」的情况。
                state.setdefault("auto_enabled", {})[uid] = state.get(
                    "auto_enabled", {}).get(uid, False)
                account.enabled = True
                try:
                    account.save(pool.dir)
                except Exception as exc:
                    log("临期轮换：启动时启用账号 [%s] 失败: %s"
                        % (uid[:8], exc))
        standby = str(state.get("standby") or "")
        standby_account = pool.get(standby) if standby else None
        if (standby_account is None or standby_account.realm != realm
                or standby in selected):
            standby = ""
        else:
            if not getattr(standby_account, "enabled", False):
                state.setdefault("auto_enabled", {})[standby] = state.get(
                    "auto_enabled", {}).get(standby, False)
                standby_account.enabled = True
                try:
                    standby_account.save(pool.dir)
                except Exception as exc:
                    log("临期轮换：启动时启用备用账号 [%s] 失败: %s"
                        % (standby[:8], exc))
        if state.get("standby") != standby:
            state["standby"] = standby
            changed = True
        if state.get("selected") != selected:
            state["selected"] = selected
            state["days"] = dict(
                (uid, days) for uid, days in (state.get("days") or {}).items()
                if uid in selected)
            changed = True
        if selected and not state.get("next_at"):
            state["next_at"] = time.time() + max(
                1, int(cfg[realm].get("interval_minutes") or 60)) * 60.0
            changed = True
        selection[realm] = set(selected)
    if changed:
        _save(accounts_dir, realms)
    pool.apply_expiry_rotation(selection, fallback=cfg.get("fallback", True))
    if any(selection.values()):
        summary = "、".join(
            "%s %d 个" % (realm_label(realm), len(uids))
            for realm, uids in selection.items() if uids)
        log("临期轮换：启动后沿用上一轮的名单（%s）" % summary)
    return snapshot(pool)


# --------------------------------------------------------------- 展示

def _account_view(pool, uid, days):
    uid = str(uid or "")
    if not uid:
        return None
    account = pool.get(uid) if pool is not None else None
    nickname = str(getattr(account, "nickname", "") or "")
    return {
        "uid": uid,
        "uid8": uid[:8],
        "nickname": nickname or uid[:8],
        "days": (days or {}).get(uid),
    }


def snapshot(pool=None):
    """Read-only view for the panel: config, per-realm state and names."""
    accounts_dir = (getattr(pool, "dir", "") or "") if pool is not None else ""
    if not accounts_dir:
        return {"server_now": time.time(),
                "config": wb_settings.default_expiry_rotation_config(),
                "realms": {}}
    cfg = wb_settings.expiry_rotation_config(accounts_dir)
    realms = _load(accounts_dir)
    out_realms = {}
    for realm in REALMS:
        state = realms.get(realm) or _empty_realm_state()
        selected = list(state.get("selected") or [])
        accounts = []
        for uid in selected:
            account = pool.get(uid) if pool is not None else None
            nickname = ""
            if account is not None:
                nickname = str(account.nickname or "")
            accounts.append({
                "uid": uid,
                "uid8": uid[:8],
                "nickname": nickname or uid[:8],
                "days": (state.get("days") or {}).get(uid),
            })
        out_realms[realm] = {
            "enabled": bool(cfg[realm].get("enabled")),
            "interval_minutes": int(cfg[realm].get("interval_minutes") or 0),
            "accounts": int(cfg[realm].get("accounts") or 0),
            "window_days": int(cfg[realm].get("window_days") or 0),
            "selected": selected,
            "selected_accounts": accounts,
            "standby": str(state.get("standby") or ""),
            "standby_account": _account_view(pool, state.get("standby"),
                                             state.get("days") or {}),
            "days": dict(state.get("days") or {}),
            "selected_at": float(state.get("selected_at") or 0),
            "next_at": float(state.get("next_at") or 0),
            "last_at": float(state.get("last_at") or 0),
            "last_result": str(state.get("last_result") or ""),
            "last_detail": str(state.get("last_detail") or ""),
        }
    return {
        "server_now": time.time(),
        "config": cfg,
        "realms": out_realms,
    }
