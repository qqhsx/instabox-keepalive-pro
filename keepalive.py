#!/usr/bin/env python3
"""instabox-keepalive-pro — InstaBox 免费档云机器保活（GitHub Actions / 任意 VPS 通用）

核心机制（官方文档 2026-12 实测确认）：
- 免费档每次运行从 maxRunMinutes=120 起算。快到点时（剩 5 分钟）平台回看
  "过去 30 分钟真实使用分钟数"决定延长：>=5 分钟 -> +120；1~4 分钟 -> +30；
  0 -> 到点强制暂停并进入阶梯冷却。单轮上限 480 分钟。
- Activity Lease 和 wake 只防"空闲暂停"，**不算真实使用**，无法延长运行时长。
- exec 命令、文件访问、端口请求、SSH/终端流量、CPU 负载才算真实使用。
- 达到 max-run 上限的暂停有阶梯冷却（第2次 60-75 分钟，第3次 120-135 分钟）；
  手动 suspend->resume 无冷却，且重置阶梯计数与 runStartedAt 计时。

因此本脚本三重保险：
1. 每轮 exec 一条轻量命令产生"真实使用"，驱动平台自动延长上限（120->480）；
2. 每轮续租 Activity Lease，防 30 分钟空闲暂停；
3. 剩余额度低于阈值时主动 suspend->resume（无冷却）重置计时，兜底防强制暂停。

仅使用 Python 标准库，Python >= 3.8。
"""

import json
import os
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone


def log(msg):
    print(f"[{datetime.now(timezone.utc).strftime('%m-%d %H:%M:%S')}Z] {msg}", flush=True)


def _env(name, default):
    """读取环境变量；未设置或为空字符串时返回默认值。
    GitHub Actions 中 `${{ vars.X }}` 对未定义变量会产生空字符串，必须当作未设置。
    """
    v = os.environ.get(name)
    if v is None or v.strip() == "":
        return default
    return v.strip()


def _env_int(name, default):
    try:
        return int(_env(name, str(default)))
    except ValueError:
        log(f"环境变量 {name} 不是数字，使用默认值 {default}")
        return default


API_BASE = _env("INSTABOX_API_URL", "https://api.instabox.sh").rstrip("/")
LEASE_NAME = _env("INSTABOX_LEASE", "keepalive")
LEASE_TTL = _env_int("INSTABOX_LEASE_TTL", 900)       # 30-3600 秒
RENEW_EVERY = _env_int("INSTABOX_RENEW_EVERY", 300)   # 5 分钟一轮：30 分钟窗口内 >=5 次使用
AUTO_RESUME = _env("INSTABOX_AUTO_RESUME", "1") == "1"
# 剩余额度低于此值时主动轮换（用户 2026-12-07 确认开启：避免触顶 480min 进入阶梯冷却）
ROTATE_BEFORE_MIN = _env_int("INSTABOX_ROTATE_BEFORE_MIN", 40)
# 默认开启：剩余<40min 时 suspend->resume（手动暂停无冷却、重置计时与阶梯计数）。
# 轮换期间控制台会短暂显示"暂停"（约10秒）后自动恢复，属正常现象。
AUTO_ROTATE = _env("INSTABOX_AUTO_ROTATE", "1") == "1"
USE_CMD = _env("INSTABOX_USE_CMD", "true")            # 产生"真实使用"的轻量命令
KEEP_WINDOW = _env("INSTABOX_KEEP_WINDOW", "")        # 北京时间小时, 如 9-23
POLL_GAP = _env_int("INSTABOX_WAKE_GAP", 5)
POLL_TRIES = _env_int("INSTABOX_WAKE_TRIES", 12)

BEIJING_TZ = timezone(timedelta(hours=8))


def http(method, path, key, body=None, timeout=30, idem=False):
    """idem=True 时自动附加唯一 Idempotency-Key（start/stop/suspend/resume/wake 等
    状态变更端点强制要求，缺失会返回 400 bad_request）。"""
    headers = {
        "X-API-Key": key,
        "Content-Type": "application/json",
        "User-Agent": "instabox-keepalive-pro/2.0",
    }
    if idem:
        import uuid
        headers["Idempotency-Key"] = uuid.uuid4().hex
    req = urllib.request.Request(
        API_BASE + path,
        data=json.dumps(body).encode() if body is not None else None,
        method=method,
        headers=headers,
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode("utf-8", "replace")
    except urllib.error.URLError as e:
        return 0, str(e.reason)


def parse_iso(ts):
    if not ts:
        return None
    try:
        return datetime.fromisoformat(ts.replace("Z", "+00:00"))
    except (ValueError, AttributeError):
        return None


def collect_accounts():
    slots = {}
    raw = os.environ.get("INSTABOX_API_KEY", "")
    for i, k in enumerate([x.strip() for x in raw.split(",") if x.strip()]):
        slots[i + 1] = k
    for n in range(2, 31):
        v = os.environ.get(f"INSTABOX_API_KEY_{n}", "").strip()
        if v:
            slots[n] = v
    accounts = []
    for n in sorted(slots):
        machine = os.environ.get(f"INSTABOX_MACHINE_{n}") or os.environ.get("INSTABOX_MACHINE", "")
        accounts.append({"no": n, "key": slots[n], "machine": machine.strip()})
    return accounts


def list_machines(key):
    code, body = http("GET", "/v1/machines", key)
    if code == 401:
        # 密钥失效/被吊销：这是致命错误，必须显式暴露，不能再被吞成普通 error 造成"假绿"
        raise RuntimeError(
            "API key 无效或已被吊销（401）。请到 https://dashboard.instabox.sh/api-keys "
            "创建新的 API key，并更新 GitHub 仓库 Settings → Secrets and variables → Actions "
            "中的 INSTABOX_API_KEY。" + body[:160]
        )
    if code != 200:
        raise RuntimeError(f"GET /v1/machines -> {code}: {body[:200]}")
    try:
        data = json.loads(body)
    except json.JSONDecodeError:
        raise RuntimeError(f"GET /v1/machines 返回非 JSON（前 120 字符）: {body[:120]}")
    return data if isinstance(data, list) else data.get("machines", data.get("items", []))


def pick_machines(machines, machine_filter):
    if not machine_filter or machine_filter.lower() == "all":
        return machines
    wanted = {x.strip() for x in machine_filter.split(",") if x.strip()}
    return [m for m in machines if m.get("name") in wanted or m.get("id") in wanted]


def machine_id(m):
    return m.get("id") or m.get("machineId") or ""


def run_elapsed_sec(m):
    """本次连续运行已持续多少秒；未知返回 None。"""
    started = parse_iso(m.get("runStartedAt") or m.get("startedAt"))
    if not started:
        return None
    return max(0, (datetime.now(timezone.utc) - started).total_seconds())


def remaining_run_sec(m):
    """本次运行还剩多少秒。用平台下发的 maxRunMinutes（从 runStartedAt 起算）。"""
    max_run = m.get("maxRunMinutes")
    started = parse_iso(m.get("runStartedAt") or m.get("startedAt"))
    if max_run and started and int(max_run) > 0:
        elapsed = (datetime.now(timezone.utc) - started).total_seconds()
        return max(0, float(max_run) * 60 - elapsed)
    return None


def get_machine(key, mid):
    code, body = http("GET", f"/v1/machines/{mid}", key)
    if code != 200:
        return None
    try:
        m = json.loads(body)
    except json.JSONDecodeError:
        return None
    return m if isinstance(m, dict) else None


def wait_state(key, mid, wanted, tries=None):
    tries = tries or POLL_TRIES
    for _ in range(tries):
        time.sleep(POLL_GAP)
        code, body = http("GET", f"/v1/machines/{mid}", key)
        try:
            m = json.loads(body) if code == 200 else {}
        except json.JSONDecodeError:
            m = {}
        if isinstance(m, dict) and m:
            state = (m.get("state") or "").lower()
            if state in wanted:
                return m
            log(f"  [{mid}] 等待状态 {state} -> {'/'.join(wanted)}")
    return None


def touch_usage(key, mid):
    """产生"真实使用"：通过 exec 执行轻量命令。这是延长 maxRunMinutes 的唯一有效手段。
    实测端点：POST /v1/machines/{id}/exec  body={"cmd": "..."} -> 200
    """
    code, body = http("POST", f"/v1/machines/{mid}/exec", key, {"cmd": USE_CMD})
    return code, body


def lease(key, mid):
    """Activity Lease：只防空闲暂停，不延长运行时长。"""
    return http("PUT", f"/v1/machines/{mid}/activity-leases/{LEASE_NAME}", key,
                {"ttlSeconds": LEASE_TTL})


def release_lease(key, mid):
    return http("DELETE", f"/v1/machines/{mid}/activity-leases/{LEASE_NAME}", key)


def wake_machine(key, mid, state):
    """机器被挂起/停止时唤醒。手动暂停的机器必须 resume/start，wake 无效。
    注意：start/resume 都要求 Idempotency-Key，否则 400 bad_request。"""
    if state == "stopped":
        code, body = http("POST", f"/v1/machines/{mid}/start", key, idem=True)
    else:
        code, body = http("POST", f"/v1/machines/{mid}/resume", key, idem=True)
        if code not in (200, 201, 202):
            code, body = http("POST", f"/v1/machines/{mid}/start", key, idem=True)
    log(f"  [{mid}] 唤醒 -> {code} {body[:120]}")
    if code not in (200, 201, 202):
        return None
    return wait_state(key, mid, {"running"})


def rotate_machine(key, mid):
    """主动 suspend->resume：手动暂停无冷却、重置阶梯计数与 runStartedAt 计时。
    所有状态变更端点都要 Idempotency-Key；任一失败立即中止，避免半吊子状态导致空转。"""
    log(f"  [{mid}] 剩余额度不足，主动 suspend->resume 重置计时（无冷却）")
    code, body = http("POST", f"/v1/machines/{mid}/suspend", key, idem=True)
    log(f"  [{mid}] suspend -> {code} {body[:120]}")
    if code not in (200, 201, 202):
        return None  # suspend 失败不改变任何状态，直接放弃本轮
    if not wait_state(key, mid, {"suspended", "stopped"}, tries=8):
        log(f"  [{mid}] ⚠️ suspend 后未进入暂停态，中止轮换")
        return None
    code, body = http("POST", f"/v1/machines/{mid}/resume", key, idem=True)
    if code not in (200, 201, 202):
        code, body = http("POST", f"/v1/machines/{mid}/start", key, idem=True)
    log(f"  [{mid}] resume -> {code} {body[:120]}")
    if code not in (200, 201, 202):
        log(f"  [{mid}] ⚠️ resume 失败，机器可能停在暂停态，下轮会尝试唤醒")
        return None
    m = wait_state(key, mid, {"running"})
    if m:
        log(f"  [{mid}] ✅ 轮换完成，计时已重置")
    return m


def handle_machine(key, acct_no, m):
    mid = machine_id(m)
    detail = get_machine(key, mid)
    if detail:
        m = detail
    state = (m.get("state") or "unknown").lower()
    rem = remaining_run_sec(m)
    elapsed = run_elapsed_sec(m)
    rem_str = f"{int(rem / 60)}min" if rem is not None else "?"
    el_str = f"{int(elapsed / 60)}min" if elapsed is not None else "?"
    log(f"  [{mid}] state={state} 已运行={el_str} 上限={m.get('maxRunMinutes', '?')}min "
        f"剩余={rem_str} 冷却至={m.get('cooldownUntil', '无')}")

    # 冷却中（max-run 暂停导致）：等冷却结束，本轮无法操作
    cd = parse_iso(m.get("cooldownUntil"))
    if state != "running" and cd and cd > datetime.now(timezone.utc):
        log(f"  [{mid}] 冷却中至 {cd.isoformat()}，本轮跳过")
        return "cooldown"

    # 唤醒（手动暂停的机器需要 resume/start）
    if state != "running":
        if not AUTO_RESUME:
            log(f"  [{mid}] 状态 {state}，AUTO_RESUME=0 跳过")
            return "skipped"
        m = wake_machine(key, mid, state)
        if not m:
            log(f"  [{mid}] 唤醒失败，本轮跳过")
            return "wake_failed"
        m = get_machine(key, mid) or m
        mid = machine_id(m)
        state = "running"
        rem = remaining_run_sec(m)

    # 保险 3：剩余额度不足 -> 轮换
    # AUTO_ROTATE=1：剩余额度低时主动 suspend->resume 重置计时（避免触顶480min进阶梯冷却）
    # AUTO_ROTATE=0：只记录建议，不真的 suspend（用户未授权暂停机器时）
    if rem is not None and rem < ROTATE_BEFORE_MIN * 60:
        if not AUTO_ROTATE:
            log(f"  [{mid}] 剩余 {int(rem / 60)}min < {ROTATE_BEFORE_MIN}min，"
                f"【建议轮换】但 AUTO_ROTATE=0，未自动执行（如需轮换请手动确认后运行 rotate 模式）")
        else:
            log(f"  [{mid}] 剩余 {int(rem / 60)}min < {ROTATE_BEFORE_MIN}min，触发主动轮换")
            old_started = m.get("runStartedAt")
            r = rotate_machine(key, mid)
            if r:
                m = get_machine(key, mid) or r
                mid = machine_id(m)
                rem = remaining_run_sec(m)
                new_started = m.get("runStartedAt")
                if old_started and new_started == old_started:
                    log(f"  [{mid}] ⚠️ 轮换后 runStartedAt 未变化，请检查日志")
                else:
                    log(f"  [{mid}] 轮换成功，新 runStartedAt={new_started}")

    # 保险 1：产生真实使用（驱动平台延长上限）—— 这是防 max-run 的核心
    uc, ub = touch_usage(key, mid)
    usage_ok = uc in (200, 201, 202)
    log(f"  [{mid}] 使用探针 exec -> {uc}" + ("" if usage_ok else f" {ub[:120]}"))

    # 保险 2：续租 Activity Lease（防 30 分钟空闲暂停）
    code, body = lease(key, mid)
    if code in (200, 201):
        rem_str = f"{int(rem / 60)}min" if rem is not None else "?"
        log(f"  [{mid}] 续租成功 ttl={LEASE_TTL}s 剩余={rem_str}")
        return "ok" if usage_ok else "lease_only"
    if code == 409:
        m2 = wait_state(key, mid, {"running"}, tries=2)
        if m2:
            code, body = lease(key, mid)
            if code in (200, 201):
                log(f"  [{mid}] 重试续租成功")
                return "ok"
        log(f"  [{mid}] 409: {body[:200]}")
        return "conflict"
    log(f"  [{mid}] 续租异常 ({code}): {body[:200]}")
    return "error"


def in_keep_window():
    if not KEEP_WINDOW:
        return True
    try:
        lo, hi = (int(x) for x in KEEP_WINDOW.split("-"))
    except ValueError:
        log(f"KEEP_WINDOW 格式错误: {KEEP_WINDOW}，忽略")
        return True
    h = datetime.now(BEIJING_TZ).hour
    if lo <= hi:
        return lo <= h < hi
    return h >= lo or h < hi


def process_account(acct):
    tag = f"#{acct['no']}"
    try:
        machines = list_machines(acct["key"])
    except RuntimeError as e:
        log(f"{tag} 列机器失败: {e}")
        return ["error"]
    targets = pick_machines(machines, acct["machine"])
    if not targets:
        log(f"{tag} 没有匹配的机器")
        return ["empty"]
    results = []
    for m in targets:
        name = m.get("name", machine_id(m))
        log(f"{tag} 机器 {name} ({machine_id(m)}) 状态={m.get('state')}")
        results.append(handle_machine(acct["key"], acct["no"], m))
    return results


def run_once():
    if not in_keep_window():
        log(f"当前北京时间不在保活窗口 {KEEP_WINDOW} 内，释放租约")
        for acct in collect_accounts():
            for m in pick_machines(list_machines(acct["key"]), acct["machine"]):
                release_lease(acct["key"], machine_id(m))
        return
    all_results = []
    for acct in collect_accounts():
        log(f"账号 {acct['no']}（key=ibk_...{acct['key'][-4:]}）")
        all_results += process_account(acct)
    summary = {}
    for r in all_results:
        summary[r] = summary.get(r, 0) + 1
    log(f"本轮汇总: {summary or '无账号'}")
    # 关键：只要本轮出现 error（如 API key 被吊销），就非零退出，
    # 让 GitHub Actions 明确标红，避免"看起来 success、实际一次都没成功"的假象。
    if summary.get("error"):
        log("❌ 本轮存在失败项，以非零状态退出（请检查上面的错误日志）")
        sys.exit(1)


def run_rotate():
    """手动轮换模式：只对每台目标机器执行一次 suspend->resume 重置计时。
    这是唯一会真正暂停机器的入口，须由用户确认后显式运行。"""
    for acct in collect_accounts():
        log(f"账号 {acct['no']}（key=ibk_...{acct['key'][-4:]}）")
        try:
            machines = list_machines(acct["key"])
        except RuntimeError as e:
            log(f"列机器失败: {e}")
            continue
        for m in pick_machines(machines, acct["machine"]):
            mid = machine_id(m)
            detail = get_machine(acct["key"], mid) or m
            state = (detail.get("state") or "unknown").lower()
            rem = remaining_run_sec(detail)
            rem_str = f"{int(rem / 60)}min" if rem is not None else "?"
            log(f"  [{mid}] 当前 state={state} 上限={detail.get('maxRunMinutes', '?')}min 剩余={rem_str}")
            if state != "running":
                log(f"  [{mid}] 非 running 态，跳过轮换")
                continue
            r = rotate_machine(acct["key"], mid)
            log(f"  [{mid}] 轮换结果: {'成功' if r else '失败'}")
    log("手动轮换完成")


def run_status():
    for acct in collect_accounts():
        log(f"账号 {acct['no']}")
        for m in pick_machines(list_machines(acct["key"]), acct["machine"]):
            rem = remaining_run_sec(m)
            rem_str = f"{int(rem / 60)} 分钟" if rem is not None else "未知"
            log(f"  {m.get('name')} id={machine_id(m)} state={m.get('state')} "
                f"上限={m.get('maxRunMinutes')}min 剩余={rem_str} cooldownUntil={m.get('cooldownUntil')}")


def run_release():
    for acct in collect_accounts():
        for m in pick_machines(list_machines(acct["key"]), acct["machine"]):
            code, _ = release_lease(acct["key"], machine_id(m))
            log(f"账号{acct['no']} {machine_id(m)} 释放租约 -> {code}")


def run_diag():
    """只读诊断：打印 API 真实字段与推算（不改动机器）。"""
    for acct in collect_accounts():
        log(f"账号 {acct['no']}")
        for m in pick_machines(list_machines(acct["key"]), acct["machine"]):
            mid = machine_id(m)
            log(f"  列表字段: {sorted(m.keys())}")
            detail = get_machine(acct["key"], mid)
            if detail:
                log(f"  详情字段: {sorted(detail.keys())}")
                for k in ("state", "runStartedAt", "startedAt", "maxRunMinutes",
                          "cooldownUntil", "autoSuspendedAt"):
                    if k in detail:
                        log(f"    {k} = {detail[k]}")
                log(f"  推算: 已运行={run_elapsed_sec(detail)}s 剩余={remaining_run_sec(detail)}s")
            else:
                log(f"  详情读取失败（GET /v1/machines/{mid}）")


def main():
    try:
        _main()
    except SystemExit:
        raise
    except Exception:
        import traceback
        log("发生未处理异常，堆栈如下（请把这段日志发给维护者）：")
        traceback.print_exc()
        sys.exit(1)


def _main():
    mode = sys.argv[1] if len(sys.argv) > 1 else "loop"
    if not collect_accounts():
        print("错误：未配置 INSTABOX_API_KEY。", file=sys.stderr)
        print("到 GitHub 仓库 Settings → Secrets and variables → Actions，", file=sys.stderr)
        print("添加 Secret：Name=INSTABOX_API_KEY，Value=ibk_ 开头的 InstaBox 密钥。", file=sys.stderr)
        sys.exit(2)
    if mode == "status":
        run_status()
    elif mode == "release":
        run_release()
    elif mode == "once":
        run_once()
    elif mode == "diag":
        run_diag()
    elif mode == "rotate":
        run_rotate()
    elif mode == "loop":
        minutes = float(sys.argv[2]) if len(sys.argv) > 2 else 50
        deadline = time.time() + minutes * 60
        log(f"循环模式：运行 {minutes} 分钟，每 {RENEW_EVERY}s 一轮 "
            f"（exec 使用探针 + 续租 + 低额度轮换）")
        while time.time() < deadline:
            run_once()
            remaining = deadline - time.time()
            if remaining <= 0:
                break
            # 始终 sleep：剩余不足一个周期时只睡到 deadline，避免末尾空转刷 API
            time.sleep(min(RENEW_EVERY, remaining))
    else:
        print(f"未知模式: {mode}（可用: loop/once/status/release/diag/rotate）", file=sys.stderr)
        sys.exit(2)


if __name__ == "__main__":
    main()
