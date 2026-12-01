#!/usr/bin/env bash
#
# install.sh — 在本机安装 / 更新 / 卸载 auto-route 服务（需要 root）。
#
# 可在 VM 内直接运行，也可在制作镜像时运行；deploy.sh 会把文件拷到目标 VM 后调用它。
#
# 步骤:
#   1. 安装 unitao_auto_routes.py 到 --install-dir 并检查语法
#   2. 安装 routes.json：指定 --routes 时覆盖；否则保留已有的，没有则写入空列表
#   3. 用 --once --dry-run 校验配置，打印将要做的改动
#   4. 生成 systemd unit 到同一目录，systemctl link 注册，enable 并 (re)start 服务
#
# 用法:
#   sudo ./install.sh [--install-dir <目录>] [--routes <routes.json>] [--interval <秒>]
#   sudo ./install.sh [--install-dir <目录>] --uninstall
#
#   --install-dir — 安装目录（绝对路径），脚本、routes.json、unit 文件都放在这里。
#                   首次安装必填；已安装过时可省略，沿用已注册服务所在的目录
#   --routes    — 要安装的路由文件（不指定则保留已有的 routes.json）
#   --interval  — 兜底检查间隔秒数（不指定则沿用已有安装的值，首次安装为 unit 模板中的 300）
#   --uninstall — 停止并删除服务和脚本（保留 routes.json）
#
# 示例:
#   sudo ./install.sh --install-dir /opt/unitao/domain/auto-route --routes ./my-routes.json
#   sudo ./install.sh --routes ./my-routes.json      # 已安装过：沿用原目录更新
#   sudo ./install.sh --uninstall                    # 已安装过：卸载原目录中的安装
#
set -euo pipefail

SRC_DIR="$(cd "$(dirname "$0")" && pwd)"
SCRIPT_NAME="unitao_auto_routes.py"
UNIT_NAME="unitao-auto-routes.service"
UNIT_TEMPLATE="${SRC_DIR}/example/${UNIT_NAME}"
UNIT_LINK="/etc/systemd/system/${UNIT_NAME}"      # systemctl link 生成的符号链接

INSTALL_DIR=""
ROUTES=""
INTERVAL=""
UNINSTALL=0

usage() { sed -n '/^# 用法:/,/^set -euo/p' "$0" | sed '$d; s/^# \{0,1\}//'; exit "${1:-0}"; }
die() { echo "ERROR: $*" >&2; exit 1; }

while [[ $# -gt 0 ]]; do
    case "$1" in
        --install-dir) [[ $# -ge 2 ]] || die "--install-dir 需要参数"; INSTALL_DIR="$2"; shift 2 ;;
        --routes)    [[ $# -ge 2 ]] || die "--routes 需要参数"; ROUTES="$2"; shift 2 ;;
        --interval)  [[ $# -ge 2 ]] || die "--interval 需要参数"; INTERVAL="$2"; shift 2 ;;
        --uninstall) UNINSTALL=1; shift ;;
        -h|--help)   usage ;;
        *)           echo "未知参数: $1" >&2; usage 2 ;;
    esac
done

# 已注册服务的安装目录：从 unit 的 ExecStart 中取脚本所在目录（没装过则为空）。
# 新布局（unit 在安装目录、link 注册）和旧布局（unit 直接写在 /etc/systemd/system）都适用。
installed_exec() {
    [[ -e "$UNIT_LINK" ]] || return 0
    grep -m1 '^ExecStart=' "$UNIT_LINK" || true
}
installed_dir() {
    local script
    script="$(installed_exec | grep -o "/[^ ]*/${SCRIPT_NAME}" || true)"
    [[ -n "$script" ]] && dirname "$script"
    return 0
}
# 已注册服务的 --interval 值（没装过或没写则为空）
installed_interval() {
    installed_exec | grep -oE -- '--interval [1-9][0-9]*' | awk '{print $2}' || true
}

if [[ -z "$INSTALL_DIR" ]]; then
    INSTALL_DIR="$(installed_dir)"
    if [[ -z "$INSTALL_DIR" ]]; then
        echo "未指定 --install-dir，本机也没有已安装的 auto-route（首次安装必须指定）" >&2
        usage 2
    fi
    echo "未指定 --install-dir，沿用已有安装目录: ${INSTALL_DIR}"
fi
# 路径会写进 unit 的 ExecStart，只允许不需要转义的字符
[[ "$INSTALL_DIR" =~ ^/[A-Za-z0-9._/@+-]+$ ]] \
    || die "--install-dir 必须是绝对路径，只能包含字母、数字和 ._/@+-: $INSTALL_DIR"
INSTALL_DIR="$(realpath -m "$INSTALL_DIR")"
[[ "$INSTALL_DIR" != "/" ]] || die "--install-dir 不能是 /"
UNIT_FILE="${INSTALL_DIR}/${UNIT_NAME}"            # unit 文件本体，和脚本放在一起
ROUTES_PATH="${INSTALL_DIR}/routes.json"

# 当前已注册的 unit 文件所在目录（没注册则为空）
linked_dir() {
    [[ -e "$UNIT_LINK" || -L "$UNIT_LINK" ]] || return 0
    dirname "$(readlink -f "$UNIT_LINK")"
}

[[ $EUID -eq 0 ]] || die "需要 root 权限，请用 sudo 运行"
command -v systemctl >/dev/null || die "未找到 systemctl"

# ── 卸载 ───────────────────────────────────────────────────────────────

if [[ $UNINSTALL -eq 1 ]]; then
    echo "=== 卸载 auto-route (${INSTALL_DIR}) ==="
    current="$(linked_dir)"
    # /etc/systemd/system 表示旧版本直接写在那里的普通 unit 文件，照常卸载
    if [[ -n "$current" && "$current" != "$INSTALL_DIR" && "$current" != "/etc/systemd/system" ]]; then
        die "已注册的服务装在 ${current}，不是 ${INSTALL_DIR}；请用 --install-dir ${current}"
    fi
    systemctl disable --now "$UNIT_NAME" 2>/dev/null || true   # 同时删除 link 生成的符号链接
    rm -f "$UNIT_LINK"
    systemctl daemon-reload
    rm -f "${INSTALL_DIR}/${SCRIPT_NAME}" "$UNIT_FILE"
    rm -rf "${INSTALL_DIR}/__pycache__"
    echo "  服务和脚本已删除。"
    [[ -f "$ROUTES_PATH" ]] && echo "  保留了 ${ROUTES_PATH}，不需要可手动删除。"
    # 记录了 auto-route 加过的路由：重新安装后，从 routes.json 删掉的条目对应的路由仍能被清理
    [[ -f "${INSTALL_DIR}/routes.current.json" ]] && echo "  保留了 ${INSTALL_DIR}/routes.current.json（auto-route 加过的路由记录）。"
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
else
    # 重新生成 unit 时沿用原来的值，避免更新后变回模板默认值（必须在覆盖 unit 文件前读取）
    INTERVAL="$(installed_interval)"
    [[ -n "$INTERVAL" ]] && echo "未指定 --interval，沿用已有安装的值: ${INTERVAL}s"
fi
if [[ -n "$ROUTES" ]]; then
    [[ -f "$ROUTES" ]] || die "路由文件不存在: $ROUTES"
fi

echo "=== 安装 auto-route ==="

echo "[1/4] 安装脚本到 ${INSTALL_DIR} ..."
install -d -m 755 "$INSTALL_DIR"
if [[ "$(realpath "$SRC_DIR")" == "$INSTALL_DIR" ]]; then
    echo "  安装目录就是源码目录，不拷贝脚本"
else
    install -m 755 "${SRC_DIR}/${SCRIPT_NAME}" "${INSTALL_DIR}/${SCRIPT_NAME}"
fi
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
# /etc/systemd/system/ 下已有普通文件（旧版本直接写在那里）或指向其他目录的链接时 link 会失败，先清掉
current="$(linked_dir)"
if [[ -n "$current" && "$current" != "$INSTALL_DIR" ]]; then
    systemctl disable "$UNIT_NAME" >/dev/null 2>&1 || true
    rm -f "$UNIT_LINK"
    if [[ "$current" == "/etc/systemd/system" ]]; then
        echo "  已移除旧版本直接写在 ${UNIT_LINK} 的 unit 文件"
    else
        echo "  已移除旧的 ${UNIT_LINK}（原指向 ${current}）"
        echo "  注意：${current} 下的旧文件没有删除，确认不用后可手动清理"
    fi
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
