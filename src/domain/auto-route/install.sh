#!/usr/bin/env bash
#
# install.sh — 在本机安装 / 更新 / 卸载 auto-route 服务（需要 root）。
#
# 可在 VM 内直接运行，也可在制作镜像时运行；deploy.sh 会把文件拷到目标 VM 后调用它。
#
# 步骤:
#   1. 安装 unitao_auto_routes.py 到 /opt/unitao/domain/auto-route/ 并检查语法
#   2. 安装 routes.json：指定 --routes 时覆盖；否则保留已有的，没有则写入空列表
#   3. 用 --once --dry-run 校验配置，打印将要做的改动
#   4. 生成 systemd unit 到同一目录，systemctl link 注册，enable 并 (re)start 服务
#
# 用法:
#   sudo ./install.sh [--routes <routes.json>] [--interval <秒>]
#   sudo ./install.sh --uninstall
#
#   --routes    — 要安装的路由文件（不指定则保留已有的 routes.json）
#   --interval  — 兜底检查间隔秒数（默认沿用 unit 模板中的 300）
#   --uninstall — 停止并删除服务和脚本（保留 routes.json）
#
set -euo pipefail

SRC_DIR="$(cd "$(dirname "$0")" && pwd)"
INSTALL_DIR="/opt/unitao/domain/auto-route"
SCRIPT_NAME="unitao_auto_routes.py"
UNIT_NAME="unitao-auto-routes.service"
UNIT_TEMPLATE="${SRC_DIR}/example/${UNIT_NAME}"
UNIT_FILE="${INSTALL_DIR}/${UNIT_NAME}"            # unit 文件本体，和脚本放在一起
UNIT_LINK="/etc/systemd/system/${UNIT_NAME}"      # systemctl link 生成的符号链接
ROUTES_PATH="${INSTALL_DIR}/routes.json"

ROUTES=""
INTERVAL=""
UNINSTALL=0

usage() { sed -n '/^# 用法:/,/^set -euo/p' "$0" | sed '$d; s/^# \{0,1\}//'; exit "${1:-0}"; }
die() { echo "ERROR: $*" >&2; exit 1; }

while [[ $# -gt 0 ]]; do
    case "$1" in
        --routes)    [[ $# -ge 2 ]] || die "--routes 需要参数"; ROUTES="$2"; shift 2 ;;
        --interval)  [[ $# -ge 2 ]] || die "--interval 需要参数"; INTERVAL="$2"; shift 2 ;;
        --uninstall) UNINSTALL=1; shift ;;
        -h|--help)   usage ;;
        *)           echo "未知参数: $1" >&2; usage 2 ;;
    esac
done

[[ $EUID -eq 0 ]] || die "需要 root 权限，请用 sudo 运行"
command -v systemctl >/dev/null || die "未找到 systemctl"

# ── 卸载 ───────────────────────────────────────────────────────────────

if [[ $UNINSTALL -eq 1 ]]; then
    echo "=== 卸载 auto-route ==="
    systemctl disable --now "$UNIT_NAME" 2>/dev/null || true   # 同时删除 link 生成的符号链接
    rm -f "$UNIT_LINK"
    systemctl daemon-reload
    rm -f "${INSTALL_DIR}/${SCRIPT_NAME}" "$UNIT_FILE"
    rm -rf "${INSTALL_DIR}/__pycache__"
    echo "  服务和脚本已删除。"
    [[ -f "$ROUTES_PATH" ]] && echo "  保留了 ${ROUTES_PATH}，不需要可手动删除。"
    echo "  注意：已添加的路由不会被删除。"
    exit 0
fi

# ── 安装 ───────────────────────────────────────────────────────────────

command -v python3 >/dev/null || die "未找到 python3"
command -v ip >/dev/null || die "未找到 ip（iproute2）"
[[ -f "${SRC_DIR}/${SCRIPT_NAME}" ]] || die "找不到 ${SRC_DIR}/${SCRIPT_NAME}"
[[ -f "$UNIT_TEMPLATE" ]] || die "找不到 unit 模板 ${UNIT_TEMPLATE}"
if [[ -n "$INTERVAL" ]]; then
    [[ "$INTERVAL" =~ ^[1-9][0-9]*$ ]] || die "--interval 必须是正整数: $INTERVAL"
fi
if [[ -n "$ROUTES" ]]; then
    [[ -f "$ROUTES" ]] || die "路由文件不存在: $ROUTES"
fi

echo "=== 安装 auto-route ==="

echo "[1/4] 安装脚本到 ${INSTALL_DIR} ..."
install -d -m 755 "$INSTALL_DIR"
install -m 755 "${SRC_DIR}/${SCRIPT_NAME}" "${INSTALL_DIR}/${SCRIPT_NAME}"
python3 -m py_compile "${INSTALL_DIR}/${SCRIPT_NAME}" || die "${SCRIPT_NAME} 语法错误"
rm -rf "${INSTALL_DIR}/__pycache__"
echo "  ${SCRIPT_NAME} OK"

echo "[2/4] 安装路由文件 ..."
if [[ -n "$ROUTES" ]]; then
    # 先校验再覆盖，坏文件不会替换掉正在用的配置
    python3 "${INSTALL_DIR}/${SCRIPT_NAME}" --path "$ROUTES" --once --dry-run >/dev/null \
        || die "路由文件校验失败: $ROUTES"
    install -m 644 "$ROUTES" "$ROUTES_PATH"
    echo "  ${ROUTES} -> ${ROUTES_PATH}"
elif [[ -f "$ROUTES_PATH" ]]; then
    echo "  保留已有的 ${ROUTES_PATH}"
else
    echo '{"routes": []}' > "$ROUTES_PATH"
    chmod 644 "$ROUTES_PATH"
    echo "  写入空的 ${ROUTES_PATH}（编辑后 systemctl restart ${UNIT_NAME} 立即生效）"
fi

echo "[3/4] 校验配置（dry-run，以下为将要做的改动）..."
python3 "${INSTALL_DIR}/${SCRIPT_NAME}" --path "$ROUTES_PATH" --once --dry-run \
    || die "配置校验失败: ${ROUTES_PATH}"

echo "[4/4] 安装并启动 systemd 服务 ..."
unit="$(sed "s|{auto-route-dir}|${INSTALL_DIR}|g" "$UNIT_TEMPLATE")"
if [[ -n "$INTERVAL" ]]; then
    unit="$(sed -E "s/--interval [0-9]+/--interval ${INTERVAL}/" <<< "$unit")"
fi
printf '%s\n' "$unit" > "$UNIT_FILE"
chmod 644 "$UNIT_FILE"
# 旧版本把 unit 直接写在 /etc/systemd/system/，那里已有普通文件或指向别处的链接时 link 会失败，先清掉
if [[ -e "$UNIT_LINK" || -L "$UNIT_LINK" ]] && [[ "$(readlink -f "$UNIT_LINK")" != "$UNIT_FILE" ]]; then
    systemctl disable "$UNIT_NAME" >/dev/null 2>&1 || true
    rm -f "$UNIT_LINK"
    echo "  已移除旧的 ${UNIT_LINK}"
fi
systemctl link "$UNIT_FILE" >/dev/null
systemctl daemon-reload
echo "  ${UNIT_LINK} -> ${UNIT_FILE}"
systemctl enable "$UNIT_NAME" >/dev/null
systemctl restart "$UNIT_NAME"
sleep 2
if systemctl is-active --quiet "$UNIT_NAME"; then
    echo "  ${UNIT_NAME} 运行中"
else
    journalctl -u "$UNIT_NAME" -n 20 --no-pager >&2 || true
    die "${UNIT_NAME} 启动失败"
fi

echo ""
echo "=== 安装完成 ==="
echo "  查看日志: journalctl -u ${UNIT_NAME} -f"
