#!/usr/bin/env python3
"""常驻进程：监听路由变化，确保本机路由与 routes.json 中的设置一致。

触发检查的时机：
  - 启动时检查一次。
  - `ip monitor route link address` 报告路由、网卡或地址变化时（去抖 --debounce 秒，合并一批事件）。
    自己执行的 replace/del 也会触发一次检查，届时已一致，不再改动，不会循环。
  - 每 --interval 秒兜底检查一次：覆盖 netlink 丢事件、routes.json 被修改、
    ip monitor 进程重启期间的变化。ip monitor 意外退出时自动重启，并立即补查一次。
  - --no-monitor 时不监听，只按 --interval 轮询。

每次检查重新读取 routes.json（修改后无需重启），先决定哪些条目生效（按本机所在子网选路由）：
  - 有 gateway 的条目，只有 gateway 落在本机某个地址的网段内（写了 dev 则须是 dev 上的地址）才生效。
    同一目的地可以写多条、用不同 gateway：机器在哪个子网，就用哪条。
  - 没有 gateway 的条目（只有 dev）总是生效。
  - 生效的条目中，destination + metric 相同的只有排在前面的一条生效。
  - 不生效的条目，如果系统里还有与它完全一致的路由（例如离开那个子网前加的），删除；
    生效的条目要的路由除外。

auto-route 管理的路由记录在 routes.json 旁边的 routes.current.json（文件名由 --path 推出：
<名字>.json -> <名字>.current.json）：写进 routes.json 的条目，生效且路由已落实（无论是 auto-route
加的还是原本就有）就记下来。条目从 routes.json 中删掉后，系统里与该记录完全一致的路由也删除
（生效的条目要的除外）。dry-run 只读取不写入。

对每条生效的路由：
  1. 用 `ip -j route show exact <dest> table main` 查询当前同目的地的路由。
  2. 没有与期望完全一致（gateway / dev / metric）的路由时，`ip route replace` 补齐或修复。
  3. 同目的地、metric 更小（优先级更高）且与期望不一致的路由会抢走流量，`ip route del` 删除。
     metric 更大的同目的地路由不影响生效路由，保留（例如 DHCP 装的备用路由）；
     routes.json 中另一条生效的同目的地条目要的路由也保留。
routes.json 中没有列出的目的地不管。

Windows 上（sys.platform == "win32"）用 PowerShell 的 NetTCPIP cmdlet 代替 ip 命令：
  - 每次检查用一次 Get-NetRoute / Get-NetIPInterface / Get-NetIPAddress 读取路由表、接口 metric 和地址。
  - dev 对应 InterfaceAlias。没有 dev 时，出接口取地址网段包含 gateway 的接口（最长前缀）。
  - 缺的用 New-NetRoute 补齐（只写 ActiveStore，与 Linux 一样重启后不保留）；
    gateway 和出接口相同、只有 metric 不对时用 Set-NetRoute 修正。
  - 冲突路由用 Remove-NetRoute 删除：同 metric 且不一致的（对应 Linux 上被 replace 掉的那条），
    以及实际 metric（路由 metric + 接口 metric，Windows 按这个选路）比期望路由小的。
  - 用 NotifyRouteChange2 / NotifyIpInterfaceChange / NotifyUnicastIpAddressChange
    监听路由、接口和地址变化，代替 ip monitor。

用法:
  unitao_auto_routes.py --path routes.json [--interval 300] [--debounce 1]
                        [--no-monitor] [--once] [--dry-run]

routes.json 格式:
  {"routes": [{"destination": "10.0.0.0/8", "gateway": "192.168.1.1", "dev": "eth0", "metric": 100}]}
  destination 必填（"default" 等同 0.0.0.0/0），gateway / dev / metric 可选，至少要有 gateway 或 dev。
  description 可选（字符串），说明路由的用途，只用于日志和 routes.current.json，不参与路由比较。
  支持 // 行注释和 /* */ 块注释（JSONC 风格），读取前去掉，字符串内的 // 和 /* 不受影响。
  路由组：用 destinations（数组）代替 destination，组内各目的地共用 gateway / dev / metric，
  展开成多条路由；按子网选路由时整组一起生效或不生效:
  {"routes": [{"gateway": "192.168.2.1", "destinations": ["10.0.0.0/8", "172.16.0.0/12"]},
              {"gateway": "192.168.3.1", "destinations": ["10.0.0.0/8", "172.16.0.0/12"]}]}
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

        self.description = raw.get("description") or None
        if self.description is not None and not isinstance(self.description, str):
            raise ValueError(f"description 必须是字符串: {raw!r}")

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

    def to_raw(self) -> dict:
        """转回 routes.json 的条目格式（写 routes.current.json 用）。"""
        raw = {"destination": self.dest}
        if self.gateway is not None:
            raw["gateway"] = str(self.gateway)
        if self.dev:
            raw["dev"] = self.dev
        raw["metric"] = self.metric
        if self.description:
            raw["description"] = self.description
        return raw

    def group(self) -> str:
        """日志按 description / gateway / dev / metric 分组（路由组展开后的各条路由同属一组）。"""
        parts = [f"[{self.description}]"] if self.description else []
        if self.gateway is not None:
            parts.append(f"网关 {self.gateway}")
        if self.dev:
            parts.append(f"dev {self.dev}")
        parts.append(f"metric {self.metric}")
        return " ".join(parts)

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


def strip_jsonc_comments(text: str) -> str:
    """去掉 JSONC 风格的注释：// 到行尾，以及 /* ... */ 块注释。

    字符串内的 // 和 /* 不受影响。注释内容替换成空格并保留换行，
    这样 json 报错的行列号仍然对得上原文件。
    """
    out = []
    i, n = 0, len(text)
    in_string = False
    while i < n:
        ch = text[i]
        if in_string:
            out.append(ch)
            if ch == "\\" and i + 1 < n:   # 转义字符：原样复制下一个字符
                out.append(text[i + 1])
                i += 2
                continue
            if ch == '"':
                in_string = False
            i += 1
        elif ch == '"':
            in_string = True
            out.append(ch)
            i += 1
        elif text.startswith("//", i):
            end = text.find("\n", i)
            if end == -1:
                end = n
            out.append(" " * (end - i))
            i = end
        elif text.startswith("/*", i):
            end = text.find("*/", i + 2)
            if end == -1:
                raise ValueError("块注释 /* 没有闭合")
            out.append("".join(c if c == "\n" else " " for c in text[i:end + 2]))
            i = end + 2
        else:
            out.append(ch)
            i += 1
    return "".join(out)


def load_routes(path: Path) -> list[RouteSpec]:
    if not path.is_file():
        raise ValueError(f"路由文件不存在: {path}")
    try:
        text = path.read_text(encoding="utf-8-sig")  # Windows 记事本可能带 BOM
        data = json.loads(strip_jsonc_comments(text))
    except (OSError, ValueError) as e:   # JSONDecodeError 是 ValueError 的子类
        raise ValueError(f"读取路由文件失败: {e}") from e
    if not isinstance(data, dict):
        raise ValueError("路由文件顶层必须是对象")
    routes = data.get("routes", [])
    if not isinstance(routes, list):
        raise ValueError("routes 必须是数组")

    specs = []
    seen = set()
    for raw in routes:
        for item in expand_group(raw):
            spec = RouteSpec(item)
            # 同 destination + metric 可以有多条（不同 gateway 对应不同子网），完全相同的才算重复
            key = (spec.dest, spec.metric, spec.gateway, spec.dev)
            if key in seen:
                raise ValueError(f"重复的路由: {spec.describe()}")
            seen.add(key)
            specs.append(spec)
    return specs


def expand_group(raw) -> list:
    """路由组（destinations 数组）展开成单条路由；普通条目原样返回。"""
    if not isinstance(raw, dict) or "destinations" not in raw:
        return [raw]
    if "destination" in raw:
        raise ValueError(f"destination 和 destinations 只能有一个: {raw!r}")
    dests = raw["destinations"]
    if not isinstance(dests, list) or not dests:
        raise ValueError(f"destinations 必须是非空数组: {raw!r}")
    common = {k: v for k, v in raw.items() if k != "destinations"}
    return [{**common, "destination": d} for d in dests]


def run_ip(args: list[str]) -> subprocess.CompletedProcess:
    return subprocess.run([IP_CMD, *args], capture_output=True, text=True)


def current_entries(spec: RouteSpec) -> list[dict]:
    result = run_ip([*spec.family, "-j", "route", "show", "exact", spec.dest, "table", "main"])
    if result.returncode != 0:
        raise RuntimeError(f"查询路由失败: {result.stderr.strip()}")
    entries = json.loads(result.stdout or "[]")
    # 只关心普通单播路由（unicast 时 ip -j 省略 type）
    return [e for e in entries if e.get("type", "unicast") == "unicast"]


def linux_subnets() -> list[dict]:
    """本机各地址所在的网段：[{"network", "dev"}]。点对点地址的对端也算。"""
    result = run_ip(["-j", "addr", "show"])
    if result.returncode != 0:
        raise RuntimeError(f"查询地址失败: {result.stderr.strip()}")
    subnets = []
    for link in json.loads(result.stdout or "[]"):
        for a in link.get("addr_info", []):
            for key in ("local", "address"):   # address 是点对点地址的对端
                if a.get(key) and "prefixlen" in a:
                    try:
                        net = ipaddress.ip_interface(f"{a[key]}/{a['prefixlen']}").network
                    except ValueError:
                        continue
                    subnets.append({"network": net, "dev": link.get("ifname")})
    return subnets


class Reconciler:
    """公共部分：读取配置、选出生效的条目、错误去重、dry-run；具体怎么查和改路由由子类实现。"""

    def __init__(self, path: Path, dry_run: bool):
        self.path = path
        self.dry_run = dry_run
        self.specs: list[RouteSpec] | None = None
        self.active: list[RouteSpec] = []      # 本次检查中生效的条目
        self.subnets: list[dict] = []          # 本机地址网段 [{"network", "dev", ...}]，由 begin_check 填写
        self.last_errors: dict[str, str] = {}  # 同一错误只记一次，避免每个周期刷日志
        self.last_state: dict[str, str] = {}   # 条目 -> 不生效的原因（生效为 ""），状态变化时才记日志
        # auto-route 管理的路由（describe -> RouteSpec），持久化在 routes.current.json
        self.state_path = path.with_name(f"{path.stem}.current.json")
        self.managed: dict[str, RouteSpec] | None = None   # 第一次检查时读取
        self.state_dirty = False                           # 状态文件损坏：本次检查结束后重写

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
        """每次检查开始时调用一次：填写 self.subnets（Windows 还在这里读取整张路由表）。"""
        raise NotImplementedError

    def reconcile_one(self, spec: RouteSpec) -> None:
        """让生效的条目落实到路由表。"""
        raise NotImplementedError

    def cleanup_one(self, spec: RouteSpec, action: str = "删除不生效的路由") -> None:
        """删除系统中与 spec 完全一致的路由（生效的条目要的除外）。"""
        raise NotImplementedError

    def load_state(self) -> None:
        """读取 routes.current.json。不存在：没有记录；读不出来：当作空记录，本次不删任何路由。"""
        self.managed = {}
        if not self.state_path.exists():
            return
        try:
            data = json.loads(self.state_path.read_text(encoding="utf-8-sig"))
            items = data["routes"]
            if not isinstance(items, list):
                raise ValueError("routes 必须是数组")
        except (OSError, ValueError, KeyError, TypeError) as e:
            self._report("__state__", f"读取 {self.state_path} 失败，当作没有记录（检查结束后重写）: {e}")
            self.state_dirty = True
            return
        for raw in items:
            try:
                spec = RouteSpec(raw)
            except ValueError as e:
                self._report("__state__", f"{self.state_path} 中有不合法的记录，忽略: {e}")
                self.state_dirty = True
                continue
            self.managed[spec.describe()] = spec

    def save_state(self) -> None:
        data = {"comment": "auto-route 管理的路由，由程序维护，请勿手动编辑",
                "routes": [spec.to_raw() for spec in self.managed.values()]}
        tmp = self.state_path.with_name(self.state_path.name + ".tmp")
        try:
            tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            os.replace(tmp, self.state_path)
            self._clear("__state_save__")
        except OSError as e:
            self._report("__state_save__", f"写入 {self.state_path} 失败: {e}")

    def gateway_subnets(self, spec: RouteSpec) -> list[dict]:
        """包含 spec.gateway 的本机地址网段（写了 dev 则只看 dev 上的）。"""
        return [s for s in self.subnets
                if s["network"].version == spec.gateway.version and spec.gateway in s["network"]
                and (spec.dev is None or s["dev"] == spec.dev)]

    def split_active(self) -> list[tuple[RouteSpec, str]]:
        """选出生效的条目放进 self.active，返回不生效的条目及原因。"""
        self.active = []
        inactive = []
        taken = set()
        for spec in self.specs:
            if spec.gateway is not None and not self.gateway_subnets(spec):
                where = f"网卡 {spec.dev} 上的" if spec.dev else "本机任何"
                inactive.append((spec, f"网关 {spec.gateway} 不在{where}地址网段内"))
            elif (spec.dest, spec.metric) in taken:
                inactive.append((spec, "同目的地、同 metric 的前一条已生效"))
            else:
                taken.add((spec.dest, spec.metric))
                self.active.append(spec)
        return inactive

    def _log_state_changes(self, inactive: list[tuple[RouteSpec, str]]) -> None:
        """生效状态变化时按组记日志（启动时每组记一次），一组一行。"""
        state = {spec.describe(): "" for spec in self.active}
        state.update({spec.describe(): reason for spec, reason in inactive})
        changed: dict[tuple[str, str], list[str]] = {}
        for spec in self.specs:
            name = spec.describe()
            if self.last_state.get(name) != state[name]:
                changed.setdefault((spec.group(), state[name]), []).append(spec.dest)
        for (group, reason), dests in changed.items():
            if reason:
                log.info("不生效（%s）: %s: %s", reason, group, ", ".join(dests))
            else:
                log.info("生效: %s: %s", group, ", ".join(dests))
        self.last_state = state

    def wanted_by_active(self, spec: RouteSpec, entry: dict) -> bool:
        return any(a.dest == spec.dest and a.matches(entry) for a in self.active)

    def run_once(self) -> bool:
        self.reload()
        try:
            self.begin_check()
        except (RuntimeError, json.JSONDecodeError, OSError) as e:
            self._report("__table__", f"读取路由表失败: {e}")
            return False
        self._clear("__table__")

        inactive = self.split_active()
        self._log_state_changes(inactive)

        if self.managed is None:
            self.load_state()
        recorded = {name: spec.to_raw() for name, spec in self.managed.items()}

        ok = True
        for spec in self.active:
            try:
                self.reconcile_one(spec)
                # 写进 routes.json、生效且已落实的路由都归 auto-route 管（不管原来是谁加的）
                self.managed[spec.describe()] = spec
                self._clear(spec.describe())
            except (RuntimeError, json.JSONDecodeError, OSError) as e:
                self._report(spec.describe(), f"{spec.describe()}: {e}")
                ok = False
        for spec, _ in inactive:
            try:
                self.cleanup_one(spec)
                self._clear(spec.describe())
            except (RuntimeError, json.JSONDecodeError, OSError) as e:
                self._report(spec.describe(), f"{spec.describe()}: 清理失败: {e}")
                ok = False

        # 还在 routes.json 中的记录同步 description 等字段
        for spec in self.specs:
            if spec.describe() in self.managed:
                self.managed[spec.describe()] = spec

        # 记录过、但已从 routes.json 删掉的条目：删除对应路由，删除成功才去掉记录（失败下次再试）
        listed = {spec.describe() for spec in self.specs}
        for name, spec in list(self.managed.items()):
            if name in listed:
                continue
            try:
                self.cleanup_one(spec, "删除已移出 routes.json 的路由")
                del self.managed[name]
                self._clear(name)
            except (RuntimeError, json.JSONDecodeError, OSError) as e:
                self._report(name, f"{name}: 删除已移出 routes.json 的路由失败: {e}")
                ok = False

        if not self.dry_run:
            current = {name: spec.to_raw() for name, spec in self.managed.items()}
            if current != recorded or self.state_dirty:
                self.save_state()
                self.state_dirty = False
        return ok


class LinuxReconciler(Reconciler):
    """用 iproute2 的 ip 命令查询和修改路由。"""

    def _ip_change(self, args: list[str], action: str) -> None:
        def execute():
            result = run_ip(args)
            if result.returncode != 0:
                raise RuntimeError(f"{action}失败: ip {' '.join(args)} -> {result.stderr.strip()}")
        self._change(action, "ip " + " ".join(args), " ".join(args[2:]), execute)

    def begin_check(self) -> None:
        self.subnets = linux_subnets()

    def _ip_del(self, spec: RouteSpec, e: dict, action: str) -> None:
        args = [*spec.family, "route", "del", spec.dest]
        if e.get("gateway"):
            args += ["via", e["gateway"]]
        if e.get("dev"):
            args += ["dev", e["dev"]]
        args += ["metric", str(entry_metric(e)), "table", "main"]
        self._ip_change(args, action)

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
            if self.wanted_by_active(spec, e):
                continue  # routes.json 中另一条生效的同目的地路由要的就是它
            self._ip_del(spec, e, "删除冲突路由")

    def cleanup_one(self, spec: RouteSpec, action: str = "删除不生效的路由") -> None:
        for e in current_entries(spec):
            if spec.matches(e) and not self.wanted_by_active(spec, e):
                self._ip_del(spec, e, action)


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
    addresses = @(Get-NetIPAddress -PolicyStore ActiveStore | ForEach-Object {
        @{ ip = "$($_.IPAddress)"; prefix = [int]$_.PrefixLength; ifindex = $_.InterfaceIndex
           alias = $_.InterfaceAlias } })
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

        self.subnets: list[dict] = []
        for a in data.get("addresses") or []:
            try:   # IPv6 链路本地地址带 %<zone>
                net = ipaddress.ip_interface(f"{a['ip'].split('%')[0]}/{a['prefix']}").network
            except ValueError:
                continue
            self.subnets.append({"network": net, "dev": a["alias"], "ifindex": a["ifindex"]})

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

    def out_interface(self, spec: RouteSpec, gateway_subnets: list[dict]) -> int:
        """期望路由的出接口 ifindex：有 dev 用 dev，否则取地址网段包含 gateway 的接口（最长前缀，
        再按接口 metric）。不看直连路由：全隧道 VPN 的 0.0.0.0/1 之类会包含所有网关。"""
        family = WIN_AF[spec.network.version]
        if spec.dev:
            ifindex = self.ifalias.get((family, spec.dev))
            if ifindex is None:
                raise RuntimeError(f"网卡不存在: {spec.dev}")
            return ifindex
        if not gateway_subnets:
            raise RuntimeError(f"网关 {spec.gateway} 不在本机任何地址网段内，无法确定出接口")
        best = max(gateway_subnets, key=lambda s: (
            s["network"].prefixlen, -self.ifmetric.get((family, s["ifindex"]), 0)))
        return best["ifindex"]


class WindowsReconciler(Reconciler):
    """用 PowerShell NetTCPIP cmdlet 查询和修改路由。"""

    def __init__(self, path: Path, dry_run: bool):
        super().__init__(path, dry_run)
        self.table: WinTable | None = None

    def begin_check(self) -> None:
        self.table = WinTable(run_ps(PS_SNAPSHOT) or {})
        self.subnets = self.table.subnets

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
        ifindex = self.table.out_interface(spec, self.gateway_subnets(spec) if spec.gateway else [])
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
            if self.wanted_by_active(spec, e):
                continue  # routes.json 中另一条生效的同目的地路由要的就是它
            if entry_metric(e) != spec.metric and e["metric"] + e["ifmetric"] >= wanted:
                continue
            self._remove(spec, e, "删除冲突路由")

    def cleanup_one(self, spec: RouteSpec, action: str = "删除不生效的路由") -> None:
        for e in self.table.entries(spec):
            if spec.matches(e) and not self.wanted_by_active(spec, e):
                self._remove(spec, e, action)

    def _remove(self, spec: RouteSpec, e: dict, action: str) -> None:
        nh = e["gateway"] or ("::" if spec.network.version == 6 else "0.0.0.0")
        self._ps_change(f"Remove-NetRoute {self._route_key(e['dst'], e['ifindex'], nh)} -Confirm:$false",
                        action, describe_entry(e))
        self.table.routes.remove(e)


def make_reconciler(path: Path, dry_run: bool) -> Reconciler:
    return (WindowsReconciler if IS_WINDOWS else LinuxReconciler)(path, dry_run)


class RouteMonitor(threading.Thread):
    """运行 `ip monitor route link address`，每收到一行输出就置位 trigger。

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
                self.proc = subprocess.Popen([IP_CMD, "monitor", "route", "link", "address"],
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
    """Windows：用 NotifyRouteChange2 / NotifyIpInterfaceChange / NotifyUnicastIpAddressChange
    监听路由、接口和地址变化。

    回调在系统线程池中调用，只置位 trigger，由主循环做完整检查。接口变化也要监听：
    接口 metric 改变会影响选路，网卡重新出现时要补上之前失败的路由；地址变化决定哪些条目生效。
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
        for name in ("NotifyRouteChange2", "NotifyIpInterfaceChange", "NotifyUnicastIpAddressChange"):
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
        log.info("已注册路由、网卡和地址变化通知")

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
