#!/usr/bin/env python3
"""猛士服务运营控制台黄页。"""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
import json
import os
import re
import socket
import threading
import time
import urllib.parse
import urllib.request
from pathlib import Path

from flask import Flask, Response, g, jsonify, redirect, render_template, request, send_from_directory, stream_with_context

ROOT = Path(__file__).resolve().parent
app = Flask(__name__, template_folder=str(ROOT / "templates"))

# --- 设计系统（antd-lite.css / sprite.svg，design-system/sync.sh 同步到 ds/）---
_ds_cache: dict[str, str] = {}


def _ds(name: str) -> str:
    if name not in _ds_cache:
        _ds_cache[name] = (ROOT / "ds" / name).read_text(encoding="utf-8")
    return _ds_cache[name]


app.jinja_env.globals["ds_css"] = lambda: _ds("antd-lite.css")
app.jinja_env.globals["ds_sprite"] = lambda: _ds("sprite.svg")
app.jinja_env.globals["ds_cards"] = lambda: _ds("cards.js")
# hub 自有的 Ant Design 反馈层（不在 design-system 同步清单里）
app.jinja_env.globals["ds_feedback_css"] = lambda: _ds("feedback.css")
app.jinja_env.globals["ds_feedback_js"] = lambda: _ds("feedback.js")


# --- 品牌静态资源（logo / favicon，design-system/sync.sh 同步到 ds/brand/）---
@app.get("/ds/brand/<path:name>")
def ds_brand(name: str):
    return send_from_directory(str(ROOT / "ds" / "brand"), name)


@app.get("/favicon.ico")
def favicon_ico():
    """Browsers probe /favicon.ico even when the HTML link points at /ds/brand/... .
    Must stay public so it never triggers /_auth/login (that overwrites the OAuth state cookie)."""
    return send_from_directory(str(ROOT / "ds" / "brand"), "favicon.ico")


# --- m-hero SSO (Casdoor): inert unless MHERO_AUTH[_HUB]=audit|on is set (see docs/SSO_CASDOOR.md) ---
from mhero_auth.flask_adapter import init_app as _mhero_auth_init
_auth = _mhero_auth_init(app, "hub", default_mode="off", public_get_paths=["/healthz", "/ds/brand/*", "/favicon.ico"], admin_paths=["/admin/*"], account_paths=["/admin/accounts*"], any_role_paths=["/account/password"], user_get_paths=["/*"], userbar=True, userbar_account_url="/account", userbar_accounts_url="/admin/accounts")   # top-right user bar: 账号设置 + 退出登录

# 默认只写本地入口；公网 URL 放在未入库的 config/services.local.json
_SERVICE_DEFS = [
    {
        "id": "accident",
        "group": "business",
        "icon": "car",
        "name": "事故车提醒",
        "desc": "事故维修超期跟进与飞书提醒",
        "keywords": ["事故车", "在修", "超期", "工单", "提醒"],
        "local": "http://127.0.0.1:9000",
        "port": 9000,
        "health": "/healthz",
        "accent": "orange",
    },
    {
        "id": "vip",
        "group": "business",
        "icon": "safety",
        "name": "VIP 保养提醒",
        "desc": "VIP 客户保养跟进与飞书提醒",
        "keywords": ["VIP", "保养", "招揽", "大客户"],
        "local": "http://127.0.0.1:9002",
        "port": 9002,
        "accent": "blue",
    },
    {
        "id": "district",
        "group": "platform",
        "icon": "cloud-download",
        "name": "DMS 数据同步控制台",
        "desc": "售后业务数据同步与区域日报推送",
        "keywords": ["DMS", "数据同步", "区域日报"],
        "local": "http://127.0.0.1:9003",
        "port": 9003,
        "health": "/healthz",
        "accent": "green",
    },
    {
        "id": "report",
        "group": "business",
        "icon": "bar-chart",
        "name": "区域报表",
        "desc": "全国与各区域售后指标总览、明细与豁免审批",
        "keywords": ["区域报表", "售后指标", "豁免审批", "首保", "续保"],
        "local": "http://127.0.0.1:9013",
        "port": 9013,
        "accent": "green",
    },
    {
        "id": "cleaner",
        "group": "business",
        "icon": "robot",
        "name": "企业微信管理",
        "desc": "客户群管理、客户群归属、拉群覆盖、超时提醒统计与评分",
        "keywords": ["企业微信", "客户群", "客户群归属", "超时提醒", "拉群周报"],
        "local": "http://127.0.0.1:5001",
        "port": 5001,
        "accent": "red",
    },
    {
        "id": "nss",
        "group": "business",
        "icon": "form",
        "name": "NSS 问卷提醒",
        "desc": "交付 90 天售后问卷回访提醒",
        "keywords": ["NSS", "问卷", "回访", "满意度"],
        "local": "http://127.0.0.1:9005",
        "port": 9005,
        "accent": "blue",
    },
    {
        "id": "contacts",
        "group": "business",
        "icon": "team",
        "name": "猛士联络人",
        "desc": "特约店、服务督导与售后负责人通讯录",
        "keywords": ["联络人", "通讯录", "服务督导", "门店负责人"],
        "local": "http://127.0.0.1:9015",
        "port": 9015,
        "health": "/healthz",
        "accent": "blue",
        "always_visible": True,
    },
    {
        "id": "groups",
        "group": "platform",
        "icon": "appstore",
        "name": "门店与用户分群",
        "desc": "在网门店名录、门店关联、车主档案、车辆档案与用户分群",
        "keywords": ["门店名录", "门店关联", "车主档案", "车辆档案", "用户分群", "门店分群"],
        "local": "http://127.0.0.1:9016",
        "port": 9016,
        "health": "/healthz",
        "accent": "purple",
        "always_visible": True,
    },
    {
        "id": "heroclaw",
        "group": "platform",
        "icon": "bell",
        "name": "HeroClaw通知控制台",
        "desc": "全系统飞书消息通知与待办统一发送、统计与日志",
        "keywords": ["HeroClaw", "通知控制台", "飞书通知", "飞书待办", "日志"],
        "local": "http://127.0.0.1:9017",
        "port": 9017,
        "health": "/healthz",
        "accent": "blue",
    },
    {
        "id": "store_map",
        "group": "map",
        "icon": "shop",
        "name": "售后网点地图",
        "desc": "一网、二网售后网点分布地图",
        "keywords": ["网点地图", "一网", "二网", "门店分布"],
        # 静态公网站点，无本地监听端口。登录黄页即可看到，不按可访问系统过滤。
        "local": "https://storelocation-m-hero.41box.com",
        "accent": "purple",
        "always_visible": True,
    },
    {
        "id": "heatmap",
        "group": "map",
        "icon": "dashboard",
        "name": "30城客户热力图",
        "desc": "TOP 30 城市客户分布与门店热力图",
        "keywords": ["热力图", "30城", "城市客户分布"],
        # 静态公网站点，无本地监听端口。登录黄页即可看到，不按可访问系统过滤。
        "local": "https://m-hero-top30-cities-map-heat.41box.com",
        "accent": "orange",
        "always_visible": True,
    },
    # 2026-10-19：门店管理（stores, :9014）与一客一档（ykyd, :9011）已下线封存，入口移除
]

_SERVICE_GROUPS = [
    ("platform", "核心中台"),
    ("business", "业务应用"),
    ("map", "网点与热力图"),
]


def _load_public_urls() -> dict[str, str]:
    """Optional local overrides: { "accident": "https://…", … }."""
    path = ROOT / "config" / "services.local.json"
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return {str(k): str(v).rstrip("/") for k, v in data.items() if v}
    except (OSError, json.JSONDecodeError, TypeError):
        pass
    return {}


def _services() -> list[dict]:
    public = _load_public_urls()
    rows = []
    for svc in _SERVICE_DEFS:
        url = public.get(svc["id"]) or svc["local"]
        rows.append({**svc, "url": url})
    return rows


def search_services(query: str, services: list[dict] | None = None) -> list[dict]:
    """按系统名称、描述或关键词检索门户服务卡片。"""
    items = list(_services() if services is None else services)
    q = str(query or "").strip().casefold()
    if not q:
        return items
    terms = [t for t in q.split() if t]
    matched = []
    for svc in items:
        hay = " ".join(
            [
                str(svc.get("name") or ""),
                str(svc.get("desc") or ""),
                " ".join(str(k) for k in (svc.get("keywords") or [])),
            ]
        ).casefold()
        if all(t in hay for t in terms):
            matched.append(svc)
    return matched


_RE_MOBILE = re.compile(r"^(?:\+?86)?1[3-9]\d{9}$")


def _is_phone_str(value: str) -> bool:
    s = re.sub(r"[\s\-()（）]", "", str(value or "").strip())
    return bool(_RE_MOBILE.fullmatch(s))


def _port_open(port: int, host: str = "127.0.0.1", timeout: float = 0.4) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def _http_ok(url: str, timeout: float = 1.2) -> bool:
    try:
        req = urllib.request.Request(url, method="GET")
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return 200 <= int(resp.status) < 500
    except Exception:
        return False


_ORIG_PORT_OPEN = _port_open
_ORIG_HTTP_OK = _http_ok
_PROBE_CACHE_TTL = 5.0
_probe_cache_lock = threading.Lock()
_probe_cache: dict[tuple[tuple[str, str], ...], tuple[float, list[dict]]] = {}


def _visible_ids() -> set[str] | None:
    """Which system cards the current account may see. None = all (auth off, or MHERO_AUTH_REQUIRE_APP not enabled).
    Hub only hides cards; each app still enforces 403 itself."""
    if not _auth.cfg.require_app or _auth.effective_mode() != "on":
        return None
    s = getattr(g, "mhero_session", None)
    if s is None or s.via != "session":
        return None if s is not None else set()
    if s.ga or getattr(s, "gr", False):
        return None                 # global super / read-only admin: every system
    return set(s.apps)


def probe_services() -> list[dict]:
    vis = _visible_ids()
    visible_svcs = [
        svc
        for svc in _services()
        if not (vis is not None and not svc.get("always_visible") and svc["id"] not in vis)
    ]
    if not visible_svcs:
        return []

    use_cache = (
        not app.config.get("TESTING")
        and _http_ok is _ORIG_HTTP_OK
        and _port_open is _ORIG_PORT_OPEN
    )
    cache_key = tuple((s["id"], s["url"]) for s in visible_svcs)
    if use_cache:
        now = time.monotonic()
        with _probe_cache_lock:
            hit = _probe_cache.get(cache_key)
            if hit and (now - hit[0]) < _PROBE_CACHE_TTL:
                return [dict(r) for r in hit[1]]

    # 1) 本地端口探活按确定顺序执行（毫秒级，保持测试中端口探活顺序兼容）
    local_states: dict[int, bool] = {}
    http_targets: dict[int, str] = {}
    for idx, svc in enumerate(visible_svcs):
        port = svc.get("port")
        local_up = bool(_port_open(int(port))) if port else False
        local_states[idx] = local_up
        if svc.get("health"):
            http_targets[idx] = svc["local"] + svc["health"]
        elif not port:
            http_targets[idx] = svc["url"].rstrip("/") + "/"
        elif not local_up:
            http_targets[idx] = svc["local"] + "/"

    # 2) HTTP / 公网健康检查并发执行并严格限时，避免串行超时拖垮网关触发 502
    http_results: dict[int, bool] = {}
    if http_targets:
        workers = min(8, len(http_targets))
        pool = ThreadPoolExecutor(max_workers=workers)
        fut_to_idx = {pool.submit(_http_ok, url): idx for idx, url in http_targets.items()}
        try:
            for fut in as_completed(fut_to_idx, timeout=2.6):
                idx = fut_to_idx[fut]
                try:
                    http_results[idx] = bool(fut.result())
                except Exception:
                    http_results[idx] = False
        except Exception:
            for fut, idx in fut_to_idx.items():
                if idx not in http_results:
                    http_results[idx] = False
        finally:
            pool.shutdown(wait=False, cancel_futures=True)

    rows = []
    for idx, svc in enumerate(visible_svcs):
        local_up = local_states[idx]
        if idx in http_targets:
            healthy = bool(http_results.get(idx, False))
        else:
            healthy = local_up
        rows.append({**svc, "online": bool(healthy), "local_up": bool(local_up)})

    if use_cache:
        with _probe_cache_lock:
            _probe_cache[cache_key] = (time.monotonic(), [dict(r) for r in rows])
    return rows


_STREAM = "<!--HUB_STREAM-->"


def _streamed_page(template: str, producer, status: int = 200, headers: dict | None = None, **ctx):
    """先吐出壳子（含全屏 Spin），再跑 producer() 把慢内容插在 <!--HUB_STREAM--> 处。

    direct_passthrough 避免 after_request 把整页缓冲完再下发，浏览器才能在探活 / 拉账号期间看到 Spin。
    """

    def _b(part: str) -> bytes:
        return part.encode("utf-8")

    @stream_with_context
    def generate():
        html = render_template(template, **ctx)
        if _STREAM not in html:
            yield _b(html)
            return
        pre, post = html.split(_STREAM, 1)
        yield _b(pre)
        try:
            extra = producer() or ""
        except Exception:
            app.logger.exception("stream producer failed")
            extra = (
                '<div class="ant-alert ant-alert-error" id="flash-err">'
                '<span class="ant-alert-icon"><svg class="ai" aria-hidden="true"><use href="#i-close-circle"/></svg></span>'
                '<div class="ant-alert-content">页面加载失败，请稍后重试</div></div>'
            )
        yield _b(extra)
        yield _b(post)

    resp = Response(generate(), status=status, mimetype="text/html")
    resp.direct_passthrough = True
    resp.headers["X-Accel-Buffering"] = "no"
    for key, value in (headers or {}).items():
        resp.headers[key] = value
    return resp


@app.get("/")
def index():
    def producer():
        try:
            svcs = probe_services()
            grouped = []
            for gk, glabel in _SERVICE_GROUPS:
                items = [s for s in svcs if s.get("group", "business") == gk]
                if items:
                    grouped.append({"key": gk, "label": glabel, "services": items})
            return render_template("index_cards.html", services=svcs, service_groups=grouped)
        except Exception:
            app.logger.exception("probe services failed")
            return render_template("index_cards.html", services=[], service_groups=[], load_err=True)

    return _streamed_page("index.html", producer)


# ---------------------------------------------------------------- 账号管理（仅管理员；经 Casdoor 管理 API，凭据只在服务端）
_ACTIONS = {"create": "新建账号", "reset_password": "重置密码（管理员设定新密码）", "set_level": "修改身份", "set_apps": "修改可访问系统",
            "set_app_role": "设置系统角色", "set_disabled": "停用 / 启用账号"}
_AUDIT_ACTION_LABELS = {
    "create": "新建账号",
    "bulk_create": "批量新建账号",
    "reset_password": "重置密码",
    "set_level": "修改身份",
    "set_apps": "修改可访问系统",
    "set_app_role": "设置系统角色",
    "set_disabled": "停用 / 启用账号",
    "disable": "停用账号",
    "enable": "启用账号",
    "self_password": "修改密码",
}
_account_svc = None


def get_account_service():
    global _account_svc
    if app.config.get("ACCOUNT_SERVICE") is not None:
        return app.config["ACCOUNT_SERVICE"]
    if _account_svc is None:
        from mhero_auth.accounts import AccountService
        from mhero_auth.casdoor_admin import CasdoorAdmin
        client = CasdoorAdmin.from_env()
        if client is None:
            return None
        import hashlib
        sec = hashlib.sha256(("hub-accounts|" + os.getenv("MHERO_AUTH_HUB_SESSION_SECRET", os.getenv("MHERO_AUTH_SESSION_SECRET", ""))).encode()).hexdigest()
        _account_svc = AccountService(client, audit_path=os.getenv("MHERO_ACCOUNTS_AUDIT_LOG", str(ROOT / "accounts-audit.log")),
                                      revoke_path=os.getenv("MHERO_AUTH_REVOKE_FILE", ""), secret=sec)
    return _account_svc


def _admin_actor():
    """Account pages need a REAL logged-in global admin (never the auth-off / token / loopback bypass)."""
    s = getattr(g, "mhero_session", None)
    if s is None or s.via != "session" or s.role != "admin" or not s.ga:
        return None
    return s


def _acct_render(msg="", err="", status=200, **extra):
    from mhero_auth.accounts import LEVELS
    from mhero_auth.core import APP_IDS, APP_LABEL
    from mhero_auth.roles import APP_ROLE_LABEL
    svc = get_account_service()
    admin_sess = _admin_actor()
    actor_name = admin_sess.name
    actor_display = (
        admin_sess.display
        if (admin_sess.display and not _is_phone_str(admin_sess.display))
        else ("" if _is_phone_str(actor_name) else actor_name)
    ) or "管理员"
    ctx = dict(configured=svc is not None, rows=[], audit=[], msg=msg, err=err, late_err="", levels=LEVELS, app_ids=APP_IDS, app_label=APP_LABEL,
               app_role_label=APP_ROLE_LABEL,
               actor=actor_name, actor_display=actor_display, require_app=_auth.cfg.require_app, confirm=None)
    ctx.update(extra)

    def producer():
        if svc is not None:
            try:
                raw_rows = svc.snapshot()
                enriched_rows = []
                name_map: dict[str, str] = {}
                for row in raw_rows:
                    if not isinstance(row, dict):
                        continue
                    uname = str(row.get("name") or "")
                    disp = str(row.get("display") or "").strip()
                    is_ph = _is_phone_str(uname)
                    clean_disp = disp if (disp and not _is_phone_str(disp)) else ("" if is_ph else uname)
                    if uname and clean_disp:
                        name_map[uname] = clean_disp
                    enriched_rows.append({**row, "is_phone": is_ph, "display_label": clean_disp or "未命名账号"})
                ctx["rows"] = enriched_rows
                ctx["audit"] = _format_audit_rows(svc.recent_audit(30), name_map=name_map)
            except Exception as exc:                       # Casdoor down etc: show, do not 500
                if not ctx["err"]:
                    ctx["late_err"] = f"读取账号失败：{exc}"
        return render_template("accounts_data.html", **ctx)

    return _streamed_page("accounts.html", producer, status=status, headers={"Cache-Control": "no-store"}, **ctx)


@app.get("/admin/accounts")
def accounts_page():
    if not _admin_actor():
        return Response("403 需要以管理员身份登录", 403, mimetype="text/plain; charset=utf-8")
    return _acct_render(msg=request.args.get("msg", ""), err=request.args.get("err", ""))


def _form_params() -> tuple[str, dict]:
    f = request.form
    action = f.get("action", "")
    p = {"name": (f.get("name") or "").strip().lower(), "display": (f.get("display") or "").strip(), "password": f.get("password", ""),
         "level": f.get("level", ""), "apps": sorted(f.getlist("apps")), "disabled": f.get("disabled", ""),
         "app": f.get("app", ""), "app_role": f.get("app_role", "")}
    return action, p


def _role_label(r: str) -> str:
    from mhero_auth.roles import ROLE_LABEL
    return ROLE_LABEL.get(r, "跟随统一身份" if not r else r)


def _app_label(a: str) -> str:
    from mhero_auth.core import APP_LABEL
    return APP_LABEL.get(a, a)


def _format_apps_text(raw: str) -> str:
    items = [x.strip() for x in (raw or "").split(",") if x.strip() and x.strip() != "-"]
    return "、".join(_app_label(a) for a in items) if items else "无"


def _format_audit_detail(action: str, detail: str) -> str:
    text = (detail or "").strip()
    if not text:
        return ""
    if text == "FAILED: wrong current password":
        return "当前密码不正确"
    if text.startswith("DENIED: "):
        return text[len("DENIED: "):].strip()
    if text.startswith("FAILED: "):
        return text[len("FAILED: "):].strip()
    if action == "set_level" and " -> " in text:
        before, after = [x.strip() for x in text.split(" -> ", 1)]
        lhs = "无" if before in ("", "-") else _role_label(before)
        rhs = "无" if after in ("", "-") else _role_label(after)
        return f"{lhs} → {rhs}"
    if action == "set_apps" and " -> " in text:
        before, after = [x.strip() for x in text.split(" -> ", 1)]
        return f"{_format_apps_text(before)} → {_format_apps_text(after)}"
    if action == "set_app_role" and ": " in text and " -> " in text:
        app_id, rest = text.split(": ", 1)
        before, after = [x.strip() for x in rest.split(" -> ", 1)]
        lhs = before if before == "跟随统一身份" else _role_label(before)
        rhs = after if after == "跟随统一身份" else _role_label(after)
        return f"{_app_label(app_id.strip())}：{lhs} → {rhs}"
    if action in ("create", "bulk_create") and "level=" in text:
        prefix, _, tail = text.partition("level=")
        parts = tail.split()
        level_val = parts[0] if parts else ""
        apps_raw = ""
        for part in parts[1:]:
            if part.startswith("apps="):
                apps_raw = part[len("apps="):]
                break
        segs = []
        if prefix.strip():
            segs.append(prefix.strip())
        if level_val:
            segs.append(f"身份：{_role_label(level_val)}")
        segs.append(f"系统：{_format_apps_text(apps_raw)}")
        return "；".join(segs) + "（首次登录须改密）"
    return text


def _resolve_audit_person(raw: str, name_map: dict[str, str], *, fallback: str = "用户") -> str:
    s = str(raw or "").strip()
    if not s:
        return "—"
    if s in name_map:
        return name_map[s]
    if _is_phone_str(s):
        return fallback
    return s


def _format_audit_rows(rows: list[dict], name_map: dict[str, str] | None = None) -> list[dict]:
    nmap = name_map or {}
    out = []
    for rec in rows or []:
        if not isinstance(rec, dict):
            continue
        act = str(rec.get("action") or "")
        raw_actor = str(rec.get("actor") or "")
        raw_target = str(rec.get("target") or "")
        out.append({
            **rec,
            "actor_label": _resolve_audit_person(raw_actor, nmap, fallback="管理员"),
            "target_label": _resolve_audit_person(raw_target, nmap, fallback="指定账号"),
            "action_label": _AUDIT_ACTION_LABELS.get(act, act),
            "detail_text": _format_audit_detail(act, str(rec.get("detail") or "")),
        })
    return out


@app.post("/admin/accounts/prepare")
def accounts_prepare():
    actor = _admin_actor()
    if not actor:
        return Response("403 需要以管理员身份登录", 403, mimetype="text/plain; charset=utf-8")
    svc = get_account_service()
    action, p = _form_params()
    if svc is None or action not in _ACTIONS or not p["name"]:
        return _acct_render(err="请求无效或账号服务未配置", status=400)
    from mhero_auth.accounts import AccountError, check_password
    try:
        if action in ("create", "reset_password"):
            check_password(p["name"], p["password"])
    except AccountError as exc:
        return _acct_render(err=str(exc), status=400)
    token = svc.make_token(actor.name, action, p)
    apps_zh = "、".join(_app_label(a) for a in p["apps"]) or "无"
    summary = {"create": f"新建账号 {p['name']}（{p['display'] or p['name']}），身份 {_role_label(p['level'])}，系统：{apps_zh}。初始密码由你设定，首次登录强制改密。",
               "reset_password": f"为 {p['name']} 设定新密码；对方旧登录立即作废，下次登录必须改密。",
               "set_level": f"把 {p['name']} 的身份改为 {_role_label(p['level'])}；对方需要重新登录。",
               "set_apps": f"把 {p['name']} 可访问的系统改为：{apps_zh}；对方需要重新登录。",
               "set_app_role": f"把 {p['name']} 在「{_app_label(p['app'])}」里的角色设为：{_role_label(p['app_role'])}；对方需要重新登录。",
               "set_disabled": f"{'停用' if p['disabled'] == '1' else '启用'}账号 {p['name']}；{'对方登录立即作废。' if p['disabled'] == '1' else ''}"}[action]
    return _acct_render(confirm={"action": action, "title": _ACTIONS[action], "summary": summary, "params": p, "token": token})


@app.post("/admin/accounts/execute")
def accounts_execute():
    actor = _admin_actor()
    if not actor:
        return Response("403 需要以管理员身份登录", 403, mimetype="text/plain; charset=utf-8")
    svc = get_account_service()
    action, p = _form_params()
    if svc is None or action not in _ACTIONS or not svc.check_token(request.form.get("token", ""), actor.name, action, p):
        if svc is not None:
            svc.audit(actor.name, action or "?", p["name"], "DENIED: 确认已过期或被篡改", ok=False)
        return _acct_render(err="确认已过期或内容被改动，请重新操作", status=400)
    from mhero_auth.accounts import AccountError
    from mhero_auth.casdoor_admin import CasdoorError
    try:
        if action == "create":
            svc.create(actor.name, p["name"], p["display"], p["password"], p["level"], p["apps"])
        elif action == "reset_password":
            svc.reset_password(actor.name, p["name"], p["password"])
        elif action == "set_level":
            svc.set_level(actor.name, p["name"], p["level"])
        elif action == "set_apps":
            svc.set_apps(actor.name, p["name"], p["apps"])
        elif action == "set_app_role":
            svc.set_app_role(actor.name, p["name"], p["app"], p["app_role"])
        else:
            svc.set_disabled(actor.name, p["name"], p["disabled"] == "1")
    except AccountError as exc:
        return _acct_render(err=str(exc), status=exc.status if exc.status != 404 else 400)
    except CasdoorError as exc:
        svc.audit(actor.name, action, p["name"], f"FAILED: {exc}", ok=False)
        return _acct_render(err=f"账号操作失败：{exc}", status=502)
    return redirect("/admin/accounts?msg=" + urllib.parse.quote(f"已完成：{_ACTIONS[action]} {p['name']}"))


def _self_session():
    s = getattr(g, "mhero_session", None)
    if s is None or s.via != "session":
        return None
    return s


def _account_render(msg="", err="", status=200):
    s = _self_session()
    is_ph = _is_phone_str(s.name)
    display_name = (s.display if (s.display and not _is_phone_str(s.display)) else ("" if is_ph else s.name)) or "用户"
    resp = Response(
        render_template("account.html", display=display_name, name=s.name, is_phone_account=is_ph, msg=msg, err=err),
        status=status,
        mimetype="text/html",
    )
    resp.headers["Cache-Control"] = "no-store"
    return resp


@app.get("/account")
def account_page():
    if not _self_session():
        return Response("403 请先登录", 403, mimetype="text/plain; charset=utf-8")
    return _account_render(msg=request.args.get("msg", ""))


def _verify_password(name: str, pw: str) -> bool:
    """Check the current password against Casdoor (same call the login page makes; issues a throwaway code, nothing is stored)."""
    cfg = _auth.cfg
    q = urllib.parse.urlencode({"clientId": cfg.client_id, "responseType": "code", "redirectUri": cfg.base_url + "/_auth/callback",
                                "scope": "openid", "state": "pwcheck", "nonce": "pwcheck"})
    body = json.dumps({"application": "mhero-sso", "organization": cfg.org, "username": name, "password": pw, "type": "code"}).encode()
    req = urllib.request.Request(_auth._issuer_back() + "/api/login?" + q, data=body, headers={"Content-Type": "application/json"}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=8) as r:
            return json.loads(r.read().decode()).get("status") == "ok"
    except Exception:
        return False


@app.post("/account/password")
def account_password():
    s = _self_session()
    if not s:
        return Response("403 请先登录", 403, mimetype="text/plain; charset=utf-8")
    old, new, new2 = request.form.get("old", ""), request.form.get("new", ""), request.form.get("new2", "")
    if new != new2:
        return _account_render(err="两次输入的新密码不一致", status=400)
    if new == old:
        return _account_render(err="新密码不能与当前密码相同", status=400)
    from mhero_auth.accounts import AccountError, check_password
    try:
        check_password(s.name, new)
    except AccountError as exc:
        return _account_render(err=str(exc), status=400)
    svc = get_account_service()
    if svc is None:
        return _account_render(err="账号服务未配置，暂时无法修改密码，请联系管理员", status=503)
    if not _verify_password(s.name, old):
        svc.audit(s.name, "self_password", s.name, "FAILED: wrong current password", ok=False)
        return _account_render(err="当前密码不正确", status=400)
    try:
        svc.c.set_password(s.name, new, need_update_password=False)
    except Exception as exc:
        svc.audit(s.name, "self_password", s.name, f"FAILED: {exc}", ok=False)
        return _account_render(err="修改失败：" + str(exc)[:120], status=502)
    svc.audit(s.name, "self_password", s.name, "")
    return redirect("/account?msg=" + urllib.parse.quote("密码已修改，下次登录请使用新密码"))


@app.get("/healthz")
def healthz():
    return "ok"


@app.get("/api/status")
def api_status():
    try:
        q = (request.args.get("q") or "").strip()
        svcs = probe_services()
        if q:
            svcs = search_services(q, svcs)
        return jsonify({"services": svcs})
    except Exception:
        app.logger.exception("api_status probe failed")
        return jsonify({"services": [], "degraded": True})


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--host", default=os.getenv("HUB_HOST", "127.0.0.1"))
    parser.add_argument("--port", type=int, default=int(os.getenv("HUB_PORT", "9004")))
    args = parser.parse_args()
    print(f"猛士控制台黄页 http://{args.host}:{args.port}")
    app.run(host=args.host, port=args.port, debug=False, use_reloader=False)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
