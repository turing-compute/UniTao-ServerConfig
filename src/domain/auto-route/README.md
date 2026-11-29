# auto-route 领域工具

让机器（通常是 VM）上的静态路由始终符合 `routes.json`：缺的补上，错的改正，路由被删或被其他程序改掉后自动恢复。

只依赖 Python 3 标准库和 `ip`（iproute2），可以直接装进 VM 镜像。

## 文件说明

| 文件 | 用途 |
|------|------|
| `unitao_auto_routes.py` | 主程序：常驻进程，监听路由变化并调和 |
| `install.sh` | 在本机安装 / 更新 / 卸载服务（VM 内或制作镜像时运行，需 root） |
| `deploy.sh` | 通过 SSH 把文件拷到目标 VM 并运行 `install.sh` |
| `example/routes.json` | 路由文件示例 |
| `example/unitao-auto-routes.service` | systemd unit 模板（`{auto-route-dir}` 由 `install.sh` 替换） |

安装目录没有默认值，由 `install.sh` / `deploy.sh` 的 `--install-dir` 指定。首次安装必填；已安装过时可省略，脚本会从已注册服务的 `ExecStart` 中找回原安装目录，用于更新和卸载。安装后的布局（`<安装目录>` 即 `--install-dir`）：

```
<安装目录>/unitao_auto_routes.py
<安装目录>/routes.json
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

- `gateway` 和 `dev` 至少填一个。
- 同一 `destination` + `metric` 不能重复；同一目的地不同 metric 可以并存（主备路由）。
- 启动时配置不合法直接退出；运行中改坏了，记一条错误并继续用上次成功加载的配置。

## 调和规则

只处理 main 路由表中 `routes.json` 列出的目的地，对每条路由：

1. 没有 `gateway` / `dev` / `metric` 都一致的路由 → `ip route replace` 补齐，或把同 metric 但不对的那条改正。
2. 同目的地、metric **更小**（优先级更高）且不一致的路由会抢走流量 → `ip route del` 删除。
   `routes.json` 中另一条同目的地条目要的路由除外。
3. 同目的地、metric **更大**的路由不影响实际选路 → 保留（例如 DHCP 装的备用路由）。
4. `routes.json` 中没有的目的地一律不管，**不会删除**。

## 什么时候检查

- 启动时检查一次。
- `ip monitor route link` 报告路由或网卡变化时：等待 `--debounce` 秒合并一批事件后检查。
  监听 link 事件是为了网卡重新出现时，立即补上之前因网卡不存在而失败的路由。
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

## 注意事项

- **DHCP 默认路由来回抢**：如果配置的 default 路由 metric 比 DHCP 装的大，程序会删掉 DHCP 那条，DHCP 续租或 NetworkManager 又会装回来，两边反复改。这种情况把配置的 metric 设得比 DHCP 的小即可，DHCP 那条会作为 metric 更大的备用路由保留。
- 只管 main 路由表，不支持策略路由表和多路径（ECMP）路由。
- 卸载服务不会删除已添加的路由。
