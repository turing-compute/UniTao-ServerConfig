#!/usr/bin/env bash
#
# deploy.sh — 通过 SSH 把 auto-route 部署到目标 VM。
#
# 步骤:
#   1. 把脚本、unit 模板、install.sh（以及 --routes 指定的路由文件）拷到 VM 的临时目录
#   2. 在 VM 上 sudo 运行 install.sh（安装脚本、路由文件、systemd 服务并启动）
#   3. 删除临时目录
#
# 用法:
#   ./deploy.sh <vm_ip> [ssh_user] [--install-dir <目录>] [--ssh-key <path>] [--routes <routes.json>] [--interval <秒>]
#
#   vm_ip      — 目标 VM IP（必填）
#   --install-dir — VM 上的安装目录（绝对路径）。首次部署必填；
#                   VM 上已安装过时可省略，沿用已注册服务所在的目录
#   ssh_user   — SSH 用户（默认 ubuntu，需要免密 sudo）
#   --ssh-key  — SSH 私钥路径（可选，传给 ssh -i）
#   --routes   — 本地路由文件，部署为 VM 上的 routes.json（不指定则保留 VM 上已有的）
#   --interval — 兜底检查间隔秒数（不指定则沿用 VM 上已有安装的值，首次部署为 300）
#
# 示例:
#   ./deploy.sh 192.168.1.104 --install-dir /opt/unitao/domain/auto-route --routes ./my-routes.json
#   ./deploy.sh 192.168.1.104 root --install-dir /opt/unitao/domain/auto-route \
#       --ssh-key ~/.ssh/host_key --routes ./my-routes.json
#   ./deploy.sh 192.168.1.104                # 已安装过：沿用原目录，只更新脚本，保留 routes.json
#
# 前提:
#   - 目标 VM 有 python3、iproute2、systemd
#
set -euo pipefail

usage() { sed -n '/^# 用法:/,/^# 前提:/p' "$0" | sed '$d; s/^# \{0,1\}//'; exit "${1:-0}"; }

[[ "${1:-}" == "-h" || "${1:-}" == "--help" ]] && usage
[[ $# -ge 1 && "$1" != -* ]] || usage 2
VM_IP="$1"; shift
SSH_USER="ubuntu"
if [[ $# -ge 1 && "$1" != -* ]]; then
    SSH_USER="$1"; shift
fi

INSTALL_DIR=""
SSH_KEY=""
ROUTES=""
INTERVAL=""
while [[ $# -gt 0 ]]; do
    case "$1" in
        --install-dir) INSTALL_DIR="${2:?--install-dir 需要参数}"; shift 2 ;;
        --ssh-key)  SSH_KEY="${2:?--ssh-key 需要参数}"; shift 2 ;;
        --routes)   ROUTES="${2:?--routes 需要参数}"; shift 2 ;;
        --interval) INTERVAL="${2:?--interval 需要参数}"; shift 2 ;;
        -h|--help)  usage ;;
        *)          echo "未知参数: $1" >&2; usage 2 ;;
    esac
done

# 与 install.sh 相同的限制，提前报错（路径会写进 unit 的 ExecStart，也会拼进远程命令）。
# 不指定时由 VM 上的 install.sh 沿用已有安装目录，没装过则在那边报错。
if [[ -n "$INSTALL_DIR" && ! "$INSTALL_DIR" =~ ^/[A-Za-z0-9._/@+-]+$ ]]; then
    echo "ERROR: --install-dir 必须是绝对路径，只能包含字母、数字和 ._/@+-: $INSTALL_DIR" >&2
    exit 1
fi

SSH_OPTS=(-o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null -o ConnectTimeout=10)
[[ -n "$SSH_KEY" ]] && SSH_OPTS+=(-i "$SSH_KEY")
TARGET="${SSH_USER}@${VM_IP}"

SRC_DIR="$(cd "$(dirname "$0")" && pwd)"
if [[ -n "$ROUTES" && ! -f "$ROUTES" ]]; then
    echo "ERROR: 路由文件不存在: $ROUTES" >&2
    exit 1
fi

echo "=== auto-route 部署 ==="
echo "  Target: ${TARGET}"
echo "  Source: ${SRC_DIR}"
echo "  Install dir: ${INSTALL_DIR:-（沿用 VM 上已有的安装）}"
echo "  Routes: ${ROUTES:-（保留 VM 上已有的）}"
echo ""

echo "[1/3] 拷贝文件 ..."
REMOTE_DIR="$(ssh "${SSH_OPTS[@]}" "$TARGET" 'mktemp -d /tmp/unitao-auto-route.XXXXXX')"
trap 'ssh "${SSH_OPTS[@]}" "$TARGET" "rm -rf ${REMOTE_DIR}" 2>/dev/null || true' EXIT
ssh "${SSH_OPTS[@]}" "$TARGET" "mkdir -p ${REMOTE_DIR}/example"
scp -q "${SSH_OPTS[@]}" "${SRC_DIR}/unitao_auto_routes.py" "${SRC_DIR}/install.sh" "${TARGET}:${REMOTE_DIR}/"
scp -q "${SSH_OPTS[@]}" "${SRC_DIR}/example/unitao-auto-routes.service" "${TARGET}:${REMOTE_DIR}/example/"
INSTALL_ARGS=""
[[ -n "$INSTALL_DIR" ]] && INSTALL_ARGS+=" --install-dir ${INSTALL_DIR}"
if [[ -n "$ROUTES" ]]; then
    scp -q "${SSH_OPTS[@]}" "$ROUTES" "${TARGET}:${REMOTE_DIR}/routes.json"
    INSTALL_ARGS+=" --routes ${REMOTE_DIR}/routes.json"
fi
[[ -n "$INTERVAL" ]] && INSTALL_ARGS+=" --interval ${INTERVAL}"
echo "  -> ${TARGET}:${REMOTE_DIR}"

echo ""
echo "[2/3] 运行 install.sh ..."
ssh "${SSH_OPTS[@]}" "$TARGET" "sudo bash ${REMOTE_DIR}/install.sh${INSTALL_ARGS}"

echo ""
echo "[3/3] 清理临时文件 ..."
# 由 trap 完成

echo ""
echo "=== 部署完成 ==="
echo "  查看日志: ssh ${TARGET} journalctl -u unitao-auto-routes -f"
