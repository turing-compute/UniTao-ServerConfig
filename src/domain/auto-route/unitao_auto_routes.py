#!/usr/bin/env python3
"""常驻进程：监听路由变化，确保本机路由与 routes.json 中的设置一致。

触发检查的时机：
  - 启动时检查一次。
  - `ip monitor route link` 报告路由或网卡变化时（去抖 --debounce 秒，合并一批事件）。
    自己执行的 replace/del 也会触发一次检查，届时已一致，不再改动，不会循环。
  - 每 --interval 秒兜底检查一次：覆盖 netlink 丢事件、routes.json 被修改、
    ip monitor 进程重启期间的变化。ip monitor 意外退出时自动重启，并立即补查一次。
  - --no-monitor 时不监听，只按 --interval 轮询。

每次检查重新读取 routes.json（修改后无需重启），对每条路由：
  1. 用 `ip -j route show exact <dest> table main` 查询当前同目的地的路由。
  2. 没有与期望完全一致（gateway / dev / metric）的路由时，`ip route replace` 补齐或修复。
  3. 同目的地、metric 更小（优先级更高）且与期望不一致的路由会抢走流量，`ip route del` 删除。
     metric 更大的同目的地路由不影响生效路由，保留（例如 DHCP 装的备用路由）；
     routes.json 中另一条同目的地条目要的路由也保留。
routes.json 中没有列出的目的地不管。

Windows 上（sys.platform == "win32"）用 PowerShell 的 NetTCPIP cmdlet 代替 ip 命令：
  - 每次检查用一次 Get-NetRoute / Get-NetIPInterface 读取路由表和接口 metric。
  - dev 对应 InterfaceAlias。没有 dev 时，按包含 gateway 的直连网段确定出接口。
  - 缺的用 New-NetRoute 补齐（只写 ActiveStore，与 Linux 一样重启后不保留）；
    gateway 和出接口相同、只有 metric 不对时用 Set-NetRoute 修正。
  - 冲突路由用 Remove-NetRoute 删除：同 metric 且不一致的（对应 Linux 上被 replace 掉的那条），
    以及实际 metric（路由 metric + 接口 metric，Windows 按这个选路）比期望路由小的。
  - 用 NotifyRouteChange2 / NotifyIpInterfaceChange 监听路由和接口变化，代替 ip monitor。

用法:
  unitao_auto_routes.py --path routes.json [--interval 300] [--debounce 1]
                        [--no-monitor] [--once] [--dry-run]

routes.json 格式:
  {"routes": [{"destination": "10.0.0.0/8", "gateway": "192.168.1.1", "dev": "eth0", "metric": 100}]}
  destination 必填（"default" 等同 0.0.0.0/0），gateway / dev / metric 可选，至少要有 gateway 或 dev。
"""

import argparse
import base64
import ipaddress
import json
import logging
import os
import shutil
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

IS_WINDOWS = sys.platform == "win32"
IP_CMD = shutil.which("ip") or "/usr/sbin/ip"
POWERSHELL = shutil.which("powershell") or os.path.join(
    os.environ.get("SystemRoot", r"C:\Windows"), "System32", "WindowsPowerShell", "v1.0", "powershell.exe")
DEFAULT_INTERVAL = 300          # 有事件监听时的兜底检查间隔
DEFAULT_POLL_INTERVAL = 30      # --no-monitor 时的轮询间隔
DEFAULT_DEBOUNCE = 1.0
MONITOR_RESTART_DELAY = 5

log = logging.getLogger("auto-route")


class RouteSpec:
    """一条经过校验的期望路由。"""

    def __init__(self, raw: dict):
        if not isinstance(raw, dict):
            raise ValueError(f"路由条目必须是对象: {raw!r}")
        dest = raw.get("destination")
        if not dest or not isinstance(dest, str):
            raise ValueError(f"缺少 destination: {raw!r}")
        if dest == "default":
            dest = "0.0.0.0/0"
        try:
            self.network = ipaddress.ip_network(dest, strict=False)
        except ValueError as e:
            raise ValueError(f"destination 不合法: {dest} ({e})") from e

        self.gateway = None
        if raw.get("gateway"):
            try:
                self.gateway = ipaddress.ip_address(raw["gateway"])
            except ValueError as e:
                raise ValueError(f"gateway 不合法: {raw['gateway']} ({e})") from e
            if self.gateway.version != self.network.version:
                raise ValueError(f"gateway 与 destination 的 IP 版本不一致: {raw!r}")

        self.dev = raw.get("dev") or None
        if self.dev is not None and not isinstance(self.dev, str):
            raise ValueError(f"dev 必须是字符串: {raw!r}")

        metric = raw.get("metric")
        if metric is None:
            self.metric = 0
        elif isinstance(metric, int) and not isinstance(metric, bool) and metric >= 0:
            self.metric = metric
        else:
            raise ValueError(f"metric 必须是非负整数: {raw!r}")

        if self.gateway is None and self.dev is None:
            raise ValueError(f"gateway 和 dev 至少要有一个: {raw!r}")

    @property
    def dest(self) -> str:
        return str(self.network)

    @property
    def family(self) -> list[str]:
        return ["-6"] if self.network.version == 6 else ["-4"]

    def route_args(self) -> list[str]:
        args = [self.dest]
        if self.gateway is not None:
            args += ["via", str(self.gateway)]
        if self.dev:
            args += ["dev", self.dev]
        args += ["metric", str(self.metric)]
        return args

    def describe(self) -> str:
        return " ".join(self.route_args())

    def matches(self, entry: dict) -> bool:
        """当前路由条目是否与期望一致。"""
        if entry_metric(entry) != self.metric:
            return False
        gw = entry.get("gateway")
        if self.gateway is None:
            if gw:
                return False
        else:
            try:
                if gw is None or ipaddress.ip_address(gw) != self.gateway:
                    return False
            except ValueError:
                return False
        if self.dev and entry.get("dev") != self.dev:
            return False
        return True


def entry_metric(entry: dict) -> int:
    # ip -j 在 metric 为 0 时省略该字段
    return int(entry.get("metric", 0))


def describe_entry(entry: dict) -> str:
    parts = [entry.get("dst", "?")]
    if entry.get("gateway"):
        parts += ["via", entry["gateway"]]
    if entry.get("dev"):
        parts += ["dev", entry["dev"]]
    parts += ["metric", str(entry_metric(entry))]
    return " ".join(parts)


def load_routes(path: Path) -> list[RouteSpec]:
    if not path.is_file():
        raise ValueError(f"路由文件不存在: {path}")
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))  # Windows 记事本可能带 BOM
    except (OSError, json.JSONDecodeError) as e:
        raise ValueError(f"读取路由文件失败: {e}") from e
    if not isinstance(data, dict):
        raise ValueError("路由文件顶层必须是对象")
    routes = data.get("routes", [])
    if not isinstance(routes, list):
        raise ValueError("routes 必须是数组")

    specs = []
    seen = set()
    for raw in routes:
        spec = RouteSpec(raw)
        key = (spec.dest, spec.metric)
        if key in seen:
            raise ValueError(f"重复的路由（destination + metric 相同）: {spec.dest} metric {spec.metric}")
        seen.add(key)
        specs.append(spec)
    return specs


def run_ip(args: list[str]) -> subprocess.CompletedProcess:
    return subprocess.run([IP_CMD, *args], capture_output=True, text=True)


def current_entries(spec: RouteSpec) -> list[dict]:
    result = run_ip([*spec.family, "-j", "route", "show", "exact", spec.dest, "table", "main"])
    if result.returncode != 0:
        raise RuntimeError(f"查询路由失败: {result.stderr.strip()}")
    entries = json.loads(result.stdout or "[]")
    # 只关心普通单播路由（unicast 时 ip -j 省略 type）
    return [e for e in entries if e.get("type", "unicast") == "unicast"]


class Reconciler:
    """公共部分：读取配置、错误去重、dry-run；具体怎么查和改路由由子类实现。"""

    def __init__(self, path: Path, dry_run: bool):
        self.path = path
        self.dry_run = dry_run
        self.specs: list[RouteSpec] | None = None
        self.last_errors: dict[str, str] = {}  # 同一错误只记一次，避免每个周期刷日志

    def reload(self) -> None:
        try:
            specs = load_routes(self.path)
        except ValueError as e:
            if self.specs is None:
                raise
            self._report("__config__", f"{e}，继续使用上次成功加载的配置")
            return
        self._clear("__config__")
        self.specs = specs

    def _report(self, key: str, msg: str) -> None:
        if self.last_errors.get(key) != msg:
            log.error(msg)
            self.last_errors[key] = msg

    def _clear(self, key: str) -> None:
        if self.last_errors.pop(key, None) is not None:
            log.info("已恢复: %s", key)

    def _change(self, action: str, command: str, summary: str, execute) -> None:
        """dry-run 时只打印 command；否则调用 execute()（失败抛 RuntimeError）并记录 summary。"""
        if self.dry_run:
            log.info("[dry-run] %s: %s", action, command)
            return
        execute()
        log.info("%s: %s", action, summary)

    def begin_check(self) -> None:
        """每次检查开始时调用一次（Windows 在这里读取整张路由表）。"""

    def reconcile_one(self, spec: RouteSpec) -> None:
        raise NotImplementedError

    def run_once(self) -> bool:
        self.reload()
        try:
            self.begin_check()
        except (RuntimeError, json.JSONDecodeError, OSError) as e:
            self._report("__table__", f"读取路由表失败: {e}")
            return False
        self._clear("__table__")
        ok = True
        for spec in self.specs:
            try:
                self.reconcile_one(spec)
                self._clear(spec.describe())
            except (RuntimeError, json.JSONDecodeError, OSError) as e:
                self._report(spec.describe(), f"{spec.describe()}: {e}")
                ok = False
        return ok


class LinuxReconciler(Reconciler):
    """用 iproute2 的 ip 命令查询和修改路由。"""

    def _ip_change(self, args: list[str], action: str) -> None:
        def execute():
            result = run_ip(args)
            if result.returncode != 0:
                raise RuntimeError(f"{action}失败: ip {' '.join(args)} -> {result.stderr.strip()}")
        self._change(action, "ip " + " ".join(args), " ".join(args[2:]), execute)

    def reconcile_one(self, spec: RouteSpec) -> None:
        entries = current_entries(spec)
        if not any(spec.matches(e) for e in entries):
            existing = [describe_entry(e) for e in entries if entry_metric(e) == spec.metric]
            action = f"修复（原为 {existing[0]}）" if existing else "补齐"
            self._ip_change([*spec.family, "route", "replace", *spec.route_args()], action)

        # replace 已覆盖同 metric 的条目；metric 更小的不一致路由会抢走流量，删除
        for e in entries:
            if entry_metric(e) >= spec.metric or spec.matches(e):
                continue
            if any(other.dest == spec.dest and other.matches(e) for other in self.specs):
                continue  # routes.json 中另一条同目的地路由要的就是它
            args = [*spec.family, "route", "del", spec.dest]
            if e.get("gateway"):
                args += ["via", e["gateway"]]
            if e.get("dev"):
                args += ["dev", e["dev"]]
            args += ["metric", str(entry_metric(e)), "table", "main"]
            self._ip_change(args, "删除冲突路由")


# ── Windows ────────────────────────────────────────────────────────────

# 输出统一包成一行 JSON：{"ok": true, "data": ...} 或 {"ok": false, "error": "..."}。
# 强制 UTF-8 输出，否则中文系统按 GBK 输出，网卡别名（如“以太网”）会乱码。
PS_WRAPPER = """
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
$WarningPreference = 'SilentlyContinue'
[Console]::OutputEncoding = New-Object System.Text.UTF8Encoding $false
try {
    $data = & {
%s
    }
    ConvertTo-Json -InputObject @{ ok = $true; data = $data } -Depth 5 -Compress
} catch {
    ConvertTo-Json -InputObject @{ ok = $false; error = $_.Exception.Message } -Compress
    exit 1
}
"""

PS_SNAPSHOT = """
@{
    routes = @(Get-NetRoute -PolicyStore ActiveStore | ForEach-Object {
        @{ dst = $_.DestinationPrefix; nexthop = $_.NextHop; ifindex = $_.InterfaceIndex
           alias = $_.InterfaceAlias; metric = $_.RouteMetric; family = [int]$_.AddressFamily } })
    interfaces = @(Get-NetIPInterface | ForEach-Object {
        @{ ifindex = $_.InterfaceIndex; alias = $_.InterfaceAlias; metric = $_.InterfaceMetric
           family = [int]$_.AddressFamily } })
}
"""

WIN_AF = {4: 2, 6: 23}   # AddressFamily 枚举：IPv4 = 2，IPv6 = 23


def ps_quote(value: str) -> str:
    """PowerShell 单引号字面量。PowerShell 把弯引号也当单引号，一并转义。"""
    out = value
    for q in "'‘’‚‛":
        out = out.replace(q, q + q)
    return f"'{out}'"


def run_ps(script: str):
    """运行一段 PowerShell，返回 data；失败抛 RuntimeError。"""
    encoded = base64.b64encode((PS_WRAPPER % script).encode("utf-16-le")).decode("ascii")
    result = subprocess.run([POWERSHELL, "-NoProfile", "-NonInteractive", "-EncodedCommand", encoded],
                            capture_output=True)
    lines = result.stdout.decode("utf-8", "replace").strip().splitlines()
    try:
        reply = json.loads(lines[-1]) if lines else None
    except json.JSONDecodeError:
        reply = None
    if not isinstance(reply, dict):
        err = result.stderr.decode("utf-8", "replace").strip() or "\n".join(lines)
        raise RuntimeError(f"PowerShell 输出无法解析 (code {result.returncode}): {err[:500]}")
    if not reply.get("ok"):
        raise RuntimeError(str(reply.get("error", "未知错误")).strip())
    return reply.get("data")


class WinTable:
    """一次 Get-NetRoute / Get-NetIPInterface 的结果，路由条目整理成与 ip -j 相同的字段。"""

    def __init__(self, data: dict):
        self.ifmetric: dict[tuple, int] = {}
        self.ifalias: dict[tuple, int] = {}   # (family, alias) -> ifindex
        for i in data.get("interfaces") or []:
            self.ifmetric[(i["family"], i["ifindex"])] = int(i["metric"])
            self.ifalias[(i["family"], i["alias"])] = i["ifindex"]

        self.routes: list[dict] = []
        for r in data.get("routes") or []:
            try:
                self.routes.append(self.entry(r["dst"], r["nexthop"], r["ifindex"], r["alias"],
                                              int(r["metric"]), r["family"]))
            except ValueError:
                continue

    def entry(self, dst: str, nexthop: str, ifindex: int, alias: str, metric: int, family: int) -> dict:
        net = ipaddress.ip_network(dst, strict=False)
        hop = ipaddress.ip_address(nexthop)
        return {
            "dst": str(net), "network": net, "family": family,
            "gateway": None if hop.is_unspecified else str(hop),   # 0.0.0.0 / :: 即直连
            "dev": alias, "ifindex": ifindex, "metric": metric,
            "ifmetric": self.ifmetric.get((family, ifindex), 0),
        }

    def alias_of(self, family: int, ifindex: int) -> str:
        return next((a for (f, a), i in self.ifalias.items() if f == family and i == ifindex), str(ifindex))

    def entries(self, spec: RouteSpec) -> list[dict]:
        return [e for e in self.routes if e["dst"] == spec.dest]

    def out_interface(self, spec: RouteSpec) -> int:
        """期望路由的出接口 ifindex：有 dev 用 dev，否则取包含 gateway 的最长直连网段所在接口。"""
        family = WIN_AF[spec.network.version]
        if spec.dev:
            ifindex = self.ifalias.get((family, spec.dev))
            if ifindex is None:
                raise RuntimeError(f"网卡不存在: {spec.dev}")
            return ifindex
        onlink = [e for e in self.routes
                  if e["family"] == family and e["gateway"] is None and spec.gateway in e["network"]]
        if not onlink:
            raise RuntimeError(f"网关 {spec.gateway} 不在任何直连网段内，无法确定出接口")
        best = max(onlink, key=lambda e: (e["network"].prefixlen, -(e["metric"] + e["ifmetric"])))
        return best["ifindex"]


class WindowsReconciler(Reconciler):
    """用 PowerShell NetTCPIP cmdlet 查询和修改路由。"""

    def __init__(self, path: Path, dry_run: bool):
        super().__init__(path, dry_run)
        self.table: WinTable | None = None

    def begin_check(self) -> None:
        self.table = WinTable(run_ps(PS_SNAPSHOT) or {})

    def _ps_change(self, script: str, action: str, summary: str) -> None:
        def execute():
            try:
                run_ps(script)
            except RuntimeError as e:
                raise RuntimeError(f"{action}失败: {e}") from e
        self._change(action, script, summary, execute)

    @staticmethod
    def _route_key(dest: str, ifindex: int, nexthop: str) -> str:
        return (f"-DestinationPrefix {ps_quote(dest)} -InterfaceIndex {ifindex} "
                f"-NextHop {ps_quote(nexthop)} -PolicyStore ActiveStore")

    def reconcile_one(self, spec: RouteSpec) -> None:
        # 快照只在每次检查开始时读一次；每做一个改动（dry-run 也一样）都同步更新快照，
        # 后面同目的地的条目看到的是改动后的状态，不会把刚修好的路由当成冲突删掉
        entries = self.table.entries(spec)
        ifindex = self.table.out_interface(spec)
        family = WIN_AF[spec.network.version]
        nexthop = str(spec.gateway) if spec.gateway else ("::" if spec.network.version == 6 else "0.0.0.0")
        key = self._route_key(spec.dest, ifindex, nexthop)
        fixed = None

        if not any(spec.matches(e) for e in entries):
            same_key = [e for e in entries if e["ifindex"] == ifindex and e["gateway"] == (
                str(spec.gateway) if spec.gateway else None)]
            if same_key:
                # Windows 中路由由 目的地 + 出接口 + 下一跳 标识，metric 只是属性，直接改
                fixed = same_key[0]
                self._ps_change(f"Set-NetRoute {key} -RouteMetric {spec.metric}",
                                f"修复（原为 {describe_entry(fixed)}）", spec.describe())
                fixed["metric"] = spec.metric
            else:
                existing = [describe_entry(e) for e in entries if entry_metric(e) == spec.metric]
                action = f"修复（原为 {existing[0]}）" if existing else "补齐"
                self._ps_change(f"New-NetRoute {key} -RouteMetric {spec.metric} | Out-Null",
                                action, spec.describe())
                self.table.routes.append(self.table.entry(
                    spec.dest, nexthop, ifindex, self.table.alias_of(family, ifindex), spec.metric, family))

        # Windows 按 路由 metric + 接口 metric 选路。删除两种不一致的路由：
        #   - 同 metric 的（Linux 上会被 replace 掉，这里保持一致）
        #   - 实际 metric 比期望路由小、会抢走流量的
        wanted = spec.metric + self.table.ifmetric.get((family, ifindex), 0)
        for e in entries:
            if e is fixed or spec.matches(e):
                continue
            if any(other.dest == spec.dest and other.matches(e) for other in self.specs):
                continue  # routes.json 中另一条同目的地路由要的就是它
            if entry_metric(e) != spec.metric and e["metric"] + e["ifmetric"] >= wanted:
                continue
            nh = e["gateway"] or ("::" if spec.network.version == 6 else "0.0.0.0")
            self._ps_change(
                f"Remove-NetRoute {self._route_key(e['dst'], e['ifindex'], nh)} -Confirm:$false",
                "删除冲突路由", describe_entry(e))
            self.table.routes.remove(e)


def make_reconciler(path: Path, dry_run: bool) -> Reconciler:
    return (WindowsReconciler if IS_WINDOWS else LinuxReconciler)(path, dry_run)


class RouteMonitor(threading.Thread):
    """运行 `ip monitor route link`，每收到一行输出就置位 trigger。

    不解析事件内容：有变化就让主循环做一次完整检查。进程意外退出时重启，
    并置位 trigger 补查一次（重启期间的变化收不到）。
    """

    def __init__(self, trigger: threading.Event, stop: threading.Event):
        super().__init__(name="ip-monitor", daemon=True)
        self.trigger = trigger
        self.stop = stop
        self.proc: subprocess.Popen | None = None

    def run(self) -> None:
        while not self.stop.is_set():
            try:
                self.proc = subprocess.Popen([IP_CMD, "monitor", "route", "link"],
                                             stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                             text=True)
            except OSError as e:
                log.error("启动 ip monitor 失败: %s，%ss 后重试", e, MONITOR_RESTART_DELAY)
                self.stop.wait(MONITOR_RESTART_DELAY)
                continue

            log.info("ip monitor 已启动 (pid %d)", self.proc.pid)
            for line in self.proc.stdout:
                log.debug("路由事件: %s", line.rstrip())
                self.trigger.set()
            self.proc.wait()
            if self.stop.is_set():
                break
            err = self.proc.stderr.read().strip()
            log.warning("ip monitor 退出 (code %s)%s，%ss 后重启", self.proc.returncode,
                        f": {err}" if err else "", MONITOR_RESTART_DELAY)
            self.trigger.set()
            self.stop.wait(MONITOR_RESTART_DELAY)

    def shutdown(self) -> None:
        proc = self.proc
        if proc and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()


class WinRouteMonitor:
    """Windows：用 NotifyRouteChange2 / NotifyIpInterfaceChange 监听路由和接口变化。

    回调在系统线程池中调用，只置位 trigger，由主循环做完整检查。接口变化也要监听：
    接口 metric 改变会影响选路，网卡重新出现时要补上之前失败的路由。
    """

    def __init__(self, trigger: threading.Event):
        self.trigger = trigger
        self.handles = []
        self.iphlpapi = None
        self._callback = None   # 必须保持引用，否则回调被回收后系统调用到野指针

    def start(self) -> None:
        import ctypes
        from ctypes import wintypes

        self.iphlpapi = ctypes.WinDLL("iphlpapi")
        proto = ctypes.WINFUNCTYPE(None, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_int)
        self._callback = proto(lambda _ctx, _row, _kind: self.trigger.set())
        for name in ("NotifyRouteChange2", "NotifyIpInterfaceChange"):
            func = getattr(self.iphlpapi, name)
            func.argtypes = [ctypes.c_ushort, proto, ctypes.c_void_p, ctypes.c_ubyte,
                             ctypes.POINTER(wintypes.HANDLE)]
            func.restype = wintypes.DWORD
            handle = wintypes.HANDLE()
            rc = func(0, self._callback, None, 0, ctypes.byref(handle))   # 0 = AF_UNSPEC
            if rc != 0:
                self.shutdown()
                raise OSError(rc, f"{name} 失败 (错误码 {rc})")
            self.handles.append(handle)
        log.info("已注册路由和网卡变化通知")

    def shutdown(self) -> None:
        for handle in self.handles:
            self.iphlpapi.CancelMibChangeNotify2(handle)
        self.handles.clear()


def wait_event(event: threading.Event, timeout: float) -> bool:
    """等待 event，最多 timeout 秒。分段等待：Windows 上长时间阻塞的 wait 期间收不到 Ctrl+C
    （WinSW 停止服务就是发 Ctrl+C）。"""
    deadline = time.monotonic() + timeout
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return event.is_set()
        if event.wait(min(remaining, 1.0)):
            return True


def main() -> int:
    parser = argparse.ArgumentParser(description="监听并修复本机路由，使其符合 JSON 路由文件")
    parser.add_argument("--path", type=Path, required=True, help="JSON 路由文件路径")
    parser.add_argument("--interval", type=int, default=None,
                        help=f"兜底检查间隔秒数（默认 {DEFAULT_INTERVAL}；"
                             f"--no-monitor 时为轮询间隔，默认 {DEFAULT_POLL_INTERVAL}）")
    parser.add_argument("--debounce", type=float, default=DEFAULT_DEBOUNCE,
                        help=f"收到路由事件后等待多少秒再检查，合并一批事件（默认 {DEFAULT_DEBOUNCE}）")
    parser.add_argument("--no-monitor", action="store_true",
                        help="不监听路由事件，只按 --interval 轮询")
    parser.add_argument("--once", action="store_true", help="只检查一次后退出")
    parser.add_argument("--dry-run", action="store_true", help="只打印要做的改动，不实际执行")
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s",
                        stream=sys.stdout)
    if args.interval is None:
        args.interval = DEFAULT_POLL_INTERVAL if args.no_monitor else DEFAULT_INTERVAL
    if args.interval < 1:
        log.error("--interval 必须 >= 1")
        return 2
    if args.debounce < 0:
        log.error("--debounce 必须 >= 0")
        return 2

    reconciler = make_reconciler(args.path.resolve(), args.dry_run)
    try:
        reconciler.reload()
    except ValueError as e:
        log.error(e)
        return 1

    if args.once:
        return 0 if reconciler.run_once() else 1

    stop = threading.Event()
    trigger = threading.Event()

    def on_signal(*_):
        stop.set()
        trigger.set()  # 唤醒主循环

    for name in ("SIGTERM", "SIGINT", "SIGBREAK"):   # SIGBREAK 只在 Windows 上有
        if hasattr(signal, name):
            signal.signal(getattr(signal, name), on_signal)

    monitor = None
    if not args.no_monitor:
        monitor = WinRouteMonitor(trigger) if IS_WINDOWS else RouteMonitor(trigger, stop)
        try:
            monitor.start()
        except OSError as e:
            log.error("监听路由变化失败: %s，只按 --interval 兜底检查", e)
            monitor = None
    log.info("开始管理路由: %s，共 %d 条，%s", reconciler.path, len(reconciler.specs),
             f"轮询间隔 {args.interval}s" if args.no_monitor
             else f"监听路由事件，兜底间隔 {args.interval}s，去抖 {args.debounce}s")

    reconciler.run_once()
    while not stop.is_set():
        if wait_event(trigger, args.interval) and not stop.is_set():
            wait_event(stop, args.debounce)  # 合并同一批事件
        if stop.is_set():
            break
        # 先清再查：检查期间到来的事件（含自己的改动）会再触发一次，届时已一致
        trigger.clear()
        reconciler.run_once()

    if monitor:
        monitor.shutdown()
    log.info("收到退出信号，停止")
    return 0


if __name__ == "__main__":
    sys.exit(main())
