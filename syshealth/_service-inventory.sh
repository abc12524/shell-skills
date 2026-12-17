#!/bin/bash
# 盘点主机上「激活了哪些 service」——把四类状态分开列，不要只丢一坨 list-units。
# 用法: bash service-inventory.sh
#       ssh <host> 'bash -s' < service-inventory.sh

run=$(systemctl list-units --type=service --state=running --no-pager --plain --no-legend | awk '{print $1}' | sort -u)
en=$(systemctl list-unit-files --type=service --state=enabled --no-pager --plain --no-legend | awk '{print $1}' | sort -u)

echo "=== (1) 正在运行 running ==="
echo "$run"
echo
echo "=== (2) 开机自启 enabled ==="
echo "$en"
echo
echo "=== (3) active 但未 enable（手动/依赖拉起）==="
comm -23 <(echo "$run") <(echo "$en")
echo
echo "=== (4) enabled 但当前未 running（含 oneshot 已完成，非故障）==="
comm -13 <(echo "$run") <(echo "$en")
echo
echo "=== (5) oneshot 已执行完 active(exited) 数量 ==="
systemctl list-units --type=service --state=exited --no-pager --plain --no-legend | wc -l
echo "    （防火墙/nftables/iptables-restore/apparmor/cloud-init 在此列属正常）"
echo
echo "=== (6) 用户级服务（需 linger；漏掉这层会漏报）==="
XDG_RUNTIME_DIR=/run/user/0 systemctl --user list-units --type=service --state=running --no-pager --plain --no-legend 2>/dev/null || echo "(无 user manager 或未设 XDG_RUNTIME_DIR)"
loginctl show-user root 2>/dev/null | grep -i linger
echo
echo "=== (7) 自建单元 /etc/systemd/system/*.service ==="
for f in /etc/systemd/system/*.service; do
  [ -e "$f" ] || continue
  u=$(basename "$f")
  printf "%-26s active=%-10s enabled=%-10s %s\n" "$u" "$(systemctl is-active "$u" 2>&1)" "$(systemctl is-enabled "$u" 2>&1)" "$(grep -m1 '^ExecStart=' "$f" 2>/dev/null | cut -c1-90)"
done
echo
echo "=== (8) failed ==="
systemctl --failed --no-pager --plain --no-legend
echo
echo "=== (9) 定时任务 ==="
crontab -l 2>/dev/null | grep -vE '^#|^$'
ls /etc/cron.d/ 2>/dev/null
systemctl list-timers --all --no-pager --plain --no-legend | awk '{print $NF, $(NF-1)}' | head -12
echo
echo "=== (10) 对外监听面 ==="
ss -tlnp 2>/dev/null | tail -n +2 | awk '{print $4, $6}' | sort -u
