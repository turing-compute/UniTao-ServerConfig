# auto-route 领域工具

让机器（通常是 VM）上的静态路由始终符合 `routes.json`：缺的补上，错的改正，路由被删或被其他程序改掉后自动恢复。

只依赖 Python 3 标准库：Linux 上用 `ip`（iproute2），可以直接装进 VM 镜像；Windows 上用系统自带的 PowerShell（NetTCPIP 模块），由 [WinSW](https://github.com/winsw/winsw) 注册为服务，见 [Windows](#windows)。

## 文件说明

| 文件 | 用途 |
|------|------|
| `unitao_auto_routes.py` | 主程序：常驻进程，监听路由变化并调和 |
| `install.sh` | 在本机安装 / 更新 / 卸载服务（VM 内或制作镜像时运行，需 root） |
| `deploy.sh` | 通过 SSH 把文件拷到目标 VM 并运行 `install.sh` |
| `install.ps1` | Windows 上安装 / 更新 / 卸载服务（需管理员） |
| `winsw.json` | `install.ps1` 使用的 WinSW 版本、下载链接和 SHA256 |
| `python.json` | 找不到 Python 时 `install.ps1` 用 winget 安装的版本（`wingetId`） |
| `example/routes.json` | 路由文件示例：按网关分组的两个子网（路由组）和一条单独写的路由，带 `description` 和注释 |
| `example/unitao-auto-routes.service` | systemd unit 模板（`{auto-route-dir}` 由 `install.sh` 替换） |
| `example/unitao-auto-routes.xml` | WinSW 配置模板（`{python}`、`{auto-route-dir}` 由 `install.ps1` 替换） |

安装目录没有默认值，由 `install.sh` / `deploy.sh` 的 `--install-dir` 指定。首次安装必填；已安装过时可省略，脚本会从已注册服务的 `ExecStart` 中找回原安装目录，用于更新和卸载。安装后的布局（`<安装目录>` 即 `--install-dir`）：

```
<安装目录>/unitao_auto_routes.py
<安装目录>/routes.json
<安装目录>/routes.current.json                     # auto-route 加过的路由记录（程序维护）
<安装目录>/unitao-auto-routes.service              # unit 文件本体
/etc/systemd/system/unitao-auto-routes.service    # systemctl link 生成的符号链接
```

所有文件都在安装目录下，unit 通过 `systemctl link` 注册到 systemd。

- 安装目录必须是绝对路径，只能包含字母、数字和 `._/@+-`（路径会写进 unit 的 `ExecStart`）。
- 安装目录所在文件系统必须在开机早期可用（和根分区在同一文件系统即可），否则开机时 systemd 找不到 unit。
- 一台机器只有一个 `unitao-auto-routes` 服务。换目录重新安装时，旧的链接会被替换，旧目录里的文件不会删除。

## routes.json

```json
{
  "routes": [
    { "destination": "192.168.10.0/24", "gateway": "192.168.1.1" },
    { "destination": "10.0.0.0/8", "gateway": "192.168.1.1", "dev": "eth0", "metric": 100 },
    { "destination": "default", "gateway": "192.168.1.1", "metric": 50 },
    { "destination": "fd00:10::/64", "dev": "eth1" }
  ]
}
```

| 字段 | 必填 | 说明 |
|------|------|------|
| `destination` | 是 | 目的网段，IPv4 / IPv6 均可；`default` 等同 `0.0.0.0/0` |
| `gateway` | 否 | 下一跳，IP 版本须与 `destination` 一致 |
| `dev` | 否 | 出接口；不填时不检查接口 |
| `metric` | 否 | 非负整数，默认 0 |
| `description` | 否 | 说明路由的用途（字符串）。只用于日志和 `routes.current.json`，不参与路由比较，只改它不会触发任何路由改动 |

- `gateway` 和 `dev` 至少填一个。
- 完全相同的条目不能重复；同一目的地可以写多条：不同 metric 并存（主备路由），或不同 `gateway`（按子网选路由，见下）。

### 注释

`routes.json` 支持 JSONC 风格的注释：`//` 到行尾，以及 `/* ... */` 块注释。读取前会去掉，不参与路由比较，字符串里的 `//` 和 `/*` 不受影响：

```jsonc
{
  // 公司内网
  "routes": [
    /* 在家经 VPN VM */ { "description": "家里", "gateway": "192.168.1.1" },
    {
      "gateway": "192.168.2.1",
      "destinations": [
        "10.0.0.0/8",     // 公司内网
        "172.16.0.0/12"   // 研发网
      ]
    }
  ]
}
```

注释是给 `routes.json` 看的；想在日志和 `routes.current.json` 里看到说明时用 `description`（见上表）。用 `jq` 等严格的 JSON 工具处理这个文件前，需要先去掉注释。

### 路由组

多个目的地走同一个网关时，用 `destinations`（数组）代替 `destination`，`gateway` / `dev` / `metric` / `description` 只写一次，组内各目的地共用：

```json
{ "description": "公司内网", "gateway": "192.168.2.1", "metric": 10, "destinations": ["10.0.0.0/8", "172.16.0.0/12", "100.64.0.0/10"] }
```

按用途分组时，同一网关可以写多个组，各写各的 `description`，日志里也分开显示（同一网关下不能有重复的目的地）。

路由组只是写法上的简化，读取时展开成多条普通路由，和逐条写完全等价；两种写法可以在同一个文件里混用。`destination` 和 `destinations` 只能有一个，`destinations` 不能为空。
- 启动时配置不合法直接退出；运行中改坏了，记一条错误并继续用上次成功加载的配置。

## 按子网选路由

机器在不同网络之间移动（例如笔记本在家和在公司）时，同一目的地可以按所在子网走不同网关。按网关写路由组最方便：

```json
{
  "routes": [
    { "gateway": "192.168.2.1", "destinations": ["10.0.0.0/8", "172.16.0.0/12"] },
    { "gateway": "192.168.3.1", "destinations": ["10.0.0.0/8", "172.16.0.0/12"] }
  ]
}
```

每次检查先决定哪些条目**生效**：

- 有 `gateway` 的条目，只有 `gateway` 落在本机某个地址的网段内才生效（写了 `dev` 则必须是 `dev` 上的地址）。
  看的是网卡地址（如 `192.168.2.86/24`），不是直连路由：全隧道 VPN 的 `0.0.0.0/1` 之类会包含所有网关。
- 只有 `dev` 没有 `gateway` 的条目总是生效。
- 生效的条目中，`destination` + `metric` 相同的只有排在前面的那条生效（例如同时连着两个子网）。
- **不生效**的条目，如果系统里还有和它完全一致的路由（例如离开那个子网前加的），会被删除；生效的条目要的路由除外。

上例中机器在 `192.168.2.x` 时用第一组，在 `192.168.3.x` 时用第二组，两个都不在时都不生效。同一组的路由网关相同，总是一起生效或不生效。
启动时和生效状态变化时按组记日志（按 `description` / `gateway` / `dev` / `metric` 分组），一组一行，例如：

```
生效: [公司内网] 网关 192.168.3.1 metric 0: 10.0.0.0/8, 172.16.0.0/12
不生效（网关 192.168.2.1 不在本机任何地址网段内）: [家里内网] 网关 192.168.2.1 metric 0: 10.0.0.0/8, 172.16.0.0/12
```

## 调和规则

只处理 main 路由表中 `routes.json` 列出的目的地，对每条生效的路由：

1. 没有 `gateway` / `dev` / `metric` 都一致的路由 → `ip route replace` 补齐，或把同 metric 但不对的那条改正。
2. 同目的地、metric **更小**（优先级更高）且不一致的路由会抢走流量 → `ip route del` 删除。
   `routes.json` 中另一条生效的同目的地条目要的路由除外。
3. 同目的地、metric **更大**的路由不影响实际选路 → 保留（例如 DHCP 装的备用路由）。
4. `routes.json` 中没有的目的地不管；只有 auto-route 自己加过、后来从 `routes.json` 删掉的路由会被删除（见下节）。不生效的条目留下的路由按上一节删除。

## 删除条目：routes.current.json

**写进 `routes.json` 的条目就归 auto-route 管**：条目生效、对应的路由已落实（不管是 auto-route 加的，还是原本就有的），就记录在 `routes.json` 旁边的 `routes.current.json`（文件名由 `--path` 推出：`<名字>.json` → `<名字>.current.json`），格式和 `routes.json` 相同，由程序维护，不要手动编辑。

- 某条记录在 `routes.json` 中已经没有了 → 删除系统中与它完全一致的路由，再去掉这条记录（另一条生效的条目正好要这条路由时保留）。删除失败时保留记录，下次检查再试。
- 注意：如果在 `routes.json` 里写了一条和 DHCP / VPN 等装的**完全一致**（目的地、网关、dev、metric 都相同）的路由，之后从文件删掉这个条目，这条系统路由也会被删除。
- 从没生效过的条目（例如一直不在那个子网）不会被记录；生效过的条目变为不生效时，按上一节删除路由，记录保留到它从 `routes.json` 删掉为止。
- 文件读不出来时记一条错误，当作没有记录（本次不会因为它删除任何路由），检查结束后重写。
- `--dry-run` 只读取，不写入；会打印将要删除的路由。
- 卸载时保留这个文件，重新安装后仍能清理。

## 什么时候检查

- 启动时检查一次。
- `ip monitor route link address` 报告路由、网卡或地址变化时：等待 `--debounce` 秒合并一批事件后检查。
  监听 link 事件是为了网卡重新出现时，立即补上之前因网卡不存在而失败的路由；监听 address 事件是为了换网络（地址变化）时立即切换生效的条目。
- 每 `--interval` 秒兜底检查一次，覆盖 netlink 丢事件、`ip monitor` 重启期间的变化等。
- `ip monitor` 意外退出时 5 秒后自动重启，并立即补查一次。

每次检查都会重新读取 `routes.json`。修改文件本身不产生路由事件，所以改完后要等下一次事件或兜底检查才生效；
想立即生效就 `systemctl restart unitao-auto-routes`。

## 命令行

```bash
unitao_auto_routes.py --path routes.json [--interval 300] [--debounce 1] [--no-monitor] [--once] [--dry-run]
```

| 参数 | 说明 |
|------|------|
| `--path` | 路由文件（必填） |
| `--interval` | 兜底检查间隔秒数，默认 300；`--no-monitor` 时为轮询间隔，默认 30 |
| `--debounce` | 收到事件后等待多少秒再检查，默认 1 |
| `--no-monitor` | 不监听事件，只按 `--interval` 轮询 |
| `--once` | 只检查一次后退出（有失败时退出码 1） |
| `--dry-run` | 只打印要执行的 `ip` 命令，不实际改路由 |

改路由需要 root。上线前可以先 dry-run 看看会改什么：

```bash
sudo python3 unitao_auto_routes.py --path routes.json --once --dry-run
```

## 部署

### 远程部署到 VM

```bash
cd src/domain/auto-route
DIR=/opt/unitao/domain/auto-route
./deploy.sh 192.168.1.104 --install-dir $DIR --routes ./my-routes.json
./deploy.sh 192.168.1.104 root --install-dir $DIR --ssh-key ~/.ssh/host_key --routes ./my-routes.json --interval 120
./deploy.sh 192.168.1.104                        # 已安装过：沿用原目录，只更新脚本，保留 routes.json
```

SSH 用户默认 `ubuntu`，需要 sudo 权限。目标机需要 python3、iproute2、systemd。

- **不要用 `sudo` 运行 `deploy.sh`**：本机不需要 root，用 sudo 时 ssh 以 root 身份连接，用不到你自己的 SSH 密钥。
- 所有 ssh/scp 复用同一条连接（ControlMaster），用密码登录时只需输一次 SSH 密码。推荐先 `ssh-copy-id <用户>@<vm_ip>` 配好密钥。
- 在终端中运行时，`install.sh` 一步会分配 tty，VM 上的 sudo 需要密码时会提示输入；不在终端中运行（如 CI）时需要免密 sudo。

### 在本机安装（VM 内 / 制作镜像时）

```bash
DIR=/opt/unitao/domain/auto-route
sudo ./install.sh --install-dir $DIR --routes ./my-routes.json   # 安装或更新，覆盖 routes.json
sudo ./install.sh --install-dir $DIR                             # 只更新脚本和 unit；没有 routes.json 时写入空列表
sudo ./install.sh --routes ./my-routes.json                      # 已安装过：沿用原目录更新
sudo ./install.sh --uninstall                                    # 已安装过：停止并删除服务和脚本，保留 routes.json 和已加的路由
```

`install.sh` 会先用 `--once --dry-run` 校验路由文件（坏文件不会覆盖正在用的配置），并打印将要做的改动，然后 enable 并重启服务。重复运行是安全的。
省略 `--interval` 时同样沿用已有安装的值（首次安装为 300），更新不会把自定义的间隔改回默认值。
省略 `--install-dir` 时会打印沿用的目录；本机没装过则报错。卸载时如果给了 `--install-dir`，必须和已注册的服务所在目录一致，否则报错并提示实际目录。

## 运维

```bash
systemctl status unitao-auto-routes
journalctl -u unitao-auto-routes -f
```

日志中 `补齐` / `修复（原为 ...）` / `删除冲突路由` 记录每一次改动；同一个错误（例如网卡不存在）只记一次，恢复后记 `已恢复`。

## Windows

Windows 上同一个 `unitao_auto_routes.py` 自动改用 PowerShell 的 NetTCPIP cmdlet，`routes.json` 格式不变，由 `install.ps1` 用 WinSW 注册为 Windows 服务 `unitao-auto-routes`（LocalSystem，开机自动启动，进程退出 10 秒后重启）。

### 前提

- Windows PowerShell 5.1（Windows 10 / Server 2016 及以后自带）。
- Python 3.9+。`install.ps1` 按 `-Python` > 已有安装用的 > `py` 启动器 > PATH 中的 `python` > `C:\Program Files\Python3*` 查找，跳过 Microsoft Store 的 `python.exe` 占位程序。
  **都找不到时自动用 winget 为所有用户安装** `python.json` 中的版本（`winget install --exact --id <wingetId> --scope machine --silent`）；没有 winget 时报错，需手动安装。
  升级自动安装的版本时改 `python.json` 的 `wingetId`（如 `Python.Python.3.14`）。已经能找到 Python 时不会再安装，已有安装也继续沿用原来的 Python，换版本用 `-Python` 指定。
  Python 装在用户目录下时会警告：该用户能修改 Python，相当于能以 SYSTEM 身份运行代码。
- 能访问 GitHub 下载 WinSW；离线时先下载好，用 `-WinSW` 指定。

### 安装

用管理员身份打开 PowerShell。Windows 客户端默认不允许运行脚本，用 `-ExecutionPolicy Bypass` 运行：

```powershell
cd src\domain\auto-route
powershell -ExecutionPolicy Bypass -File .\install.ps1 -InstallDir C:\unitao\auto-route -Routes .\my-routes.json
powershell -ExecutionPolicy Bypass -File .\install.ps1 -Routes .\my-routes.json        # 已安装过：沿用原目录更新
powershell -ExecutionPolicy Bypass -File .\install.ps1 -WinSW D:\WinSW-x64.exe ...     # 离线：使用本地 WinSW
powershell -ExecutionPolicy Bypass -File .\install.ps1 -Uninstall                     # 停止并删除服务、脚本和 WinSW，保留 routes.json、日志和已加的路由
Get-Help .\install.ps1 -Detailed                                                      # 全部参数
```

参数和 `install.sh` 对应：`-InstallDir`、`-Routes`、`-Interval`、`-Uninstall`，省略时同样沿用已有安装的目录和间隔；另有 `-Python`、`-WinSW`。安装后的布局：

```
<安装目录>\unitao_auto_routes.py
<安装目录>\routes.json
<安装目录>\routes.current.json           # auto-route 加过的路由记录（程序维护）
<安装目录>\unitao-auto-routes.exe        # WinSW（改名为服务名）
<安装目录>\unitao-auto-routes.xml        # WinSW 配置
<安装目录>\unitao-auto-routes.out.log    # 程序日志（超过 10MB 滚动，保留 8 个）
```

- 安装目录应**专门用于 auto-route**：服务以 SYSTEM 身份运行目录中的脚本，`install.ps1` 会去掉目录继承的权限，只给 Administrators / SYSTEM 完全控制、Users 读取和执行（安装目录就是源码目录时不改权限，只警告）。
- 安装目录不能包含 `"` 和 `%`（WinSW 会展开 `%VAR%`）。
- 复制到安装目录的文件统一执行 `Unblock-File`，去掉从浏览器下载、zip 解压带来的“来自网络”标记。
  `install.ps1` 自己带这个标记时会被执行策略拦下，所以第一次要用 `-ExecutionPolicy Bypass`，或先 `Unblock-File .\install.ps1`。用 `git clone` 拿到的文件没有这个标记。

### WinSW 版本

WinSW 不放进仓库，`install.ps1` 按 `winsw.json` 下载（或用 `-WinSW` 指定的本地文件），校验 SHA256，不一致则中止：

```json
{
  "version": "2.14.2",
  "url": "https://github.com/winsw/winsw/releases/download/v2.14.2/WinSW-x64.exe",
  "sha256": "77bc980a..."
}
```

升级时改这三个字段（SHA256 可在 GitHub Release 页面的 asset 旁查看，或下载后 `Get-FileHash`），再运行一次 `install.ps1`：安装目录里的 WinSW 与 `winsw.json` 的 SHA256 不一致时会自动下载新版本，先校验再停服务替换。一致则沿用，不重复下载。

### 与 Linux 的差别

- `dev` 是网卡别名（`Get-NetAdapter` / `Get-NetIPInterface` 显示的 `InterfaceAlias`，如 `以太网`、`WLAN`）。
- 没写 `dev` 时，出接口取地址网段包含 `gateway` 的接口（最长前缀，相同时取接口 metric 小的）。
- Windows 按**路由 metric + 接口 metric** 选路。`metric` 字段对应路由 metric（`RouteMetric`）；删除冲突路由时比较的是两者之和：同 metric 且不一致的路由删除（对应 Linux 上被 `replace` 掉的那条），和比期望路由“和”更小的路由删除，更大的保留。
- 路由只写 ActiveStore（`-PolicyStore ActiveStore`），与 Linux 一样重启后不保留，由服务重新补上。
- 监听用 `NotifyRouteChange2` / `NotifyIpInterfaceChange` / `NotifyUnicastIpAddressChange`，代替 `ip monitor`；接口 metric 和地址变化也会触发检查。
- 修改 `routes.json` 后想立即生效：`Restart-Service unitao-auto-routes`。

```powershell
Get-Service unitao-auto-routes
Get-Content C:\unitao\auto-route\unitao-auto-routes.out.log -Wait -Tail 20
python C:\unitao\auto-route\unitao_auto_routes.py --path .\my-routes.json --once --dry-run   # 打印将要执行的 PowerShell 命令
```

## 注意事项

- **DHCP 默认路由来回抢**：如果配置的 default 路由 metric 比 DHCP 装的大，程序会删掉 DHCP 那条，DHCP 续租或 NetworkManager 又会装回来，两边反复改。这种情况把配置的 metric 设得比 DHCP 的小即可，DHCP 那条会作为 metric 更大的备用路由保留。
- 只管 main 路由表，不支持策略路由表和多路径（ECMP）路由。
- 卸载服务不会删除已添加的路由。要清理，先从 `routes.json` 删掉条目、等服务删除路由后再卸载，或手动 `ip route del`。
