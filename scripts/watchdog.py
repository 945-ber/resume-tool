#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""简历智造 · 服务器安全与可用性巡检（每 5 分钟由 systemd timer 触发）

发现异常 → 立刻发邮件到 ALERT_TO，说明「出了什么问题 / 属于几级威胁 / 建议动作」。
凭据只从 /etc/resume-alert.env 读取，绝不写进代码。
连续两次巡检同一项正常，可执行 `python3 watchdog.py --update-baseline` 重置基线
（例如你刚部署了新版本、文件哈希变化属正常时）。
"""
import hashlib
import json
import os
import re
import shutil
import smtplib
import socket
import ssl
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from email.header import Header
from email.mime.text import MIMEText
from email.utils import formataddr
from pathlib import Path

# ---------------- 配置 ----------------
STATE_DIR = Path("/var/lib/resume-watchdog")
STATE_FILE = STATE_DIR / "state.json"
LOG_FILE = Path("/var/log/resume-alert.log")
ENV_FILE = Path("/etc/resume-alert.env")

APP_FILES = [
    "/opt/resume-tool/frontend/index.html",
    "/opt/resume-tool/backend/main.py",
    "/opt/resume-tool/backend/storage.py",
]
NGINX_CONF = "/etc/nginx/sites-enabled/"          # 目录：内部所有文件都纳入哈希
SERVICE = "resume-tool"
DB_PATH = "/opt/resume-tool/data/resume_tool.db"
APP_LOCAL = "http://127.0.0.1:8000/"
NGINX_LOCAL = "http://127.0.0.1/"
ALLOWED_PORTS = {22, 80, 443, 8000}
PUBLIC_EXTRA_PORTS = {8080: "清言容器（qingyan-app，独立项目）"}   # 已知但属于额外暴露面：只提醒不误报
DEDUP_MINUTES = 30
TZ_OFFSET_HOURS = 8                                # 服务器为 UTC，按北京时间判断每日摘要

LEVEL_LABEL = {
    "P0": "P0 紧急",
    "P1": "P1 严重",
    "P2": "P2 警告",
}


def now_cn():
    """服务器时区是 Asia/Shanghai，日志时间戳也是本地时间；统一用本地 naive 时间比较"""
    return datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(hours=TZ_OFFSET_HOURS)


def load_env():
    cfg = {}
    if ENV_FILE.exists():
        for line in ENV_FILE.read_text(encoding="utf-8", errors="ignore").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            cfg[k.strip()] = v.strip().strip('"').strip("'")
    return cfg


def load_state():
    try:
        return json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except Exception:
        return {}


def save_state(st):
    try:
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        STATE_FILE.write_text(json.dumps(st, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception as exc:
        log("state save failed: %s" % exc)


def log(msg):
    try:
        LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
        line = "[%s] %s\n" % (now_cn().strftime("%Y-%m-%d %H:%M:%S"), msg)
        with open(LOG_FILE, "a", encoding="utf-8") as fh:
            fh.write(line)
    except Exception:
        pass
    print(msg)


def sh(cmd, timeout=15):
    try:
        p = subprocess.run(cmd, shell=True, capture_output=True, text=True, timeout=timeout)
        return p.returncode, (p.stdout or "") + (p.stderr or "")
    except Exception as exc:
        return 127, str(exc)


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None

def http_code(url, timeout=8):
    opener = urllib.request.build_opener(NoRedirect)
    try:
        with opener.open(url, timeout=timeout) as resp:
            return resp.status
    except urllib.error.HTTPError as exc:
        return exc.code
    except Exception:
        return None

# ---------------- 巡检项 ----------------
def find(check, level, title, detail, action):
    return {"id": check, "level": level, "title": title, "detail": detail, "action": action}


def check_files(st):
    out = []
    base = st.get("files", {})
    current = {}
    for path in APP_FILES:
        p = Path(path)
        if not p.exists():
            out.append(find("file_missing", "P0", "关键文件丢失",
                            "%s 不存在，服务随时可能无法启动" % path,
                            "立刻 SSH 登服务器确认，必要时从 .bak- 备份恢复并重启"))
            continue
        current[path] = sha256_file(path)
    for conf in sorted(Path(NGINX_CONF).glob("*")):
        if conf.is_file():
            current[str(conf)] = sha256_file(conf)
    for path, digest in current.items():
        old = base.get(path)
        if old and old != digest:
            out.append(find("file_changed:" + path, "P0", "文件内容被改动",
                            "%s 的 SHA256 与基线不一致（旧 %s… → 新 %s…）" % (path, old[:12], digest[:12]),
                            "若不是你自己刚部署：视为已被植入后门/暗链，先断公网再排查"))
    st["files"] = current
    return out


def check_service():
    rc, txt = sh("systemctl is-active %s" % SERVICE)
    if "active" not in txt:
        rc2, txt2 = sh("systemctl status %s --no-pager -n 12" % SERVICE)
        return [find("service_down", "P0", "后端服务没在运行",
                     "systemctl is-active 返回：%s；最近日志：\n%s" % (txt.strip(), txt2[-600:]),
                     "先 systemctl restart resume-tool；起不来就看日志，必要时断公网入口")]
    out = []
    rc, txt = sh("systemctl show %s -p NRestarts" % SERVICE)
    m = re.search(r"NRestarts=(\d+)", txt)
    if m and int(m.group(1)) >= 5:
        out.append(find("service_restart_loop", "P1", "服务反复重启",
                        "累计重启 %s 次，说明启动就崩或被人打崩" % m.group(1),
                        "看 journalctl -u resume-tool -n 50 找崩溃原因"))
    return out


def check_http():
    out = []
    code = http_code(APP_LOCAL)
    if code != 200:
        out.append(find("app_http", "P1", "站点后端不可访问",
                        "http://127.0.0.1:8000/ 返回 %s（应为 200）" % code,
                        "先看服务状态与磁盘是否写满"))
    code2 = http_code(NGINX_LOCAL)
    # 80 端口现在配置为 301 跳转到 HTTPS，301 是预期行为；同时探测 443
    if code2 not in (200, 301):
        out.append(find("nginx_http", "P1", "nginx 入口不可访问",
                        "http://127.0.0.1/ 返回 %s（应为 200 或 301）" % code2,
                        "检查 nginx -t 与 systemctl status nginx"))
    # 额外探测 443 HTTPS 入口
    import urllib.request, ssl
    ctx = ssl.create_default_context(); ctx.check_hostname=False; ctx.verify_mode=ssl.CERT_NONE
    try:
        r = urllib.request.urlopen("https://127.0.0.1/", timeout=6, context=ctx)
        https_code = r.status
    except Exception as e:
        https_code = "ERR:%s" % str(e)[:60]
    if https_code != 200:
        out.append(find("nginx_https", "P1", "nginx HTTPS 入口不可访问",
                        "https://127.0.0.1/ 返回 %s（应为 200）" % https_code,
                        "检查证书与 nginx -t"))
    return out


def check_ports():
    rc, txt = sh("ss -lntp 2>/dev/null || netstat -lntp 2>/dev/null")
    ports = {}
    for line in txt.splitlines()[1:]:
        parts = line.split()
        if len(parts) < 4:
            continue
        local = parts[3]
        if ":" not in local:
            continue
        addr, port = local.rsplit(":", 1)
        # 只统计真正对外暴露的监听：0.0.0.0、[::] 或具体公网地址；127.x 回环不算
        if addr.startswith("127.") or addr == "::1":
            continue
        if port.isdigit():
            ports[int(port)] = parts[-1] if len(parts) > 5 else ""
    out = []
    unknown = sorted(set(ports) - ALLOWED_PORTS - set(PUBLIC_EXTRA_PORTS))
    if unknown:
        detail = "; ".join("%d(%s)" % (p, ports.get(p, "")[:80]) for p in unknown)
        out.append(find("unknown_port", "P1", "出现计划外的公网监听端口",
                        "端口 %s 对外开放，计划内只有 22/80/443/8000。来源：%s" % (unknown, detail[:400]),
                        "确认是不是你自己装的程序；不是就视为沦陷信号，先关端口/断公网"))
    for p, desc in PUBLIC_EXTRA_PORTS.items():
        if p in ports:
            out.append(find("extra_port:%d" % p, "P2", "存在额外的公网服务：%d" % p,
                            "%s 正在对外监听，属于本网站之外的暴露面" % desc,
                            "如果不对外使用：删掉 docker 的端口映射或改成 127.0.0.1 绑定；要用就至少加一道访问控制"))
    return out


def check_disk_mem():
    out = []
    total, used, free = shutil.disk_usage("/")
    pct = used * 100.0 / total
    if pct >= 90:
        out.append(find("disk", "P1", "磁盘快满了（%.1f%%）" % pct,
                        "已用 %.1fG / %.1fG，剩余 %.1fG" % (used / 1e9, total / 1e9, free / 1e9),
                        "清理 /var/log 与 data/exports 旧文件；满了会导致写入失败、数据库损坏"))
    elif pct >= 80:
        out.append(find("disk", "P2", "磁盘使用率偏高（%.1f%%）" % pct,
                        "剩余 %.1fG" % (free / 1e9), "找时间清理，别等到 90%"))
    try:
        mem = {}
        for line in Path("/proc/meminfo").read_text().splitlines():
            k, v = line.split(":", 1)
            mem[k] = int(v.strip().split()[0])
        avail_pct = mem["MemAvailable"] * 100.0 / mem["MemTotal"]
        if avail_pct < 10:
            out.append(find("mem", "P1", "可用内存不足（剩 %.0f%%）" % avail_pct,
                            "MemAvailable %.0fMB / 总 %.0fMB" % (mem["MemAvailable"] / 1024, mem["MemTotal"] / 1024),
                            "看是否有异常进程吃内存（ps aux --sort=-%mem | head）"))
    except Exception:
        pass
    return out


def check_db(st):
    out = []
    p = Path(DB_PATH)
    if not p.exists():
        return [find("db_missing", "P0", "数据库文件不见了",
                     "%s 不存在：所有用户与简历数据不可用" % DB_PATH,
                     "立刻停服务并从备份恢复，别让程序继续写空库")]
    size = p.stat().st_size
    prev = st.get("db_size_max", 0)
    if prev and size < prev * 0.9:
        out.append(find("db_shrink", "P1", "数据库异常变小",
                        "当前 %.1fKB，历史最大 %.1fKB，缩小超过 10%%（可能是被删库/损坏）" % (size / 1024, prev / 1024),
                        "立刻停服务、备份当前文件，再从最近备份恢复"))
    st["db_size_max"] = max(prev, size)
    return out


def check_ssh_bruteforce():
    out = []
    cutoff = now_cn() - timedelta(minutes=10)
    fails = 0
    per_ip = {}
    for path in ("/var/log/auth.log", "/var/log/auth.log.1"):
        p = Path(path)
        if not p.exists():
            continue
        try:
            text = p.read_text(encoding="utf-8", errors="ignore")
        except Exception:
            continue
        for line in text.splitlines():
            if "Failed password" not in line and "Invalid user" not in line:
                continue
            m = re.search(r"^(\w{3}\s+\d+\s+\d+:\d+:\d+)", line)
            if not m:
                continue
            try:
                ts = datetime.strptime("%d %s" % (now_cn().year, m.group(1)), "%Y %b %d %H:%M:%S")
            except Exception:
                continue
            if ts < cutoff:
                continue
            fails += 1
            ipm = re.search(r"from\s+([0-9a-fA-F:.]+)\s+port", line)
            if ipm:
                per_ip[ipm.group(1)] = per_ip.get(ipm.group(1), 0) + 1
    worst = sorted(per_ip.items(), key=lambda kv: -kv[1])[:3]
    targeted = [kv for kv in per_ip.items() if kv[1] >= 3]
    if targeted:
        out.append(find("ssh_bruteforce_targeted", "P1", "有 IP 在针对性爆破 SSH",
                        "最近 10 分钟单 IP 失败次数：%s" % (worst,),
                        "fail2ban 应已封禁；确认 'fail2ban-client status sshd' 的 Banned IP list"))
    elif fails > 20:
        out.append(find("ssh_bruteforce_scan", "P2", "SSH 正在被扫段试探（非针对性）",
                        "最近 10 分钟失败 %d 次，来自 %d 个不同 IP，单 IP 未超过 3 次" % (fails, len(per_ip)),
                        "属于互联网背景噪声，fail2ban 已在拦；不用处理，知悉即可"))
    elif fails > 5:
        out.append(find("ssh_bruteforce", "P2", "SSH 出现异常登录失败",
                        "最近 10 分钟失败 %d 次（正常应为 0-1 次）" % fails,
                        "留意来源 IP：grep 'Failed password' /var/log/auth.log | tail"))
    return out


def check_root_login(st):
    p = Path("/var/log/auth.log")
    if not p.exists():
        return []
    known = set(st.get("root_ips", []))
    first_run = "root_ips" not in st
    out = []
    cutoff = now_cn() - timedelta(minutes=15)
    ips = []
    try:
        text = p.read_text(encoding="utf-8", errors="ignore")
    except Exception:
        return []
    for line in text.splitlines():
        if "Accepted" not in line or "for root" not in line:
            continue
        m = re.search(r"^(\w{3}\s+\d+\s+\d+:\d+:\d+)", line)
        ip = re.search(r"from\s+([0-9a-fA-F:.]+)\s+port", line)
        if not (m and ip):
            continue
        try:
            ts = datetime.strptime("%d %s" % (now_cn().year, m.group(1)), "%Y %b %d %H:%M:%S")
        except Exception:
            continue
        if ts >= cutoff:
            ips.append(ip.group(1))
    if ips:
        new_ips = [ip for ip in ips if ip not in known]
        if new_ips and not first_run:
            out.append(find("root_login_new_ip", "P0", "有陌生 IP 用 root 登录成功",
                            "最近 15 分钟来自 %s 的 root 登录；已知 IP：%s" % (new_ips, known or "无记录"),
                            "若不是你本人：视为已被人拿到最高权限，立刻断公网、改密码、查后门"))
        known |= set(ips)
    st["root_ips"] = sorted(known)
    return out


def check_fail2ban(st):
    rc, txt = sh("fail2ban-client status sshd")
    if rc != 0:
        return [find("fail2ban_missing", "P2", "fail2ban 未正常工作",
                     "fail2ban-client status sshd 失败：%s" % txt.strip()[:200],
                     "systemctl status fail2ban；没跑就没自动封 IP 能力")]
    m = re.search(r"Currently banned:\s*(\d+)", txt)
    banned = int(m.group(1)) if m else 0
    # 解析被封 IP 列表
    ip_match = re.search(r"Banned IP list:\s*(.*)", txt)
    current_ips = set()
    if ip_match:
        current_ips = set(x.strip() for x in ip_match.group(1).split() if x.strip())
    # 去重：只在被封 IP 集合变化时报警
    prev_ips = set(st.get("f2b_ips", []))
    out = []
    if banned >= 5:
        out.append(find("fail2ban_burst", "P0", "短时间大量 IP 被封禁",
                     "fail2ban 当前封禁 %d 个 IP，说明有人在批量爆破" % banned,
                     "先确认不是你自己的误操作；持续增加就考虑断公网入口"))
    new_ips = current_ips - prev_ips
    if new_ips and banned < 5:
        out.append(find("fail2ban_some", "P2", "有新 IP 被 fail2ban 封禁",
                     "新封禁 %d 个 IP：%s（已自动拦截，无需处理）" % (len(new_ips), ", ".join(sorted(new_ips))),
                     "这是 SSH 扫号机器人，公网常态，知悉即可"))
    # 无论是否报警，都更新状态
    st["f2b_ips"] = sorted(current_ips)
    return out


def check_cert():
    try:
        ctx = ssl.create_default_context()
        with socket.create_connection(("127.0.0.1", 443), timeout=6) as sock:
            with ctx.wrap_socket(sock, server_hostname="jianlizhizao.cn") as ssock:
                cert = ssock.getpeercert()
        exp = datetime.strptime(cert["notAfter"], "%b %d %H:%M:%S %Y %Z")
        days = (exp - datetime.now(timezone.utc).replace(tzinfo=None)).days
        if days < 30:
            return [find("cert", "P2", "HTTPS 证书 %d 天后到期" % days,
                         "到期时间 %s" % exp.strftime("%Y-%m-%d"),
                         "提前续期：certbot renew，别等浏览器开始报红")]
    except Exception:
        pass
    return []


def collect(st):
    checks = [check_service, check_http, check_ports, check_disk_mem,
              check_ssh_bruteforce, check_cert]
    findings = []
    for fn in checks:
        try:
            findings.extend(fn() or [])
        except Exception as exc:
            findings.append(find("monitor_error:" + fn.__name__, "P2", "监控项自身出错",
                                 "%s 执行失败：%s" % (fn.__name__, exc), "检查脚本与权限"))
    for fn, args in ((check_files, (st,)), (check_db, (st,)), (check_root_login, (st,)), (check_fail2ban, (st,))):
        try:
            findings.extend(fn(*args) or [])
        except Exception as exc:
            findings.append(find("monitor_error:" + fn.__name__, "P2", "监控项自身出错",
                                 "%s 执行失败：%s" % (fn.__name__, exc), "检查脚本与权限"))
    return findings


def should_send(st, item, now_ts):
    sent = st.setdefault("sent", {})
    last = sent.get(item["id"], 0)
    return now_ts - last >= DEDUP_MINUTES * 60


def mark_sent(st, items, now_ts):
    sent = st.setdefault("sent", {})
    for it in items:
        sent[it["id"]] = now_ts


def status_lines():
    code_app = http_code(APP_LOCAL)
    code_ng = http_code(NGINX_LOCAL)
    rc, txt = sh("systemctl is-active %s" % SERVICE)
    total, used, free = shutil.disk_usage("/")
    mem_txt = ""
    try:
        mem = {}
        for line in Path("/proc/meminfo").read_text().splitlines():
            k, v = line.split(":", 1)
            mem[k] = int(v.strip().split()[0])
        mem_txt = "可用内存 %.0fMB / %.0fMB" % (mem["MemAvailable"] / 1024, mem["MemTotal"] / 1024)
    except Exception:
        mem_txt = "内存读取失败"
    db = Path(DB_PATH)
    db_txt = "%.1fKB" % (db.stat().st_size / 1024) if db.exists() else "缺失"
    return [
        ("后端服务", txt.strip() or "未知"),
        ("应用 8000", str(code_app)),
        ("nginx 80", str(code_ng)),
        ("磁盘", "%.1f%%（剩 %.1fG）" % (used * 100 / total, free / 1e9)),
        ("内存", mem_txt),
        ("数据库", db_txt),
    ]


def expect_so_far() -> int:
    """按每 5 分钟一次的节奏，算到今天此刻应完成的巡检次数（09:00 发日报时约 108 次）"""
    cn = now_cn()
    return max(1, int(round(12 * (cn.hour + cn.minute / 60.0))))


def build_mail(findings, digest=False):
    t = now_cn().strftime("%Y-%m-%d %H:%M")
    order = {"P0": 0, "P1": 1, "P2": 2}
    findings = sorted(findings, key=lambda f: order.get(f["level"], 3))
    if digest:
        subject = "[简历智造] %s 每日巡检报告（一切正常则仅此一封）" % now_cn().strftime("%Y-%m-%d")
    elif findings:
        order = {"P0": 0, "P1": 1, "P2": 2}
        worst = sorted(findings, key=lambda f: order.get(f["level"], 3))[0]
        subject = "[简历智造][%s] %s" % (LEVEL_LABEL[worst["level"]], worst["title"])
    else:
        subject = "[简历智造] %s 巡检正常" % t

    rows = []
    for f in findings:
        lv = LEVEL_LABEL.get(f["level"], f["level"])
        color = "#c62828" if f["level"] == "P0" else ("#ef6c00" if f["level"] == "P1" else "#1565c0")
        detail = f["detail"].replace("\n", "<br>")
        rows.append(
            "<tr><td style='padding:8px 10px;border-bottom:1px solid #eee;white-space:nowrap'>"
            "<b style='color:" + color + "'>" + lv + "</b></td>"
            "<td style='padding:8px 10px;border-bottom:1px solid #eee'><b>" + f["title"] + "</b><br>" + detail + "<br>"
            "<span style='color:#666'>建议：" + f["action"] + "</span></td></tr>")
    body = ["<div style='font-family:-apple-system,Segoe UI,Microsoft YaHei,sans-serif;max-width:720px'>",
            "<h2 style='margin:0 0 4px'>简历智造 · 服务器巡检</h2>",
            "<div style='color:#666;margin-bottom:14px'>" + t + "（北京时间）｜jianlizhizao.cn｜101.200.224.119</div>"]
    if findings:
        body.append("<div style='background:#fff3e0;border-left:4px solid #ef6c00;padding:10px 14px;margin-bottom:14px'>"
                    "本次发现 <b>" + str(len(findings)) + "</b> 项异常。P0 建议立刻判断是否断掉公网入口（关机或安全组封 80/22）。</div>")
        body.append("<table style='border-collapse:collapse;width:100%;font-size:14px'>" + "".join(rows) + "</table>")
    else:
        body.append("<div style='background:#e8f5e9;border-left:4px solid #2e7d32;padding:10px 14px;margin-bottom:14px'>"
                    "本次巡检全部正常，无需处理。</div>")
    if digest:
        hb = {}
        try:
            hb = json.loads(HB_FILE.read_text(encoding="utf-8"))
        except Exception:
            hb = {}
        sc = hb.get("scripts") or {}
        cf = hb.get("config") or {}
        body.append("<div style='background:#f5f7fa;border-left:4px solid #1565c0;padding:10px 14px;"
                    "margin-bottom:14px;font-size:13px;line-height:1.8'>"
                    + "<b>防篡改指纹</b>（与仓库基线核对，对不上说明脚本或配置被动过）<br>"
                    + "watchdog.py：" + str(sc.get("watchdog.py", "?"))
                    + "　health.sh：" + str(sc.get("health.sh", "?")) + "<br>"
                    + "crontab：" + str(cf.get("crontab", "?"))
                    + "　systemd timer：" + str(cf.get("timer", "?")) + "<br>"
                    + "今日巡检次数：" + str(hb.get("runs_today", "?")) + " 次"
                    + "（截至 " + now_cn().strftime("%H:%M") + "，按每 5 分钟一次应约 " + str(expect_so_far()) + " 次；全天约 288 次）<br>"
                    + "上次异常：" + (hb.get("last_alert") or "无") + "<br>"
                    + "外部心跳：https://jianlizhizao.cn/heartbeat.json</div>")
    body.append("<h3 style='margin:18px 0 6px;font-size:15px'>当前状态</h3>")
    body.append("<table style='border-collapse:collapse;width:100%;font-size:13px'>")
    for k, v in status_lines():
        body.append("<tr><td style='padding:5px 10px;color:#555;width:110px'>" + k + "</td><td style='padding:5px 10px'>" + v + "</td></tr>")
    body.append("</table>")
    body.append("<div style='color:#999;font-size:12px;margin-top:16px'>"
                "分级口径：P0=正在被入侵/被篡改/服务已挂，建议断公网；P1=严重异常，需 1 小时内处理；"
                "P2=风险苗头，择期处理。同一问题 " + str(DEDUP_MINUTES) + " 分钟内不重复发信。</div>")
    body.append("</div>")
    return subject, "".join(body)


def send_mail(subject, html, cfg):
    host = cfg.get("SMTP_HOST", "smtp.qq.com")
    port = int(cfg.get("SMTP_PORT", "465"))
    user = cfg.get("SMTP_USER", "")
    pwd = cfg.get("SMTP_PASS", "")
    to = cfg.get("ALERT_TO", "")
    if not (user and pwd and to):
        log("[未配置 SMTP] 本次不发信，仅写日志。请在 /etc/resume-alert.env 填 SMTP_USER/SMTP_PASS/ALERT_TO")
        return False
    msg = MIMEText(html, "html", "utf-8")
    msg["Subject"] = Header(subject, "utf-8")
    msg["From"] = formataddr(("简历智造巡检", user))
    msg["To"] = to
    try:
        ctx = ssl.create_default_context()
        with smtplib.SMTP_SSL(host, port, context=ctx, timeout=20) as s:
            s.login(user, pwd)
            s.sendmail(user, [to], msg.as_string())
        log("[已发信] %s → %s" % (subject, to))
        return True
    except Exception as exc:
        log("[发信失败] %s：%s" % (subject, exc))
        return False



# ---------------- 外部心跳（A 方案） ----------------
HB_DIR = Path("/var/www/resume-watchdog")
HB_FILE = HB_DIR / "heartbeat.json"
HB_SCRIPTS = {
    "watchdog.py": "/opt/resume-tool/scripts/watchdog.py",
    "health.sh": "/opt/resume-tool/scripts/health.sh",
}
HB_CONF = {
    "crontab": "/etc/crontab",
    "timer": "/etc/systemd/system/resume-watchdog.timer",
    "service": "/etc/systemd/system/resume-watchdog.service",
    "nginx": "/etc/nginx/sites-enabled/resume-tool",
}


def port_open(port, host="127.0.0.1", timeout=3):
    try:
        with socket.create_connection((host, port), timeout):
            return True
    except Exception:
        return False


def sha12(path):
    try:
        return hashlib.sha256(Path(path).read_bytes()).hexdigest()[:12]
    except Exception:
        return "missing"


def probe(url):
    try:
        with urllib.request.urlopen(url, timeout=5) as r:
            return r.status
    except urllib.error.HTTPError as e:
        return e.code
    except Exception:
        return 0


def last_alert_text(st):
    sent = st.get("sent") or {}
    if not sent:
        return ""
    try:
        ts = max(float(v) for v in sent.values())
        return (datetime.fromtimestamp(ts, timezone.utc) + timedelta(hours=TZ_OFFSET_HOURS)).strftime("%Y-%m-%d %H:%M")
    except Exception:
        return ""


def write_heartbeat(st, findings):
    cn = now_cn()
    day = cn.strftime("%Y-%m-%d")
    rd = st.get("runs_day") or {}
    if rd.get("date") != day:
        rd = {"date": day, "count": 0}
    rd["count"] = int(rd.get("count", 0)) + 1
    st["runs_day"] = rd
    payload = {
        "v": 1,
        "ts": cn.strftime("%Y-%m-%d %H:%M:%S"),
        "epoch": int(time.time()),
        "runs_today": rd["count"],
        "findings": len(findings),
        "levels": sorted({f["level"] for f in findings}),
        "scripts": {k: sha12(v) for k, v in HB_SCRIPTS.items()},
        "config": {k: sha12(v) for k, v in HB_CONF.items()},
        "probe": {
            "resume": probe("http://127.0.0.1:8000/"),
            "qingyan": probe("http://127.0.0.1:8080/"),
            "nginx": port_open(443),
        },
        "last_alert": last_alert_text(st),
    }
    try:
        HB_DIR.mkdir(parents=True, exist_ok=True)
        tmp = HB_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8")
        tmp.replace(HB_FILE)
    except Exception as exc:
        log("[心跳写入失败] %s" % exc)
    return payload


def main():
    cfg = load_env()
    st = load_state()
    args = sys.argv[1:]

    if "--update-baseline" in args:
        st["files"] = {}
        collect(st)
        save_state(st)
        log("基线已刷新（文件哈希与 DB 体积）")
        return 0

    if "--test" in args:
        subject = "[简历智造] 告警通道自检（收到这封说明配置成功）"
        html = ("<div style='font-family:Microsoft YaHei,sans-serif'>"
                "<h2>告警通道自检</h2><p>这封邮件来自服务器巡检脚本 %s。</p>"
                "<p>收到即表示 SMTP 配置正确，后续出现问题会按 P0/P1/P2 分级发信。</p></div>" % now_cn().strftime("%Y-%m-%d %H:%M"))
        ok = send_mail(subject, html, cfg)
        log("自检结果：%s" % ("已发送" if ok else "未发送（见上方日志）"))
        return 0 if ok else 1

    if "--show" in args:
        findings = collect(st)
        save_state(st)
        if not findings:
            log("当前无异常")
        for f in findings:
            log("%s %s：%s" % (f["level"], f["title"], f["detail"].replace("\n", " ")[:300]))
        return 0

    findings = collect(st)
    now_ts = time.time()
    write_heartbeat(st, findings)

    # 新问题：按去重窗口发信；只有发信成功才记去重，发信失败下次继续尝试
    fresh = [f for f in findings if should_send(st, f, now_ts)]
    if fresh:
        subject, html = build_mail(fresh)
        ok = send_mail(subject, html, cfg)
        if ok:
            mark_sent(st, fresh, now_ts)
        for f in fresh:
            log("%s %s：%s" % (f["level"], f["title"], f["detail"].replace("\n", " ")[:200]))

    # 每日 09:00 摘要（北京时间），当天只发一次；未发成功不在当天记账
    cn = now_cn()
    if cn.hour == 9 and st.get("last_digest") != cn.strftime("%Y-%m-%d"):
        subject, html = build_mail(findings, digest=True)
        if send_mail(subject, html, cfg):
            st["last_digest"] = cn.strftime("%Y-%m-%d")

    st["last_run"] = cn.strftime("%Y-%m-%d %H:%M")
    save_state(st)
    if not findings:
        log("巡检正常")
    return 0


if __name__ == "__main__":
    sys.exit(main())
