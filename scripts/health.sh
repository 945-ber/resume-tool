#!/bin/bash
# resume-tool + qingyan hourly health check
LOG=/var/log/resume-health.log
echo "=== $(date '+%F %T') ===" >> "$LOG"
FAIL=0
if ! systemctl is-active --quiet resume-tool; then
  echo "resume-tool DOWN -> restart" >> "$LOG"
  systemctl restart resume-tool
  FAIL=1
fi
if ! systemctl is-active --quiet nginx; then
  echo "nginx DOWN -> restart" >> "$LOG"
  systemctl restart nginx
  FAIL=1
fi
code=$(curl -s -o /dev/null -w '%{http_code}' --max-time 8 http://127.0.0.1:8000/)
if [ "$code" != "200" ]; then echo "http / => $code (WARN)" >> "$LOG"; FAIL=1; fi
use=$(df -h / | awk 'NR==2{print $5}' | tr -d '%')
mem=$(free -m | awk 'NR==2{print $3"/"$2"MB"}')
load=$(uptime | awk -F'average:' '{print $2}')
echo "disk=/${use}% mem=$mem load=$load" >> "$LOG"
if [ "$use" -gt 85 ]; then echo "DISK HIGH ${use}%" >> "$LOG"; FAIL=1; fi
if ! systemctl is-active --quiet fail2ban; then echo "fail2ban DOWN" >> "$LOG"; FAIL=1; fi
if ! docker ps --format '{{.Names}}' | grep -q '^qingyan-app$'; then
  echo "qingyan container DOWN -> restart" >> "$LOG"
  docker restart qingyan-app >/dev/null 2>&1
  sleep 3
  FAIL=1
fi
q1=$(curl -s -o /dev/null -w '%{http_code}' --max-time 8 http://127.0.0.1:8080/)
if [ "$q1" != "200" ]; then echo "qingyan service => $q1 -> restart" >> "$LOG"; docker restart qingyan-app >/dev/null 2>&1; FAIL=1; fi
q2=$(curl -s -o /dev/null -w '%{http_code}' --max-time 8 -k https://127.0.0.1/qingyan/ -H 'Host: jianlizhizao.cn')
if [ "$q2" != "200" ] && [ "$q2" != "401" ]; then echo "qingyan entry => $q2 (WARN)" >> "$LOG"; FAIL=1; fi
echo "qingyan service=$q1 entry=$q2" >> "$LOG"
echo "result: $([ $FAIL -eq 0 ] && echo OK || echo NEED_ATTENTION)" >> "$LOG"
