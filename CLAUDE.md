# CLAUDE.md

本文件为 Claude Code (claude.ai/code) 在此仓库中工作时提供指导。

## 项目概述

UniTao-ServerConfig 是一个数据驱动的服务器配置自动化工具。它将**配置数据**（定义期望状态的 JSON 文件）与**执行逻辑**（将数据转换为系统命令的 Python 脚本）分离。其理念更接近 Terraform（期望状态调和）而非 Ansible（过程式任务列表）。

目前主要领域是 **KVM 虚拟化**——在 Linux KVM 主机上创建虚拟机、磁盘镜像和网络桥接。

## 如何运行

```bash
# 安装 Python 依赖到 src/extlib/（deploy-service.sh 会按需自动运行这两个脚本）
./src/req_install.sh

# 安装 KVM 所需的系统软件包（qemu-system-x86、libvirt、genisoimage、openvswitch 等）
./src/kvm_install.sh

# 禁止主机自动组装 md RAID（deploy-service.sh 每次都会运行；幂等）
sudo ./src/kvm_disable_md_auto.sh

# 运行任意组件 — runpy.sh 设置 PYTHONPATH=src/，然后用你的参数执行 python3
./src/runpy.sh src/kvm/vm/kvm_vm.py --path src/kvm/vm/example/vm.json
./src/runpy.sh src/kvm/image/kvm_image.py --path <磁盘数据文件路径.json>
./src/runpy.sh src/kvm/iso/kvm_iso.py --path <ISO数据文件路径.json>
./src/runpy.sh src/network/bridge/net_bridge.py --path <桥接数据文件路径.json>

# 列出可挂给 VM 的主机设备（USB / 整块磁盘）
./src/runpy.sh src/kvm/device/kvm_device.py [--type usb|block]

# 生成随机 MAC 地址
./src/runpy.sh src/network/bridge/generate_mac.py

# 反向生成桥接数据文件 — 人工逐个运行：先用 --name 确定要为哪个网桥生成数据文件（类似 Terraform import）
./src/runpy.sh src/network/bridge/net_bridge_reverse.py --name br0
./src/runpy.sh src/network/bridge/net_bridge_reverse.py --name br0 --path <桥接数据文件.json>

# auto-route（领域工具，在 VM 内运行；需要 root，--dry-run 只打印不改路由）
python3 src/domain/auto-route/unitao_auto_routes.py --path <routes.json> --once --dry-run
sudo src/domain/auto-route/install.sh --install-dir <安装目录> --routes <routes.json>   # 首次安装
sudo src/domain/auto-route/install.sh                                                  # 更新，沿用原目录/routes.json/interval
src/domain/auto-route/deploy.sh <vm_ip> [ssh_user] [--install-dir <目录>] [--routes <routes.json>]
# Windows（管理员 PowerShell）：用 WinSW 注册为服务，参数与 install.sh 对应
powershell -ExecutionPolicy Bypass -File src\domain\auto-route\install.ps1 -InstallDir C:\unitao\auto-route -Routes <routes.json>
```

此仓库中**没有测试、没有 lint 配置、也没有构建步骤**。

## 架构

### 核心模式：JSON 数据 → Python → 系统命令

每个组件都遵循相同的模式：
1. 接受一个 `--path` 参数，指向描述期望状态的 **JSON 数据文件**。
2. JSON 文件名（不含 `.json`）通过 `Util.file_data_name()` 成为**实体名称**（虚拟机名、镜像名、桥接名）。
3. 验证 JSON 结构和值的合法性。
4. 将验证后的数据转换为 shell 命令（`virsh`、`virt-install`、`qemu-img`、`brctl`、`ip`、`genisoimage` 等），通过 `Util.run_command()` 执行。

例外：只读的辅助工具不管理实体，不接受 `--path` 数据文件——`generate_mac.py`（生成 MAC）、`net_bridge_reverse.py`（`--name`，反向生成数据文件）、`kvm_device.py`（`--type`，列出可直通的主机设备）。

### 共享库 (`src/shared/`)

- **`utilities.py`** — `Util` 类，包含静态方法：`read_json_file()`（读取 JSON 文件）、`run_command()`（subprocess 封装，非零退出时抛出 `SystemError`）、`abs_path()`、`file_data_name()`（从文件路径提取实体名称）、`write_file()`、`write_text_atomic()`/`write_json_atomic()`（临时文件 + rename 原子替换，保留原文件权限，跟随符号链接）、`compare_dict()`、`is_int_str()`、`parse_mac_address()`。
- **`logger.py`** — `Log.get_logger(name, log_file, level)` 返回配置好的 `logging.Logger`，支持控制台输出和可选的日志文件输出。重新调用时会清除重复的 handler。

### KVM 虚拟机管理 (`src/kvm/vm/kvm_vm.py`)

最核心的模块。包含两个类：

- **`KvmVm`** — 虚拟机生命周期管理器。负责：
  1. 验证虚拟机 JSON 定义（vCPU、RAM、磁盘、网络、操作系统类型/变体、期望状态、Cloud-Init 设置）。
  2. 解析相对路径 — 支持 `{vmPath}` 占位符，在验证时替换为实际的虚拟机目录路径。
  3. `create_vm()`：已停止的 persistent domain 先 `virsh undefine`（失败则拒绝启动），按 VM JSON 重建，避免 `virsh start` 旧定义绕过直通检查。准备 cloud-init ISO 和磁盘镜像，运行 `virt-install --print-xml` 写入 XML 定义文件（校验定义）；仅当 `vmState` 为 `running` 时才带上直通设备并调用 `virsh create`（它会立即开机，期望 `stopped` 时不建 domain，避免开机一瞬间再被 destroy）。直通检查到 `virsh create` 在 `host_start_lock()` 内串行执行：线程锁 `_start_lock` 加 `/run/lock/unitao-kvm-vm-start.lock` 上的 `flock`，REST 服务与命令行跨进程也互斥。期间如果 domain 自己退出（来宾关机），undefine 失败也照常继续创建。
  4. `sync_vm_state()`：通过 `virsh destroy` / `virsh start` 调和虚拟机的运行/停止状态。
  5. `delete_vm()`：domain 运行中则 `virsh destroy`；仍存在（persistent domain）则 `virsh undefine --nvram`，失败再试 `virsh undefine`，domain 仍在时抛 `SystemError`。
  6. Cloud-Init 支持：生成 `user-data`、`meta-data` 和 `network-config` YAML 文件，通过 `genisoimage` 打包成 `cidata` ISO 文件，并作为 cdrom 挂载。同时将虚拟机 JSON 和网络 JSON 包含在 ISO 中以便自文档化。
  7. `hostCPU` 关键字：当存在且为 `true` 时，向 virt-install 添加 `--cpu host` 以启用 CPU 直通模式。
  8. `installIsoPath` 关键字：挂载安装 ISO 为 cdrom，并设置启动顺序 `--boot hd,cdrom`（空白盘不可启动时进入安装程序，装好后直接从硬盘启动）。REST 层通过 `installIso` 引用 `kvm_iso` 实体，`POST /vms/<name>/eject-iso` 卸载。
  9. `usbDevices` 关键字：`[{"vendorId", "productId"}]`（4 位小写十六进制），USB 直通。不经 virt-install `--hostdev`（设备拔掉时 virt-install 会失败），而是由 `add_usb_hostdevs()` 在 `--print-xml` 输出中追加 `<hostdev type='usb'>`，`startupPolicy='optional'` 使设备不在时 VM 仍可启动。REST 层见 `src/rest/api_vm_device.py`（`GET/POST /vms/<name>/usb`、`DELETE /vms/<name>/usb/<vid>:<pid>`）。**不支持热插拔**：POST/DELETE 要求 VM 已停止，下次启动生效。
  10. `blockDevices` 关键字：`[{"path"}]`，整块磁盘直通，`path` 必须是 `/dev/disk/by-id/<name>`（`/dev/sdX` 不稳定）。`create_vm_cmd()` 生成 `--disk path=...,format=raw,bus=virtio,cache=none,io=native`；有直通盘时系统盘和安装 ISO 用 `boot_order=` 显式排序，取代 `--boot hd,cdrom`，直通盘不参与启动。挂载/卸下前先 `virsh undefine` 遗留的 persistent domain，失败则不改 JSON。
     `validate_usb_devices()`/`validate_block_devices()` 不抛异常：格式错误的条目记 WARNING 后忽略，可用条目放在 `self.UsbCfg`/`self.BlockCfg`（不改 `VmData`，因为它会被写回 JSON），以免一个坏条目阻止 stop/delete。
     启动时 `resolve_passthrough()` 用 `KvmDevice.discover()` 重新检查 `usbDevices`/`blockDevices`：不在（块设备）、主机上有挂载点/LVM 等、被其他 domain 占用（含其分区被占用）、USB `vendor:product` 重复时跳过并记 WARNING（同时收集到 `PassWarnings`，由 `POST /start` 返回），VM 照常启动（libvirt 的块设备不支持 `startupPolicy`，重复的 USB 会让 `virsh create` 失败）。挂载接口另有跨 VM 的 `_claim_lock`，防止两个 VM 同时认领同一设备；VM JSON 的所有写入（`write_entity_data()`、`POST /vms`、`KvmVm` 写回）都用 `Util.write_json_atomic()`，占用扫描读不到写了一半的 VM JSON，读不出的 VM JSON 视为占用未知（所有设备不可挂）。REST 层同在 `api_vm_device.py`（`GET/POST /vms/<name>/block`、`DELETE /vms/<name>/block/<by-id 名>`），同样要求 VM 已停止。
  11. VNC 只监听 `127.0.0.1`（`--graphics vnc,listen=127.0.0.1`）。网页控制台见 `src/rest/api_console.py`：`GET /api/v1/vms/<name>/console` 提供 noVNC 页面，页面 `POST` 同一路径时启动一次性 `websockify --run-once`（连接断开即退出），VM stop/delete 时清理。

- **`KvmNetwork`** — 虚拟机网络接口配置。支持两种接口类型：
  - `bridge`：连接到 Linux 网桥或 OVS 网桥。OVS 网桥会添加 `virtualport_type=openvswitch`。
  - `macvtap`：直连接口 tap，桥接模式。
  - 生成 Cloud-Init `network-config` v2 格式的 YAML 配置，包含静态 IP、网关、可选的路由度量值和 DNS 服务器。

### KVM 镜像管理 (`src/kvm/image/kvm_image.py`)

- **`KvmImage`** — 从两种来源创建磁盘镜像：
  - `remote`：通过 `wget` 从 `downloadLink` 下载。
  - `local`：使用 `qemu-img create` 创建（支持 `qcow2` 和 `raw`/`img` 格式），可选基于基础镜像（`-b`/`-F` 参数），可选指定大小。
- 镜像是幂等的 — 如果 `imagePath` 处文件已存在，则跳过创建。

### KVM ISO 管理 (`src/kvm/iso/kvm_iso.py`)

- **`KvmIso`** — 只读安装介质（`.iso`），以 cdrom 方式挂载到虚拟机，与 `KvmImage` 分开管理，永远不会被当作磁盘或 backing file。
  - `remote`：从 `downloadLink` 下载，可选 `sha256` 校验。
  - `upload`：文件由 REST `PUT /api/v1/kvm_iso/<name>` 流式上传写入。
- 幂等 — `isoPath` 处文件已存在则跳过。REST 层见 `src/rest/api_kvm_iso.py`（`isoDataDir` 存定义 JSON，`isoFileDir` 存 `.iso` 文件）。

### 主机设备发现 (`src/kvm/device/kvm_device.py`)

- **`KvmDevice.discover(type)`** — 只读列出可挂给 VM 的主机设备：`usb`（sysfs `/sys/bus/usb/devices`，跳过 hub，用于 USB 直通）和 `block`（`lsblk` 整块磁盘，用于块设备直通，附 `/dev/disk/by-id` 路径）。USB 硬盘两边互相关联。每个设备带 `attachable`/`reason`：已挂在某个 domain 上（解析 `virsh dumpxml`）、`virsh` 查询失败（`errors.attached`，未知即不可挂）、主机上有挂载点、已激活的 LVM/加密/RAID 等子设备、有内核 holder（`/sys/block/<dev>/holders`）、所属 ZFS 池已导入、或是已挂载多盘 btrfs 的成员时不可挂。只有签名（`LVM2_member` 等）不算主机占用，因为可能是来宾在直通盘上写的；但主机默认会按签名自动组装 md RAID 并激活其上的 LVM，把直通盘占住，所以 `service/deploy-service.sh` 会运行 `src/kvm_disable_md_auto.sh`：主机在用的阵列（有挂载点/swap、LV 已打开、有进程打开；查询失败也按在用）补 `ARRAY` 行，`mdadm.conf` 设 `AUTO -all` 并 `update-initramfs -u`，停止主机没在用、也没列出的阵列；`mdadm.conf` 已有 `ARRAY` 行的阵列不动；`lsblk` 失败时 `discover_block()` 抛 `SystemError`，`discover()` 在结果中加 `errors.block`。命令行 `kvm_device.py` 是只读发现工具，与 `generate_mac.py` 一样不接受 `--path` 数据文件，不属于下面的 JSON 数据组件模式。REST 层为 `GET /api/v1/devices`（`src/rest/api_device.py`，默认只返回 id 和基本情况，支持 `?type=`、`?attachable=true`、`?detail=true`）和 `GET /api/v1/devices/<id>`（单个设备，USB 硬盘附带另一边的条目），并叠加受管 VM JSON 中 `usbDevices`/`blockDevices` 的占用（`configuredOn`），因为已停止的 VM 没有 domain，libvirt 看不到。

### 网络桥接 (`src/network/bridge/`)

- **`net_bridge.py`** — 网络桥接的数据模型、生命周期操作和实时发现。支持 `linuxBridge` 和 `ovsBridge` 类型及其关联的接口列表；根据 JSON 数据创建/删除网桥、增删接口、设置 MAC。另有静态方法 `discover_system_bridges()`（枚举主机现有网桥）与 `get_live_state()`（查询指定网桥的实时接口和 MAC），供 REST 与逆向工具复用。
- **`net_bridge_reverse.py`** — `net_bridge.py` 的逆向：读取主机上**已存在**的网桥，生成对应的桥接 JSON 数据文件（`bridgeType`/`interfaces`/`macAddress`），用于把存量网桥纳入数据驱动模型。人工逐个运行：`--name` 指定要生成的网桥（必填），`--path` 指定输出数据文件路径（.json，默认打印到 stdout）。
- **`generate_mac.py`** — 打印一个随机本地管理 MAC 地址（OUI 前缀 `0E:`）。

### 领域工具 (`src/domain/`)

装进 VM（或 VM 镜像）里运行的专用工具，不是在 KVM 主机上管理实体的组件：只依赖 Python 标准库和系统命令，不使用 `src/shared/` 的 `Util`/`Log`，也不走 `runpy.sh`。目前有 `wireguard/`（WireGuard mesh agent）和 `auto-route/`。

- **`auto-route/unitao_auto_routes.py`** — 常驻进程，让 main 路由表符合 `routes.json`（`{"routes": [{"destination", "gateway", "dev", "metric"}]}`，`destination` 可为 `default`，`gateway`/`dev` 至少一个）。路由组：用 `destinations` 数组代替 `destination`，共用 `gateway`/`dev`/`metric`/`description`，`expand_group()` 读取时展开成普通条目。可选 `description`（字符串）只用于日志分组（`RouteSpec.group()`）和 `routes.current.json`，不参与 `describe()`/路由比较。`routes.json` 支持 `//` 行注释和 `/* */` 块注释（`strip_jsonc_comments()` 读取前去掉，字符串内不受影响）。
  - 按子网选路由：先选出生效的条目（`split_active()`）——有 `gateway` 的条目仅当 `gateway` 落在本机某地址的网段内（有 `dev` 则须是 `dev` 上的地址；看地址不看直连路由，因为全隧道 VPN 的 `0.0.0.0/1` 包含一切）才生效，同 `destination`+`metric` 只有排在前面的一条生效；不生效条目留下的完全一致的路由删除（`cleanup_one()`，生效条目要的除外）。同目的地可写多条不同网关，完全相同的条目才算重复。生效状态按 `RouteSpec.group()`（description/gateway/dev/metric）分组记日志，启动时和变化时各一行。
  - `routes.current.json`（`--path` 旁边，`<名字>.current.json`）：记录 auto-route 管理的路由：写进 `routes.json`、生效且 `reconcile_one()` 成功的条目都记下（不管路由原来是谁加的）。记录不在 `routes.json` 中了 → `cleanup_one()` 删除完全一致的路由，成功才去掉记录。读不出来当作空记录并在检查后重写；dry-run 不写；临时文件 + `os.replace` 写入。卸载时保留。
  - 调和（生效的条目）：没有 `gateway`/`dev`/`metric` 完全一致的路由 → `ip route replace`；同目的地、metric 更小且不一致的路由会抢走流量 → `ip route del`（`routes.json` 中另一条生效的同目的地条目要的除外）；metric 更大的同目的地路由和未列出的目的地不动。
  - 触发：启动时；`ip monitor route link address` 有输出时（不解析内容，`--debounce` 去抖后做完整检查，自身改动引发的事件再查一次即收敛）；每 `--interval` 秒兜底（默认 300，覆盖丢事件和 `routes.json` 修改）。`ip monitor` 退出会自动重启并补查。`--no-monitor` 退回纯轮询。
  - 每次检查重新读取 `routes.json`（容忍 BOM），坏文件沿用上次成功加载的配置；同一错误只记一次日志。
  - 平台后端：`Reconciler` 是公共部分，`LinuxReconciler` 用 `ip`；`WindowsReconciler`（`sys.platform == "win32"`）用 PowerShell NetTCPIP cmdlet（`run_ps()`：`-EncodedCommand` 传脚本，强制 UTF-8 输出，结果包成一行 JSON），每次检查开始读一次整张表（`WinTable`），每个改动同步更新快照。`dev` 即 `InterfaceAlias`；无 `dev` 时取地址网段包含 `gateway` 的接口（最长前缀）；冲突按 路由 metric + 接口 metric 判断，同 metric 不一致的也删；只写 ActiveStore。监听用 ctypes 调 `NotifyRouteChange2`/`NotifyIpInterfaceChange`/`NotifyUnicastIpAddressChange`（`WinRouteMonitor`）。主循环用 `wait_event()` 分段等待，Windows 上也能及时响应 Ctrl+C（WinSW 停服务发 Ctrl+C）。
- **`auto-route/install.sh`** — 本机安装/更新/卸载（root）。脚本、`routes.json`、unit 文件都放在 `--install-dir`，unit 用 `systemctl link` 注册为 `unitao-auto-routes.service`。`--install-dir`、`--interval` 省略时从已注册 unit 的 `ExecStart` 找回原值（首次安装必须给 `--install-dir`）；`--routes` 先 dry-run 校验再覆盖，不给则保留已有 `routes.json`。兼容旧布局（unit 直接写在 `/etc/systemd/system/`）。
- **`auto-route/deploy.sh`** — 通过 SSH 拷文件到 VM 临时目录并 `sudo` 运行 `install.sh`。
- **`auto-route/install.ps1`** — Windows 版 `install.sh`（管理员，PowerShell 5.1 兼容，文件须为 UTF-8 BOM + CRLF，否则 5.1 按 GBK 读中文）。用 WinSW 注册服务 `unitao-auto-routes`：`winsw.json` 定义 WinSW 的 version/url/sha256（不进仓库，下载或 `-WinSW` 本地文件，SHA256 不符则中止；安装目录里已有且一致就沿用），由 `example/unitao-auto-routes.xml` 模板生成配置。`-InstallDir`/`-Interval`/`-Python` 省略时从已注册服务的 ImagePath 和 WinSW 配置找回；找不到 Python 时用 winget 为所有用户安装 `python.json` 的 `wingetId`（`Install-Python`），之后刷新 PATH 再找；去掉安装目录继承的权限（服务以 SYSTEM 运行脚本）；复制的文件统一 `Unblock-File`。
- 新增 auto-route 文件时，要同时加进 `install.sh` 和 `deploy.sh` 的拷贝列表（Windows 用到的文件还要加进 `install.ps1`）。详见 `src/domain/auto-route/README.md`。

### 归档代码 (`src/Archive/`)

早期迭代/遗留代码：
- **`shared/entity.py`** — 一个实体框架（`Entity`、`EntityOp`、`DataProvider`），用于当前状态与期望状态的调和循环。这是最初设计的架构，但当前活跃模块未使用。
- **`network/brctl/brctl.py`** — 使用实体框架的完整网桥生命周期操作（创建、删除、添加/移除接口、设置 MAC 地址）。
- **`network/veth/veth.py`** — 虚拟以太网对的创建/删除。

### 关键设计决策

- **无配置管理框架** — 原始 Python 脚本直接调用系统二进制文件。不使用 Ansible、Salt 或 Terraform provider。
- **基于文件的实体标识** — JSON 文件名即为实体标识。重命名文件会改变实体名称。
- **`{vmPath}` 占位符** — 虚拟机 JSON 可以使用 `{vmPath}` 语法引用相对于虚拟机目录的路径，在验证时解析。
- **无 Python 打包** — 脚本直接运行。`runpy.sh` 设置 `PYTHONPATH`，使 import 能从 `src/` 工作。外部库通过 `pip install --target` 安装到 `src/extlib/`。
- **`Util.run_command()` 在非零退出时始终抛出异常** — 没有错误恢复机制；失败会以 `SystemError` 向上传播。
