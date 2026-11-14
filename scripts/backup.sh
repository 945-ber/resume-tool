#!/bin/bash
# resume-tool 每日自动备份：data + backend + frontend（排除 venv），保留 7 份
TS=$(date +%Y%m%d-%H%M%S)
BK=/opt/backups
mkdir -p "$BK"
tar -czf "$BK/resume-$TS.tar.gz" -C /opt/resume-tool \
  --exclude=venv --exclude=__pycache__ --exclude='*.pyc' \
  data backend frontend 2>/dev/null
ls -1t "$BK"/resume-*.tar.gz 2>/dev/null | tail -n +8 | xargs -r rm -f
echo "$(date '+%F %T') backup ok: $BK/resume-$TS.tar.gz ($(du -h "$BK"/resume-$TS.tar.gz 2>/dev/null | cut -f1))" >> /var/log/resume-backup.log
