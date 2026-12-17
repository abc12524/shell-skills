#!/bin/bash
# 跨主机统一健康采集（只读）。用法：
#   本机: bash health.sh
#   远程: ssh -o ConnectTimeout=5 <host> 'bash -s' < health.sh
# 输出字段固定，便于多机并排比较。

echo "===== HOST: $(hostname) ====="
echo "[时间] $(date '+%F %T %Z')"
echo "[系统] $(. /etc/os-release 2>/dev/null; echo "$PRETTY_NAME") / 内核 $(uname -r) / $(uname -m)"
echo "[CPU] $(grep -m1 'model name' /proc/cpuinfo | cut -d: -f2- | sed 's/^ //') | 核心 $(nproc)"
echo "[运行] $(uptime | sed 's/^ *//')"
echo "[负载] $(cat /proc/loadavg)"
echo "--- 内存 ---"
free -h
grep -E 'MemTotal|MemAvailable|Cached|SwapTotal' /proc/meminfo
echo "--- 磁盘 ---"
df -hT -x tmpfs -x devtmpfs -x squashfs -x overlay 2>/dev/null
echo "[inode /] $(df -i / | tail -1)"
echo "--- 网卡 ---"
ip -br addr
echo "--- 监听端口 ---"
ss -tlnp 2>/dev/null | tail -n +2 | awk '{print $1, $4, $6}' | sort -u
echo "--- 进程 top5 (CPU) ---"
ps -eo pcpu,pmem,rss,comm --sort=-pcpu | head -6
echo "--- 进程 top5 (RSS) ---"
ps -eo pcpu,pmem,rss,comm --sort=-rss | head -6
echo "--- 温度 ---"
# 无 lm-sensors 时退回 sysfs，别只依赖 sensors
(for z in /sys/class/thermal/thermal_zone*/temp; do [ -r "$z" ] && echo "$(cat $(dirname $z)/type): $(( $(cat $z) / 1000 ))C"; done) 2>/dev/null | head -8
sensors 2>/dev/null | grep -E 'Package id|Core 0|Tctl|Composite' | head -6
echo "--- swap ---"
swapon --show 2>/dev/null || echo "(无 swap)"
echo "--- failed units ---"
systemctl --failed --no-pager --plain 2>/dev/null | head -8
echo "[服务] $(systemctl is-active sshd ssh docker zerotier-one 2>/dev/null | tr '\n' ' ')"
echo "--- docker ---"
docker ps --format '{{.Names}}|{{.Status}}' 2>/dev/null || echo "(无 docker)"
echo "--- dmesg err/warn (尾8) ---"
dmesg --level=err,warn -T 2>/dev/null | tail -8
echo "[僵尸] $(ps -eo stat,pid,comm | awk '$1 ~ /^Z/' | wc -l) 个"
echo "[已建立连接] $(ss -tn state established 2>/dev/null | wc -l)"
echo "===== END $(hostname) ====="
