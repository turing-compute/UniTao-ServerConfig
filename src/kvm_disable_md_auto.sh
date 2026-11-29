#!/bin/bash
#
# kvm_disable_md_auto.sh — 禁止主机自动组装 md RAID，避免占用直通给 VM 的磁盘。
#
# 来宾（例如 NAS 系统）会在直通盘上建 md RAID / LVM。盘回到主机视野时（VM 停止、主机重启、
# 插拔 USB 盘），udev 的 mdadm 规则会自动组装这些阵列、LVM 再自动激活上面的卷，
# 磁盘因此被主机占用（kvm_device 判为不可挂），主机和来宾同时写还会损坏数据。
#
# 步骤:
#   1. 找出正在被主机使用的阵列（树中有挂载点/swap、上面的 LV 已打开、或有进程打开），
#      在 mdadm.conf 中为它们补上 ARRAY 行，保证主机自己的阵列开机照常组装。
#   2. mdadm.conf 设为 AUTO -all：没有 ARRAY 行的阵列不再自动组装。
#      配置有变化时备份原文件并 update-initramfs -u（initramfs 阶段也会组装）。
#   3. 停止当前已组装、但主机没在用、mdadm.conf 也没列出的阵列（先 vgchange -an 其上的 VG），
#      释放磁盘。设备忙时内核会拒绝，此时只记警告、不强制。
#
# mdadm.conf 中已有 ARRAY 行的阵列一律不动。重复运行是安全的。
#
# 用法:
#   sudo ./kvm_disable_md_auto.sh
#
set -euo pipefail

[[ $EUID -eq 0 ]] || { echo "ERROR: 需要 root 权限" >&2; exit 1; }

if ! command -v mdadm >/dev/null 2>&1; then
    echo "md RAID: 未安装 mdadm，不会自动组装阵列，跳过"
    exit 0
fi

CONF=/etc/mdadm/mdadm.conf
[[ -f /etc/mdadm.conf && ! -f "$CONF" ]] && CONF=/etc/mdadm.conf

# mdadm.conf 中已列出的阵列 UUID
listed_uuids() {
    [[ -f "$CONF" ]] || return 0
    grep -E '^ARRAY' "$CONF" | grep -oiE 'uuid=[0-9a-f:]+' | cut -d= -f2 | tr 'A-F' 'a-f' || true
}

md_uuid() { mdadm --detail --export "$1" 2>/dev/null | sed -n 's/^MD_UUID=//p' | tr 'A-F' 'a-f'; }

# 阵列上的 LVM 卷组（不是 PV 则为空）。没装 LVM 时为空。
md_vgs() {
    command -v pvs >/dev/null 2>&1 || return 0
    pvs --noheadings -o vg_name "$1" 2>/dev/null | tr -d ' ' | grep . | sort -u || true
}

# 主机是否在用该阵列：树中有挂载点或 swap、其上 VG 中有已打开的 LV、或有进程直接打开它。
# 查询失败时按"在用"处理：宁可多保留一个阵列，也不要停掉主机正在用的。
md_in_use() {
    local dev="$1" vg attrs
    if ! lsblk -nro MOUNTPOINT "$dev" >/dev/null 2>&1; then
        echo "WARN: lsblk 查询 $dev 失败，按主机在用处理" >&2
        return 0
    fi
    if lsblk -nro MOUNTPOINT "$dev" | grep -q .; then
        return 0
    fi
    for vg in $(md_vgs "$dev"); do
        if ! attrs="$(lvs --noheadings -o lv_attr "$vg" 2>/dev/null)"; then
            echo "WARN: lvs 查询卷组 $vg 失败，按主机在用处理" >&2
            return 0
        fi
        # lv_attr 第 6 位为 o 表示已打开
        if tr -d ' ' <<< "$attrs" | cut -c6 | grep -q o; then
            return 0
        fi
    done
    if command -v fuser >/dev/null 2>&1 && fuser -s "$dev" 2>/dev/null; then
        return 0
    fi
    return 1
}

ACTIVE=()
for path in /sys/block/md*; do
    [[ -e "$path/md" ]] || continue
    ACTIVE+=("/dev/$(basename "$path")")
done

LISTED="$(listed_uuids)"
KEEP_LINES=()   # 需要补 ARRAY 行的、主机在用的阵列
STOP=()         # 主机没在用、也没列出的阵列
for dev in "${ACTIVE[@]}"; do
    uuid="$(md_uuid "$dev")"
    [[ -n "$uuid" ]] || continue
    if grep -qx "$uuid" <<< "$LISTED"; then
        echo "md RAID: $dev (UUID $uuid) 已在 $CONF 中列出，保留"
    elif md_in_use "$dev"; then
        echo "md RAID: $dev (UUID $uuid) 正被主机使用，加入 $CONF 以保证开机照常组装"
        KEEP_LINES+=("$(mdadm --detail --brief "$dev")")
    else
        STOP+=("$dev")
    fi
done

# ── 更新 mdadm.conf ───────────────────────────────────────────────────

changed=0
current_auto="$( [[ -f "$CONF" ]] && grep -E '^AUTO' "$CONF" || true )"
if [[ "$current_auto" != "AUTO -all" || ${#KEEP_LINES[@]} -gt 0 ]]; then
    mkdir -p "$(dirname "$CONF")"
    if [[ -f "$CONF" ]]; then
        backup="${CONF}.unitao-$(date +%Y%m%d%H%M%S).bak"
        n=1
        while [[ -e "$backup" ]]; do   # 同一秒内重复运行时不覆盖之前的备份
            backup="${CONF}.unitao-$(date +%Y%m%d%H%M%S)-${n}.bak"
            n=$((n + 1))
        done
        cp -p "$CONF" "$backup"
        echo "md RAID: 已备份 $CONF -> $backup"
    fi
    touch "$CONF"
    if grep -qE '^AUTO' "$CONF"; then
        sed -i 's/^AUTO.*/AUTO -all/' "$CONF"
    else
        printf '\n# UniTao: 不自动组装未列出的阵列，避免占用直通给 VM 的磁盘\nAUTO -all\n' >> "$CONF"
    fi
    for line in "${KEEP_LINES[@]}"; do
        printf '# UniTao: 主机正在使用的阵列\n%s\n' "$line" >> "$CONF"
    done
    changed=1
    echo "md RAID: $CONF 已设为 AUTO -all"
else
    echo "md RAID: $CONF 已是 AUTO -all"
fi

if [[ $changed -eq 1 ]]; then
    if command -v update-initramfs >/dev/null 2>&1; then
        echo "md RAID: 更新 initramfs ..."
        update-initramfs -u
    elif command -v dracut >/dev/null 2>&1; then
        echo "md RAID: 更新 initramfs (dracut) ..."
        dracut -f
    else
        echo "WARN: 未找到 update-initramfs/dracut，请手动更新 initramfs，否则开机早期仍可能组装阵列" >&2
    fi
fi

# ── 停止主机没在用的阵列 ──────────────────────────────────────────────

for dev in "${STOP[@]}"; do
    echo "md RAID: $dev 未被主机使用、也未在 $CONF 中列出，停止以释放磁盘"
    ok=1
    for vg in $(md_vgs "$dev"); do
        if ! vgchange -an "$vg" >/dev/null 2>&1; then
            echo "WARN: vgchange -an $vg 失败（LV 可能正在使用），跳过 $dev" >&2
            ok=0
        fi
    done
    [[ $ok -eq 1 ]] || continue
    if mdadm --stop "$dev" >/dev/null 2>&1; then
        echo "md RAID: 已停止 $dev"
    else
        echo "WARN: mdadm --stop $dev 失败（设备可能正忙），跳过" >&2
    fi
done

if grep -qE '^ARRAY' "$CONF"; then
    echo "md RAID: $CONF 中列出的阵列仍会自动组装："
    grep -E '^ARRAY' "$CONF" | sed 's/^/    /'
    echo "  如果其中有来宾在直通盘上建的阵列，请删掉对应行并 update-initramfs -u"
fi
echo "OK: md RAID 自动组装已禁用"
