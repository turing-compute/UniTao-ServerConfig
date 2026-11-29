#!/usr/bin/env bash
#
# deploy.sh — Deploy WireGuard agent to a target VM.
#
# Steps:
#   1. Copy agent Python files to a temp dir on the VM (one scp)
#   2. Create directory structure, move files + verify syntax,
#      upgrade system packages (one remote script)
#   3. Reboot the VM if the upgrade requires it, wait for it to come back
#   4. Run install.py (wireguard-tools + agent config + systemd unit), restart agent
#
# All ssh/scp calls share one SSH connection (ControlMaster), so with password
# login the SSH password is asked once (again after a reboot). Not under Git Bash /
# MSYS / Cygwin, whose OpenSSH multiplexing is unreliable: there every ssh/scp
# connects on its own (use an SSH key to avoid repeated prompts). When run from a
# terminal, the sudo steps get a tty, so sudo on the VM may prompt for a password
# (passwordless sudo is still needed when not run from a terminal, e.g. CI).
#
# Usage:
#   ./deploy.sh <vm_ip> [ssh_user] [--ssh-key <path>]
#
#   vm_ip     — Target VM IP address (required)
#   ssh_user  — SSH user (default: ubuntu)
#   --ssh-key — Path to SSH private key file (optional, passed to ssh -i)
#
# Example:
#   ./deploy.sh 192.168.1.104
#   ./deploy.sh 192.168.1.104 root
#   ./deploy.sh 192.168.1.104 ubuntu --ssh-key ~/.ssh/host_key
#
# Prerequisites:
#   - Target VM must have Python 3 installed
#   - Don't run this script with sudo: ssh would connect as root and not use your
#     own SSH key. Recommended: ssh-copy-id <ssh_user>@<vm_ip> once.
#
set -euo pipefail

VM_IP="${1:?Usage: $0 <vm_ip> [ssh_user] [--ssh-key <path>]}"
SSH_USER="${2:-ubuntu}"

# Parse --ssh-key from remaining args (skip VM_IP and SSH_USER)
SSH_KEY=""
shift 2 2>/dev/null || true
while [[ $# -gt 0 ]]; do
    case "$1" in
        --ssh-key) SSH_KEY="$2"; shift 2 ;;
        *) shift ;;
    esac
done

if [[ $EUID -eq 0 && -n "${SUDO_USER:-}" ]]; then
    echo "Note: deploy.sh doesn't need sudo. As root, ssh uses root's keys, not ${SUDO_USER}'s." >&2
fi

# Share one SSH connection: authenticate once when the master connection is
# opened, every later ssh/scp reuses it. Disabled on Windows (Git Bash etc.).
CTRL_DIR=""
MUX_OPTS=()
case "$(uname -s)" in
    MINGW*|MSYS*|CYGWIN*) ;;
    *)
        CTRL_DIR="$(mktemp -d /tmp/unitao-ssh.XXXXXX)"
        MUX_OPTS=(-o ControlMaster=auto -o "ControlPath=${CTRL_DIR}/%C" -o ControlPersist=600)
        ;;
esac
SSH_OPTS=(-o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null -o ConnectTimeout=10
          -o LogLevel=ERROR "${MUX_OPTS[@]}")
if [[ -n "$SSH_KEY" ]]; then
    SSH_OPTS+=(-i "$SSH_KEY")
fi
TARGET="${SSH_USER}@${VM_IP}"
# Allocate a tty for sudo steps when run from a terminal, so sudo can prompt.
TTY_OPT=()
[[ -t 0 ]] && TTY_OPT=(-t)

REMOTE_DIR=""
LOCAL_TMP=""
close_master() {
    [[ -n "$CTRL_DIR" ]] || return 0
    ssh "${SSH_OPTS[@]}" -O exit "$TARGET" 2>/dev/null || true
    rm -f "${CTRL_DIR}"/* 2>/dev/null || true
}
# Open the shared connection; without multiplexing, just check that login works.
open_master() {
    if [[ -n "$CTRL_DIR" ]]; then
        ssh "${SSH_OPTS[@]}" -fN "$TARGET"
    else
        ssh "${SSH_OPTS[@]}" "$TARGET" true
    fi
}
cleanup() {
    if [[ -n "$REMOTE_DIR" ]]; then
        ssh "${SSH_OPTS[@]}" "$TARGET" "rm -rf ${REMOTE_DIR}" 2>/dev/null || true
    fi
    close_master
    [[ -n "$CTRL_DIR" ]] && rm -rf "$CTRL_DIR"
    [[ -n "$LOCAL_TMP" ]] && rm -rf "$LOCAL_TMP"
    return 0
}
trap cleanup EXIT

SRC_DIR="$(cd "$(dirname "$0")" && pwd)"
AGENT_DIR="/opt/unitao"
AGENT_PKG_DIR="$AGENT_DIR/domain/wireguard"

FILES=(
    wg_data.py
    wg_agent.py
    wg_config_builder.py
    wg_key_manager.py
    wg_agent_service.py
    install.py
    prep_image_for_commit.py
)

echo "=== WireGuard Agent Deploy ==="
echo "  Target: ${TARGET}"
echo "  Source: ${SRC_DIR}"
echo ""

# ── Step 1: Copy files to VM ───────────────────────────────────────────

echo "[1/4] Copying agent files ..."
if [[ -n "$CTRL_DIR" ]]; then
    echo "  Connecting to ${TARGET} ..."
    open_master
fi
REMOTE_DIR="$(ssh "${SSH_OPTS[@]}" "$TARGET" 'mktemp -d /tmp/unitao-wg-deploy.XXXXXX')"

# Remote setup script, shipped with the agent files so it can run with a tty
# (a heredoc on stdin would rule out ssh -t, and with it a sudo password prompt).
LOCAL_TMP="$(mktemp -d)"
cat > "${LOCAL_TMP}/remote_setup.sh" << 'REMOTE_SETUP'
#!/bin/bash
# remote_setup.sh <upload_dir> <files...> — runs on the VM as root
set -e
UPLOAD_DIR="$1"; shift
PKG_DIR=/opt/unitao/domain/wireguard

echo "[2/4] Setting up directory structure ..."
mkdir -p "$PKG_DIR"
touch /opt/unitao/domain/__init__.py "$PKG_DIR/__init__.py"
for f in "$@"; do
    mv "$UPLOAD_DIR/$f" "$PKG_DIR/$f"
done
echo "  Files moved to $PKG_DIR/"
chmod +x "$PKG_DIR"/*.py

echo "  Verifying Python syntax ..."
rm -rf "$PKG_DIR/__pycache__"
for f in "$@"; do
    if ! python3 -m py_compile "$PKG_DIR/$f" 2>/dev/null; then
        echo "  ERROR: $f has syntax errors" >&2
        python3 -m py_compile "$PKG_DIR/$f" 2>&1
        exit 1
    fi
    echo "    $f OK"
done
echo "  All files OK."

echo ""
echo "[3/4] Upgrading system packages ..."
apt-get update -qq
DEBIAN_FRONTEND=noninteractive apt-get upgrade -y
DEBIAN_FRONTEND=noninteractive apt-get dist-upgrade -y
REMOTE_SETUP

SRC_PATHS=()
for f in "${FILES[@]}"; do
    SRC_PATHS+=("${SRC_DIR}/${f}")
done
scp -q "${SSH_OPTS[@]}" "${SRC_PATHS[@]}" "${LOCAL_TMP}/remote_setup.sh" "${TARGET}:${REMOTE_DIR}/"
for f in "${FILES[@]}"; do
    echo "  ${f} -> ${REMOTE_DIR}/${f}"
done

# ── Steps 2-3: Directory structure, syntax check, system upgrade ──────

echo ""
ssh "${SSH_OPTS[@]}" "${TTY_OPT[@]}" "$TARGET" \
    "sudo bash ${REMOTE_DIR}/remote_setup.sh ${REMOTE_DIR} ${FILES[*]}"

if ssh "${SSH_OPTS[@]}" "$TARGET" '[ -f /var/run/reboot-required ]'; then
    echo "  Reboot required, restarting VM ..."
    ssh "${SSH_OPTS[@]}" "${TTY_OPT[@]}" "$TARGET" 'sudo reboot' || true
    # The reboot kills the shared connection; drop its socket so the next
    # connection becomes a new master instead of falling back to one
    # connection (and password prompt) per command.
    close_master
    REMOTE_DIR=""   # /tmp is cleared by the reboot anyway
    echo "  Waiting for VM to come back ..."
    sleep 10
    back=0
    for i in $(seq 1 30); do
        # Probe the SSH port without authenticating, so waiting doesn't prompt.
        if timeout 3 bash -c "</dev/tcp/${VM_IP}/22" 2>/dev/null; then
            back=1
            break
        fi
        echo "  ... $((i*5))s"
        sleep 5
    done
    [[ $back -eq 1 ]] || { echo "ERROR: VM did not come back after reboot" >&2; exit 1; }
    echo "  VM is back online, reconnecting ..."
    connected=0
    for i in 1 2 3 4 5; do
        if open_master; then
            connected=1
            break
        fi
        sleep 5
    done
    [[ $connected -eq 1 ]] || { echo "ERROR: cannot reconnect to ${TARGET}" >&2; exit 1; }
else
    echo "  No reboot required."
fi

# ── Step 4: Run install.py, restart agent ────────────────────────────

echo ""
echo "[4/4] Running install.py ..."
echo "  (then restarting agent to reload updated Python code)"
ssh "${SSH_OPTS[@]}" "${TTY_OPT[@]}" "$TARGET" \
    "sudo sh -c 'python3 ${AGENT_PKG_DIR}/install.py --network-config ${AGENT_DIR}/wireguard_network.json && systemctl restart wg-agent'"
sleep 3
ssh "${SSH_OPTS[@]}" "$TARGET" "systemctl is-active wg-agent && echo 'wg-agent is active' || echo 'WARN: wg-agent not active'"

echo ""
echo "=== Deploy complete ==="
echo ""
echo "  Agent is running. Verify it published wireguard_network.json:"
echo "    curl -s \$HOST/api/v1/vms/<name>/inventory | python3 -m json.tool"
echo ""
echo "  Next steps:"
echo ""
echo "  Orchestrator: Post updated config via REST API:"
echo "    POST /api/v1/vms/<name>/inventory"
echo '    Body: {"name":"wireguard_network","timestamp":"...","data":{"network":{...}}}'
