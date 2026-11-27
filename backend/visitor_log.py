"""访客分析：解析 nginx 访问日志，按 IP 汇总归属地与行为轨迹。

设计要点：
- 只读 /var/log/nginx 的日志（含轮转的 .1 与 .gz），完全不动主请求流程；
- 归属地来自 ip-api.com 免费接口，结果落盘缓存 30 天，同一 IP 不重复查询；
- 单次调用最多新查 12 个 IP，避免触发对方限速；查不完的标"待查"，下次自动补。
"""
import glob
import gzip
import ipaddress
import json
import re
import time
from datetime import datetime
from pathlib import Path

import requests

BASE = Path(__file__).resolve().parent.parent
CACHE_FILE = BASE / "data" / "ip_geo_cache.json"
LOG_DIR = Path("/var/log/nginx")
LOG_PLAIN = [LOG_DIR / "access.log", LOG_DIR / "access.log.1"]
LOG_GZ = str(LOG_DIR / "access.log.*.gz")

SUMMARY_TTL = 30          # 汇总结果内存缓存（秒）
GEO_TTL = 30 * 86400      # 归属地缓存（秒）
GEO_MAX_PER_CALL = 12     # 单次最多新查几个 IP
SCAN_ERR_RATIO = 0.6      # 错误占比超过这个且请求数够多 → 扫描嫌疑
SCAN_MIN_HITS = 30
# 真正的探测特征：这类路径 404 才是扫描器，普通页面/图片 404 不算
PROBE_HINTS = (".env", ".git", "wp-", "wp/", "phpmyadmin", "admin.php", "config.", "backup",
               ".sql", "xmlrpc", "cgi-bin", "/shell", "eval-", "/etc/", "passwd")

_LINE = re.compile(
    r'([0-9a-fA-F:.]+) - - \[([^\]]+)\] "(?:(\w+) )?([^" ]*)[^"]*" (\d{3}) \d+ "[^"]*" "([^"]*)"'
)

_UNKNOWN = {"country": "未知", "region": "", "city": "", "isp": "", "net": "", "foreign": False, "hosting": False}

# 路径 → 人话（按前缀匹配，长的放前面）
ACTIONS = [
    ("/api/auth/login", "登录"),
    ("/api/auth/register", "注册账号"),
    ("/api/auth/logout", "退出登录"),
    ("/api/auth/captcha", "获取验证码"),
    ("/api/auth/quota", "查看剩余次数"),
    ("/api/auth/me", "打开个人中心"),
    ("/api/auth/delete-account", "注销账号"),
    ("/api/parse_document", "上传简历解析"),
    ("/api/extract_meta", "解析简历信息"),
    ("/api/upload_photo", "上传配图"),
    ("/api/upload", "上传文件"),
    ("/api/generate", "生成简历"),
    ("/api/regenerate", "重新生成"),
    ("/api/analyze", "岗位匹配分析"),
    ("/api/rewrite", "简历改写"),
    ("/api/intel", "查询公司情报"),
    ("/api/export", "下载成品"),
    ("/api/me/tasks", "查看我的任务"),
    ("/api/me/photos", "查看配图"),
    ("/api/task/", "查看任务详情"),
    ("/api/balance", "查看余额"),
    ("/api/admin/users/", "删除用户"),
    ("/api/admin/stats", "查看统计"),
    ("/api/admin/users", "查看用户列表"),
    ("/api/admin/tasks", "查看任务记录"),
    ("/api/admin/photos", "查看图片库"),
    ("/api/admin/usage", "查看用量明细"),
    ("/api/admin/events", "查看错误日志"),
    ("/api/admin/maintenance", "查看维护日志"),
    ("/api/admin/visitors", "查看访客分析"),
    ("/api/admin/visitor_trace", "查看访客轨迹"),
    ("/api/admin/balance", "查看余额"),
    ("/api/admin/egg", "彩蛋解锁"),
    ("/api/admin/logout", "退出后台"),
    ("/api/admin/", "管理后台操作"),
    ("/admin", "进入管理后台"),
    ("/privacy", "查看隐私政策"),
    ("/terms", "查看用户协议"),
    ("/static/", "加载页面资源"),
    ("/", "打开首页"),
]

try:
    import threading
    _LOCK = threading.Lock()
except Exception:
    _LOCK = None

_SUMMARY_CACHE = {"ts": 0, "hours": 0, "data": None}


def _action(path: str) -> str:
    for pre, name in ACTIONS:
        if path.startswith(pre):
            return name
    return "其他访问"


def mask_ip(ip: str) -> str:
    """列表里脱敏显示，点开详情才给完整 IP。"""
    p = ip.split(".")
    if len(p) == 4:
        return f"{p[0]}.{p[1]}.*.{p[3]}"
    return ip


def _load_geo_cache() -> dict:
    try:
        return json.loads(CACHE_FILE.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _save_geo_cache(d: dict) -> None:
    try:
        CACHE_FILE.parent.mkdir(parents=True, exist_ok=True)
        CACHE_FILE.write_text(json.dumps(d, ensure_ascii=False), encoding="utf-8")
    except Exception:
        pass


def _is_local(ip: str) -> bool:
    try:
        a = ipaddress.ip_address(ip)
        return a.is_private or a.is_loopback or a.is_reserved
    except Exception:
        return False


def geo(ip: str, budget: int = GEO_MAX_PER_CALL) -> dict:
    """查归属地。budget<=0 表示本次不发起新查询，只吃缓存。"""
    if _is_local(ip):
        return {"country": "本机", "region": "", "city": "", "isp": "服务器内部",
                "net": "内网", "foreign": False, "hosting": False}

    cache = _load_geo_cache()
    hit = cache.get(ip)
    if hit and time.time() - hit.get("_ts", 0) < GEO_TTL:
        out = {k: v for k, v in hit.items() if not k.startswith("_")}
        out["_cached"] = True
        return out
    if budget <= 0:
        return dict(_UNKNOWN, pending=True)

    try:
        r = requests.get(
            f"http://ip-api.com/json/{ip}",
            params={"lang": "zh-CN", "fields": "status,country,regionName,city,isp,mobile,proxy,hosting"},
            timeout=4,
        )
        j = r.json()
        if j.get("status") != "success":
            raise ValueError("lookup failed")
        info = {
            "country": j.get("country", ""),
            "region": j.get("regionName", ""),
            "city": j.get("city", ""),
            "isp": j.get("isp", ""),
            "net": "手机流量" if j.get("mobile") else ("机房/代理" if (j.get("hosting") or j.get("proxy")) else "宽带"),
            "foreign": j.get("country") != "中国",
            "hosting": bool(j.get("hosting") or j.get("proxy")),
            "_ts": time.time(),
        }
        cache[ip] = info
        _save_geo_cache(cache)
        out = {k: v for k, v in info.items() if not k.startswith("_")}
        out["_fresh"] = True
        return out
    except Exception:
        return dict(_UNKNOWN, pending=True)


def _iter_entries(hours: int):
    """按时间窗口遍历全部日志，逐条产出 (ip, epoch, method, path, status, ua)。"""
    since = time.time() - hours * 3600
    files = [p for p in LOG_PLAIN if p.exists()] + sorted(glob.glob(LOG_GZ))
    for f in files:
        try:
            opener = gzip.open if str(f).endswith(".gz") else open
            with opener(f, "rt", encoding="utf-8", errors="ignore") as fh:
                for line in fh:
                    m = _LINE.match(line)
                    if not m:
                        continue
                    ip, ts, method, path, status, ua = m.groups()
                    try:
                        t = datetime.strptime(ts, "%d/%b/%Y:%H:%M:%S %z").timestamp()
                    except Exception:
                        continue
                    if t < since:
                        continue
                    yield ip, t, method or "", path, int(status), ua
        except Exception:
            continue


def _fmt(t: float) -> str:
    return datetime.fromtimestamp(t).strftime("%m-%d %H:%M:%S")


def summarize(hours: int = 240, top: int = 60) -> dict:
    now = time.time()
    if (_SUMMARY_CACHE["data"] is not None
            and now - _SUMMARY_CACHE["ts"] < SUMMARY_TTL
            and _SUMMARY_CACHE["hours"] == hours):
        return _SUMMARY_CACHE["data"]

    stats: dict = {}
    total = 0
    for ip, t, method, path, status, ua in _iter_entries(hours):
        total += 1
        s = stats.get(ip)
        if s is None:
            s = stats[ip] = {"ip": ip, "hits": 0, "first": t, "last": t,
                             "login_ok": 0, "errors": 0, "probes": 0, "actions": {}, "ua": ua}
        s["hits"] += 1
        s["first"] = min(s["first"], t)
        s["last"] = max(s["last"], t)
        if path.startswith("/api/auth/login") and status == 200:
            s["login_ok"] += 1
        if status >= 400:
            s["errors"] += 1
        low = path.lower()
        if status >= 400 and any(h in low for h in PROBE_HINTS):
            s["probes"] += 1
        a = _action(path)
        s["actions"][a] = s["actions"].get(a, 0) + 1
        if ua:
            s["ua"] = ua

    ordered = sorted(stats.values(), key=lambda x: x["last"], reverse=True)[:top]

    budget = GEO_MAX_PER_CALL
    items = []
    for s in ordered:
        # 只有真正发起新查询才扣名额；命中缓存/本机/名额用完都不扣
        g = geo(s["ip"], budget=budget)
        if g.pop("_fresh", False):
            budget -= 1
        g.pop("_cached", None)

        risks = []
        if g.get("foreign"):
            risks.append("境外")
        if g.get("hosting"):
            risks.append("机房/代理")
        if s["probes"] >= 3:
            risks.append("扫描探测")
        elif s["errors"] >= 100 and s["hits"] >= 120 and s["errors"] / s["hits"] >= 0.9:
            risks.append("大量失败")
        if s["login_ok"]:
            risks.append("登录成功")

        top_actions = sorted(s["actions"].items(), key=lambda kv: kv[1], reverse=True)[:3]
        items.append({
            "ip": mask_ip(s["ip"]),
            "ip_full": s["ip"],
            "geo": g,
            "hits": s["hits"],
            "login_ok": s["login_ok"],
            "errors": s["errors"],
            "first": _fmt(s["first"]),
            "last": _fmt(s["last"]),
            "actions": [{"name": n, "count": c} for n, c in top_actions],
            "risks": risks,
            "ua": s["ua"],
        })

    data = {
        "window_hours": hours,
        "total_requests": total,
        "unique_ips": len(stats),
        "items": items,
    }
    _SUMMARY_CACHE["ts"] = now
    _SUMMARY_CACHE["hours"] = hours
    _SUMMARY_CACHE["data"] = data
    return data


def trace(ip: str, limit: int = 300, hours: int = 24 * 30) -> dict:
    """某个 IP 的具体动作流水，最新在前。"""
    rows = []
    for rip, t, method, path, status, ua in _iter_entries(hours):
        if rip != ip:
            continue
        rows.append({
            "time": _fmt(t),
            "epoch": t,
            "status": status,
            "action": _action(path),
            "path": path,
            "method": method,
            "ua": ua,
        })
    rows.sort(key=lambda r: r["epoch"], reverse=True)
    rows = rows[:limit]
    for r in rows:
        r.pop("epoch", None)
    return {"ip": ip, "geo": geo(ip, budget=GEO_MAX_PER_CALL), "count": len(rows), "events": rows}
