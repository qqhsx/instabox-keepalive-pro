#!/usr/bin/env python3
"""instabox-keepalive-pro — InstaBox 云机器保活（GitHub Actions / 任意 VPS 通用）

核心能力：
1. Activity Lease 官方租约续期，防 30 分钟空闲休眠
2. 409 machine_not_running 自动唤醒（resume/start 兜底）再续租
3. 8 小时强制上限智能轮换：剩余运行时间不足时主动 suspend→resume，
   无冷却重置计时（现有项目只会干等 machine_cooldown）
4. 多账号支持：INSTABOX_API_KEY 逗号分隔，或 INSTABOX_API_KEY_N 分位
5. 可选保活时间窗（北京时间），窗口外自动释放租约让机器休眠、清零阶梯冷却计数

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

    GitHub Actions 中 `${{ vars.X }}` 对未定义变量会产生空字符串，
    必须把空值当作未设置处理，否则 int("") 会直接崩溃。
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
LEASE_TTL = _env_int("INSTABOX_LEASE_TTL", 900)          # 30-3600
RENEW_EVERY = _env_int("INSTABOX_RENEW_EVERY", 600)      # 续租间隔秒
AUTO_RESUME = _env("INSTABOX_AUTO_RESUME", "1") == "1"
ROTATE_BEFORE_MIN = _env_int("INSTABOX_ROTATE_BEFORE_MIN", 20)
MAX_RUN_MIN = _env_int("INSTABOX_MAX_RUN_MINUTES", 480)
KEEP_WINDOW = _env("INSTABOX_KEEP_WINDOW", "")           # 北京时间小时, 如 9-23
POLL_GAP = _env_int("INSTABOX_WAKE_GAP", 5)
POLL_TRIES = _env_int("INSTABOX_WAKE_TRIES", 12)

MAX_RUN_SEC = MAX_RUN_MIN * 60
BEIJING_TZ = timezone(timedelta(hours=8))


def http(method, path, key, body=None, timeout=30):
    req = urllib.request.Request(
        API_BASE + path,
        data=json.dumps(body).encode() if body is not None else None,
        method=method,
        headers={
            "X-API-Key": key,
            "Content-Type": "application/json",
            "User-Agent": "instabox-keepalive-pro/1.0",
        },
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
    return datetime.fromisoformat(ts.replace("Z", "+00:00"))


def collect_accounts():
    """收集账号配置：INSTABOX_API_KEY 逗号分隔 + INSTABOX_API_KEY_N 占位。"""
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


def remaining_run_sec(m):
    """机器本次连续运行还剩多少秒；未知返回 None。"""
    started = parse_iso(m.get("runStartedAt") or m.get("startedAt"))
    if not started:
        return None
    elapsed = (datetime.now(timezone.utc) - started).total_seconds()
    return max(0, MAX_RUN_SEC - elapsed)


def wait_state(key, mid, wanted, tries=POLL_TRIES):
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


def rotate_machine(key, mid):
    """主动 suspend -> resume 重置 8 小时计时（手动暂停无冷却，停机约 10 秒）。"""
    log(f"  [{mid}] 接近 {MAX_RUN_MIN} 分钟上限，主动轮换 suspend->resume")
    code, body = http("POST", f"/v1/machines/{mid}/suspend", key)
    log(f"  [{mid}] suspend -> {code} {body[:120]}")
    wait_state(key, mid, {"suspended", "stopped"})
    code, body = http("POST", f"/v1/machines/{mid}/resume", key)
    if code not in (200, 201, 202):
        code, body = http("POST", f"/v1/machines/{mid}/start", key)
    log(f"  [{mid}] resume -> {code} {body[:120]}")
    m = wait_state(key, mid, {"running"})
    if m:
        log(f"  [{mid}] 轮换完成，计时已重置")
    return m


def wake_machine(key, mid, state):
    """机器被挂起/停止时尝试唤醒。"""
    if state == "stopped":
        code, body = http("POST", f"/v1/machines/{mid}/start", key)
    else:
        code, body = http("POST", f"/v1/machines/{mid}/resume", key)
        if code not in (200, 201, 202):
            code, body = http("POST", f"/v1/machines/{mid}/start", key)
    log(f"  [{mid}] 唤醒 -> {code} {body[:120]}")
    return wait_state(key, mid, {"running"})


def lease(key, mid):
    return http("PUT", f"/v1/machines/{mid}/activity-leases/{LEASE_NAME}", key,
                {"ttlSeconds": LEASE_TTL})


def release_lease(key, mid):
    return http("DELETE", f"/v1/machines/{mid}/activity-leases/{LEASE_NAME}", key)


def handle_machine(key, acct_no, m):
    mid = machine_id(m)
    state = (m.get("state") or "unknown").lower()
    rem = remaining_run_sec(m)

    if state == "suspended" and m.get("cooldownUntil"):
        cd = parse_iso(m["cooldownUntil"])
        if cd and cd > datetime.now(timezone.utc):
            log(f"  [{mid}] 冷却中，至 {cd.isoformat()}，本轮跳过")
            return "cooldown"

    if state != "running":
        if not AUTO_RESUME:
            log(f"  [{mid}] 状态 {state}，AUTO_RESUME=0 跳过")
            return "skipped"
        m = wake_machine(key, mid, state)
        if not m:
            log(f"  [{mid}] 唤醒失败，本轮跳过")
            return "wake_failed"
        mid = machine_id(m)
        state = "running"
        rem = remaining_run_sec(m)

    if rem is not None and rem < ROTATE_BEFORE_MIN * 60:
        m = rotate_machine(key, mid)
        if m:
            mid, rem = machine_id(m), remaining_run_sec(m)

    code, body = lease(key, mid)
    if code in (200, 201):
        rem_str = f"{int(rem/60)}min" if rem is not None else "?"
        log(f"  [{mid}] 续租成功 ttl={LEASE_TTL}s 剩余运行额度={rem_str}")
        return "ok"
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
    """北京时间窗口，如 9-23 表示 9:00-22:59 保活；留空 = 全天。"""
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
    return h >= lo or h < hi  # 跨夜窗口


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


def run_status():
    for acct in collect_accounts():
        log(f"账号 {acct['no']}")
        for m in pick_machines(list_machines(acct["key"]), acct["machine"]):
            rem = remaining_run_sec(m)
            rem_str = f"{int(rem/60)} 分钟" if rem is not None else "未知"
            log(f"  {m.get('name')} id={machine_id(m)} state={m.get('state')} "
                f"剩余运行额度={rem_str} cooldownUntil={m.get('cooldownUntil')}")


def run_release():
    for acct in collect_accounts():
        for m in pick_machines(list_machines(acct["key"]), acct["machine"]):
            code, _ = release_lease(acct["key"], machine_id(m))
            log(f"账号{acct['no']} {machine_id(m)} 释放租约 -> {code}")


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
    elif mode == "loop":
        minutes = float(sys.argv[2]) if len(sys.argv) > 2 else 50
        deadline = time.time() + minutes * 60
        log(f"循环模式：运行 {minutes} 分钟，每 {RENEW_EVERY}s 续租一次")
        while time.time() < deadline:
            run_once()
            if time.time() + RENEW_EVERY < deadline:
                time.sleep(min(RENEW_EVERY, deadline - time.time()))
    else:
        print(f"未知模式: {mode}（可用: loop/once/status/release）", file=sys.stderr)
        sys.exit(2)


if __name__ == "__main__":
    main()
