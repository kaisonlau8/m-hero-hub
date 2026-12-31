#!/usr/bin/env python3
"""猛士售后智能管理控制台黄页。"""

from __future__ import annotations

import argparse
import base64
from concurrent.futures import ThreadPoolExecutor, as_completed
import hashlib
import hmac
import json
import os
import re
import secrets
import socket
import sys
import threading
import time
import urllib.parse
import urllib.request
from pathlib import Path

from flask import Flask, Response, g, jsonify, redirect, render_template, request, send_file, send_from_directory, stream_with_context

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import hub_store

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


# --- m-hero SSO (Casdoor / Feishu OTP): inert unless MHERO_AUTH[_HUB]=audit|on is set ---
from mhero_auth.flask_adapter import init_app as _mhero_auth_init
_auth = _mhero_auth_init(
    app,
    "hub",
    default_mode="off",
    public_get_paths=["/healthz", "/ds/brand/*", "/favicon.ico"],
    admin_paths=["/admin/*"],
    account_paths=["/admin/accounts*", "/admin/access-requests*", "/admin/announcements*"],
    any_role_paths=["/account/*", "/access-requests/*", "/announcements/*/read"],
    user_get_paths=["/*"],
    custom_auth_routes={"/login", "/otp/send", "/otp/verify", "/feishu/login", "/feishu/callback", "/password/login", "/set-password", "/logout"},
    userbar=True,
    userbar_account_url="/account",
    userbar_accounts_url="/admin/accounts",
)   # top-right user bar: 账号设置 + 退出登录

_DEFAULT_MCP_DOC_URL = "https://m-hero.feishu.cn/docx/DAQpdHOlooUWbCxVX5nc6BchnAe"


def _mcp_doc_url() -> str:
    return (os.getenv("MHERO_MCP_DOC_URL") or "").strip() or _DEFAULT_MCP_DOC_URL


# 默认只写本地入口；公网 URL 放在未入库的 config/services.local.json
_SERVICE_DEFS = [
    {
        "id": "accident",
        "group": "business",
        "icon": "car",
        "name": "事故车提醒",
        "desc": "事故维修在修监控、超期预警与飞书协同跟进",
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
        "desc": "VIP 客户维保周期跟踪、主动招揽与飞书提醒",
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
        "desc": "售后业务数据同步、报表计算与区域日报推送",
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
        "desc": "全国与各区域售后核心指标总览、明细下钻与豁免审批",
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
        "desc": "客户群管理、客户群归属、拉群覆盖率与响应超时评分",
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
        "desc": "新车交付 90 天售后满意度问卷回访预警与跟进",
        "keywords": ["NSS", "问卷", "回访", "满意度"],
        "local": "http://127.0.0.1:9005",
        "port": 9005,
        "accent": "blue",
    },
    {
        "id": "contacts",
        "group": "platform",
        "icon": "team",
        "name": "猛士联络人",
        "desc": "全国特约店档案、服务督导与售后负责人通讯名录",
        "keywords": ["联络人", "通讯录", "服务督导", "门店负责人"],
        "local": "http://127.0.0.1:9015",
        "port": 9015,
        "health": "/healthz",
        "accent": "blue",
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
    },
    {
        "id": "heroclaw",
        "group": "platform",
        "icon": "bell",
        "name": "HeroClaw通知控制台",
        "desc": "全系统飞书消息通知与待办事项统一投递、统计与日志",
        "keywords": ["HeroClaw", "通知控制台", "飞书通知", "飞书待办", "日志"],
        "local": "http://127.0.0.1:9017",
        "port": 9017,
        "health": "/healthz",
        "accent": "blue",
    },
    {
        "id": "mcp",
        "group": "platform",
        "icon": "control",
        "name": "猛士售后MCP",
        "desc": "AI 智能体标准化接入指南（OAuth 2.0 个人同权鉴权）",
        "keywords": ["MCP", "AI", "Agent", "OAuth", "接入指南", "猛士售后MCP"],
        # 全员默认开放文档外链，不做本地端口与远端探活，状态恒定在线。
        "local": _DEFAULT_MCP_DOC_URL,
        "accent": "purple",
        "always_visible": True,
        "no_probe": True,
    },
    {
        "id": "store_map",
        "group": "map",
        "icon": "shop",
        "name": "售后网点地图",
        "desc": "全国一网与二网售后服务网点空间分布地图",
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
        "desc": "TOP 30 重点城市客户区县密度与门店分布热力图",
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
    mcp_env = (os.getenv("MHERO_MCP_DOC_URL") or "").strip()
    rows = []
    for svc in _SERVICE_DEFS:
        if svc["id"] == "mcp":
            url = mcp_env or public.get("mcp") or _DEFAULT_MCP_DOC_URL
        else:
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


def _active_policy_path() -> str:
    explicit = app.config.get("POLICY_FILE")
    if explicit:
        return str(explicit)
    eff = getattr(_auth.cfg, "effective_policy_file", "")
    if eff:
        return str(eff)
    from mhero_auth.policy import policy_path
    return str(policy_path() or "")


def _writable_policy_path() -> str:
    return _active_policy_path() or str(ROOT / "config" / "permissions-policy.json")


def _safe_display_name(uname: str, display: str = "", name_map: dict[str, str] | None = None, *, fallback: str = "用户") -> str:
    d = str(display or "").strip()
    if d and not _is_phone_str(d):
        return d
    u = str(uname or "").strip()
    if name_map:
        mapped = name_map.get(u) or name_map.get(u.lower())
        if mapped and not _is_phone_str(mapped):
            return mapped
    if u:
        try:
            from mhero_auth.policy import resolve_name_by_phone
            resolved = resolve_name_by_phone(u)
            if resolved and not _is_phone_str(resolved):
                return resolved
        except Exception:
            pass
    if u and not _is_phone_str(u):
        return u
    return fallback


def _hub_user_display(u) -> str:
    if not u:
        return "用户"
    return _safe_display_name(getattr(u, "name", ""), getattr(u, "display", ""), fallback="用户")


def _hub_role_label(role: str) -> str:
    from mhero_auth.roles import ROLE_LABEL
    return ROLE_LABEL.get(str(role or ""), str(role or ""))


def _hub_user_scope_badge(u) -> tuple[str, str]:
    """Return (label, tone_class) for top-right .hub-user pill."""
    if not u:
        return ("", "")
    role = str(getattr(u, "role", "") or "")
    if role == "readonly_admin":
        return ("全国只读", "")
    if role == "supervisor":
        regs = tuple(getattr(u, "regions", ()) or ())
        if not regs:
            return ("未绑定区域", "ant-tag-warning")
        lbl = "、".join(regs[:2]) + (f"等{len(regs)}区" if len(regs) > 2 else "")
        return (lbl, "ant-tag-success")
    if role == "store":
        codes = tuple(getattr(u, "store_codes", ()) or ())
        names = tuple(getattr(u, "store_names", ()) or ())
        if not codes:
            return ("未绑定门店", "ant-tag-error")
        if len(codes) == 1:
            nm = (names[0] if names else codes[0]).replace("猛士汽车", "")
            return (nm, "ant-tag-warning")
        return (f"{len(codes)} 家门店", "ant-tag-warning")
    return ("", "")


app.jinja_env.globals["hub_user_display"] = _hub_user_display
app.jinja_env.globals["hub_role_label"] = _hub_role_label
app.jinja_env.globals["hub_user_scope_badge"] = _hub_user_scope_badge
app.jinja_env.globals["format_file_size"] = hub_store.format_file_size


def _hub_db():
    conn = getattr(g, "_hub_db_conn", None)
    if conn is None:
        conn = hub_store.connect(app.config.get("HUB_DB"))
        g._hub_db_conn = conn
    return conn


@app.teardown_appcontext
def _close_hub_db(_exc):
    conn = getattr(g, "_hub_db_conn", None)
    if conn is not None:
        try:
            conn.close()
        except Exception:
            pass


def _hub_media_root():
    return hub_store.resolve_media_root(app.config.get("HUB_DB"), app.config.get("HUB_MEDIA_DIR"))


def _hub_public_base() -> str:
    from mhero_auth.heroclaw import public_base_url
    env_pub = (os.getenv("MHERO_PUBLIC_BASE_URL") or "").strip()
    if env_pub:
        return env_pub.rstrip("/")
    return public_base_url()


def _hub_sso_secret() -> str:
    return (
        _auth.cfg.sso_secret
        or _auth.cfg.session_secret
        or os.getenv("MHERO_AUTH_SSO_SECRET")
        or os.getenv("MHERO_AUTH_HUB_SESSION_SECRET")
        or os.getenv("MHERO_AUTH_SESSION_SECRET")
        or "hub-action-dev-secret-0000000000000000"
    )


def _wants_json() -> bool:
    return (
        request.headers.get("X-Requested-With", "").lower() == "xmlhttprequest"
        or "application/json" in (request.headers.get("Accept") or "").lower()
        or request.is_json
    )


def _app_entry_url(app_id: str) -> str:
    from mhero_auth.core import GATEWAY_PREFIX
    base = _hub_public_base()
    rev = {"report": "/report", "district": "/dms", "cleaner": "/timeout", "nss": "/nss",
           "contacts": "/contacts", "groups": "/segments", "accident": "/accident",
           "vip": "/vip", "heroclaw": "/heroclaw", "hub": ""}
    pfx = rev.get(app_id)
    if pfx is None:
        pfx = GATEWAY_PREFIX.get(app_id, "")
    return f"{base}{pfx}/" if pfx else f"{base}/"


def _send_heroclaw_card(
    *,
    phone: str = "",
    open_id: str = "",
    recipient_name: str = "",
    recipient_role: str = "",
    title: str = "",
    text: str = "",
    buttons: list[dict[str, str]] | None = None,
    scene: str = "",
    biz_key: str = "",
    event_type: str = "",
) -> bool:
    payload = {
        "phone": str(phone or "").strip(),
        "open_id": str(open_id or "").strip(),
        "recipient_name": str(recipient_name or "").strip(),
        "recipient_role": str(recipient_role or "").strip(),
        "title": str(title or "").strip(),
        "text": str(text or "").strip(),
        "buttons": list(buttons or []),
        "scene": str(scene or "").strip(),
        "biz_key": str(biz_key or "").strip(),
        "event_type": str(event_type or "").strip(),
    }
    custom = app.config.get("HEROCLAW_DISPATCHER")
    if custom is not None:
        try:
            custom(payload)
            return True
        except Exception:
            app.logger.exception("custom heroclaw dispatcher failed")
            return False
    try:
        from mhero_auth.heroclaw import HeroClawClient
        hc = HeroClawClient("hub")
        if not hc.enabled:
            return False
        hc.send_text(
            open_id=payload["open_id"],
            phone=payload["phone"],
            text=payload["text"],
            title=payload["title"],
            buttons=payload["buttons"] or None,
            scene=payload["scene"],
            recipient_name=payload["recipient_name"],
            recipient_role=payload["recipient_role"],
            biz_key=payload["biz_key"],
            event_type=payload["event_type"],
        )
        return True
    except Exception:
        app.logger.exception("heroclaw card dispatch failed")
        return False


def _session_effective_apps(sess) -> set[str]:
    from mhero_auth.policy import TEMPLATE_APP_IDS, policy_file_exists, resolve_effective_apps
    if sess is None:
        return set()
    if getattr(sess, "ga", False) or getattr(sess, "role", "") == "admin":
        return set(TEMPLATE_APP_IDS)
    pol_path = _active_policy_path()
    if policy_file_exists(pol_path):
        eff = resolve_effective_apps(
            getattr(sess, "name", ""),
            getattr(sess, "global_role", "") or getattr(sess, "role", "user"),
            global_admin=False,
            global_readonly_admin=bool(getattr(sess, "gr", False)),
            token_apps=getattr(sess, "apps", ()) or (),
            path=pol_path,
        )
        return {a for a in eff if a in TEMPLATE_APP_IDS}
    return {a for a in (getattr(sess, "apps", ()) or ()) if a in TEMPLATE_APP_IDS}


@app.context_processor
def _inject_nav_badges():
    sess = getattr(g, "mhero_session", None)
    pending_access = 0
    unread_anns = 0
    if sess is not None and getattr(sess, "via", "") == "session":
        try:
            conn = _hub_db()
            if getattr(sess, "role", "") == "admin" and getattr(sess, "ga", False):
                pending_access = hub_store.count_pending_access_requests(conn)
            role_for_ann = getattr(sess, "global_role", "") or getattr(sess, "role", "user")
            vis_unread = hub_store.list_visible_announcements(
                conn, username=getattr(sess, "name", ""), role=role_for_ann, only_unread=True, limit=99
            )
            unread_anns = len(vis_unread)
        except Exception:
            pass
    return {
        "hub_pending_access_count": pending_access,
        "hub_unread_ann_count": unread_anns,
    }


def _load_all_stores() -> list[dict[str, str]]:
    """Load standard store catalog (110 stores) for the store multi-picker in Permission Center."""
    stores_out: list[dict[str, str]] = []
    seen: set[str] = set()
    try:
        from mhero_auth.store_groups import list_stores as sg_list_stores
        for item in sg_list_stores() or []:
            if not isinstance(item, dict):
                continue
            code = str(item.get("store_code") or item.get("code") or "").strip().upper()
            name = str(item.get("store_name") or item.get("name") or "").strip()
            if not code or code in seen:
                continue
            seen.add(code)
            stores_out.append({
                "code": code,
                "name": name or code,
                "region": str(item.get("region") or "").strip(),
                "city": str(item.get("city") or "").strip(),
            })
    except Exception:
        pass
    if not stores_out:
        candidates = []
        env_p = (os.getenv("MHERO_CONTACTS_EXPORT_PATH") or "").strip()
        if env_p:
            candidates.append(Path(env_p))
        candidates.extend([
            Path("/home/ubuntu/m-hero-run/data/contacts/store_directory.json"),
            ROOT.parent / "m-hero-contacts" / "data" / "store_directory.json",
        ])
        for cand in candidates:
            if not cand.is_file():
                continue
            try:
                raw = json.loads(cand.read_text(encoding="utf-8"))
                for item in (raw.get("stores") or []) if isinstance(raw, dict) else []:
                    if not isinstance(item, dict):
                        continue
                    if str(item.get("status") or "active").lower() == "retired":
                        continue
                    code = str(item.get("code") or item.get("store_code") or "").strip().upper()
                    name = str(item.get("name") or item.get("store_name") or "").strip()
                    if not code or code in seen:
                        continue
                    seen.add(code)
                    stores_out.append({
                        "code": code,
                        "name": name or code,
                        "region": str(item.get("region") or "").strip(),
                        "city": str(item.get("city") or "").strip(),
                    })
                if stores_out:
                    break
            except Exception:
                continue
    stores_out.sort(key=lambda x: (x["region"], x["name"], x["code"]))
    return stores_out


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
    """Which system cards the current account may see. None = all (auth off, or neither require_app nor policy file enabled).
    Hub only hides cards; each app still enforces 403 itself."""
    if _auth.effective_mode() != "on":
        return None
    from mhero_auth.policy import policy_file_exists
    has_pol = policy_file_exists(_active_policy_path())
    if not _auth.cfg.require_app and not has_pol:
        return None
    s = getattr(g, "mhero_session", None)
    if s is None or s.via != "session":
        return None if s is not None else set()
    if s.ga:
        return None                 # global super admin: every system
    if has_pol:
        return set(s.apps)          # real-time effective apps from permissions-policy.json
    if getattr(s, "gr", False):
        return None                 # legacy mode without policy file: global read-only admin sees all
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
        if svc.get("no_probe"):
            local_states[idx] = False
            continue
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
        if svc.get("no_probe"):
            healthy = True
        elif idx in http_targets:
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
    sess = getattr(g, "mhero_session", None)
    home_announcements: list[dict] = []
    popup_announcements: list[dict] = []
    can_request_access = False
    if sess is not None and getattr(sess, "via", "") == "session":
        try:
            conn = _hub_db()
            role_for_ann = getattr(sess, "global_role", "") or getattr(sess, "role", "user")
            vis_anns = hub_store.list_visible_announcements(
                conn, username=getattr(sess, "name", ""), role=role_for_ann, limit=20
            )
            home_announcements = vis_anns[:5]
            popup_announcements = [a for a in vis_anns if not a.get("is_read") and a.get("require_popup")]
        except Exception:
            pass
        if not (getattr(sess, "role", "") == "admin" and getattr(sess, "ga", False)):
            from mhero_auth.policy import TEMPLATE_APP_IDS
            owned = _session_effective_apps(sess)
            can_request_access = len(set(TEMPLATE_APP_IDS) - owned) > 0

    def producer():
        try:
            svcs = probe_services()
            grouped = []
            for gk, glabel in _SERVICE_GROUPS:
                items = [s for s in svcs if s.get("group", "business") == gk]
                if items:
                    grouped.append({"key": gk, "label": glabel, "services": items})
            return render_template(
                "index_cards.html",
                services=svcs,
                service_groups=grouped,
                can_request_access=can_request_access,
            )
        except Exception:
            app.logger.exception("probe services failed")
            return render_template(
                "index_cards.html",
                services=[],
                service_groups=[],
                load_err=True,
                can_request_access=can_request_access,
            )

    return _streamed_page(
        "index.html",
        producer,
        home_announcements=home_announcements,
        popup_announcements=popup_announcements,
        can_request_access=can_request_access,
    )


# ---------------------------------------------------------------- 权限与账号管理（仅管理员；经 Casdoor 管理 API + permissions-policy.json）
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
    "self_password_otp": "验证码修改密码",
    "self_bind_phone": "绑定/更换手机号",
    "password_setup": "首次设置登录密码",
    "update_template": "更新角色权限模板",
    "update_binding": "更新账号权限与范围",
    "feishu_register": "自动注册",
    "approve_access": "审批通过权限申请",
    "reject_access": "驳回权限申请",
}
_ROLE_SCOPE_BADGE = {
    "admin": ("全国全读写", "processing"),
    "readonly_admin": ("全国只读", "default"),
    "supervisor": ("本区可写", "success"),
    "store": ("仅本店只读", "warning"),
    "user": ("仅汇总只读", "default"),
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


def _compute_account_scope(
    level: str,
    effective_regions: tuple[str, ...],
    store_codes: tuple[str, ...],
    store_names: tuple[str, ...],
) -> tuple[str, str, str]:
    """Return (scope_label, scope_tone, scope_title) for account directory display."""
    if level == "admin":
        return ("全国全读写", "processing", "全平台读写与系统配置权限")
    if level == "readonly_admin":
        return ("全国只读", "default", "全平台全量明细与配置只读，零写入")
    if level == "supervisor":
        if effective_regions:
            short = "、".join(effective_regions[:2]) + (f" 等 {len(effective_regions)} 区" if len(effective_regions) > 2 else "")
            return (f"{short}（本区可写）", "success", "可写区域：" + "、".join(effective_regions))
        return ("未绑定区域（只读）", "warning", "未绑定负责区域，当前仅具备全国只读权限")
    if level == "store":
        if len(store_codes) == 1:
            nm = (store_names[0] if store_names else store_codes[0]).replace("猛士汽车", "")
            return (f"{nm}（仅本店只读）", "warning", f"{store_codes[0]} {store_names[0] if store_names else ''}".strip())
        if len(store_codes) > 1:
            first_nm = (store_names[0] if store_names else store_codes[0]).replace("猛士汽车", "")
            return (f"{first_nm} 等 {len(store_codes)} 家门店（只读）", "warning", "、".join(store_names or store_codes))
        return ("未绑定门店", "error", "尚未绑定归属门店，请在编辑权限中绑定")
    return ("全国汇总只读", "default", "仅查看汇总指标与通讯录，禁止下钻单客明细")


def _acct_render(msg="", err="", status=200, **extra):
    from mhero_auth.accounts import LEVELS
    from mhero_auth.core import APP_IDS, APP_LABEL
    from mhero_auth.policy import (
        CANONICAL_REGIONS,
        DEFAULT_ROLE_TEMPLATES,
        TEMPLATE_APP_IDS,
        get_account_binding,
        get_role_template_apps,
        load_policy,
        lookup_contacts_supervisor_regions,
        normalize_regions,
        normalize_store_codes,
        policy_file_exists,
        resolve_effective_apps,
    )
    from mhero_auth.roles import APP_ROLE_LABEL, ROLES, ROLE_LABEL

    svc = get_account_service()
    admin_sess = _admin_actor()
    actor_name = admin_sess.name
    actor_display = _safe_display_name(actor_name, admin_sess.display, fallback="管理员")
    pol_path = _active_policy_path()
    has_pol = policy_file_exists(pol_path)
    pol_data = load_policy(pol_path if has_pol else "")

    role_templates_list = []
    template_apps_map: dict[str, list[str]] = {}
    for rk in ROLES:
        t_apps = list(get_role_template_apps(rk, pol_path if has_pol else ""))
        template_apps_map[rk] = t_apps
        scope_txt, scope_tone = _ROLE_SCOPE_BADGE.get(rk, ("", "default"))
        role_templates_list.append({
            "role": rk,
            "label": ROLE_LABEL.get(rk, rk),
            "apps": t_apps,
            "scope_label": scope_txt,
            "scope_tone": scope_tone,
            "locked": rk == "admin",
            "description": DEFAULT_ROLE_TEMPLATES.get(rk, {}).get("description", ""),
        })

    all_stores = _load_all_stores()
    store_name_map = {st["code"]: st["name"] for st in all_stores}

    ctx = dict(
        configured=svc is not None,
        rows=[],
        audit=[],
        msg=msg,
        err=err,
        late_err="",
        levels=LEVELS,
        roles_order=list(ROLES),
        role_label_map=dict(ROLE_LABEL),
        app_ids=APP_IDS,
        template_app_ids=list(TEMPLATE_APP_IDS),
        app_label=APP_LABEL,
        app_role_label=APP_ROLE_LABEL,
        role_templates=role_templates_list,
        template_apps_map=template_apps_map,
        canonical_regions=list(CANONICAL_REGIONS),
        all_stores=all_stores,
        actor=actor_name,
        actor_display=actor_display,
        require_app=_auth.cfg.require_app,
        confirm=None,
        boot_json="{}",
    )
    ctx.update(extra)

    def producer():
        if svc is not None:
            try:
                raw_rows = svc.snapshot()
                enriched_rows = []
                name_map: dict[str, str] = {}
                accounts_boot: dict[str, dict] = {}
                for row in raw_rows:
                    if not isinstance(row, dict):
                        continue
                    uname = str(row.get("name") or "").strip()
                    uname_low = uname.lower()
                    level = str(row.get("level") or "user")
                    disp = str(row.get("display") or "").strip()
                    is_ph = _is_phone_str(uname)
                    clean_disp = _safe_display_name(uname, disp, fallback="未命名账号")
                    if uname and clean_disp:
                        name_map[uname] = clean_disp
                        name_map[uname_low] = clean_disp

                    binding = get_account_binding(uname_low, pol_path) if has_pol else {
                        "regions": [], "store_codes": [], "use_template_apps": True, "custom_apps": []
                    }
                    explicit_regions = tuple(normalize_regions(binding.get("regions") or []))
                    contacts_regions = lookup_contacts_supervisor_regions(uname, clean_disp) if level == "supervisor" else ()
                    effective_regions = explicit_regions or contacts_regions
                    store_codes = tuple(normalize_store_codes(binding.get("store_codes") or []))
                    store_names = tuple(store_name_map.get(c, c) for c in store_codes)
                    use_template_apps = bool(binding.get("use_template_apps", True))
                    custom_apps = tuple(a for a in (binding.get("custom_apps") or []) if a in TEMPLATE_APP_IDS)

                    if level == "admin":
                        eff_apps = tuple(TEMPLATE_APP_IDS)
                    elif has_pol:
                        eff_apps = resolve_effective_apps(
                            uname_low,
                            level,
                            global_admin=False,
                            global_readonly_admin=(level == "readonly_admin"),
                            token_apps=row.get("apps") or (),
                            path=pol_path,
                        )
                    else:
                        eff_apps = tuple(a for a in (row.get("apps") or []) if a in TEMPLATE_APP_IDS) or tuple(template_apps_map.get(level, ()))

                    scope_label, scope_tone, scope_title = _compute_account_scope(
                        level, effective_regions, store_codes, store_names
                    )
                    app_roles = dict(row.get("app_roles") or {})
                    row_safe = {k: v for k, v in row.items() if k != "phone"}
                    enriched = {
                        **row_safe,
                        "is_phone": is_ph,
                        "display_label": clean_disp,
                        "level_label": ROLE_LABEL.get(level, level),
                        "explicit_regions": list(explicit_regions),
                        "contacts_regions": list(contacts_regions),
                        "effective_regions": list(effective_regions),
                        "store_codes": list(store_codes),
                        "store_names": list(store_names),
                        "use_template_apps": use_template_apps,
                        "custom_apps": list(custom_apps),
                        "effective_apps": list(eff_apps),
                        "scope_label": scope_label,
                        "scope_tone": scope_tone,
                        "scope_title": scope_title,
                        "app_roles": app_roles,
                    }
                    enriched_rows.append(enriched)
                    accounts_boot[uname] = {
                        "name": uname,
                        "display": clean_disp,
                        "level": level,
                        "disabled": bool(row.get("disabled")),
                        "is_self": uname == actor_name,
                        "explicit_regions": list(explicit_regions),
                        "contacts_regions": list(contacts_regions),
                        "effective_regions": list(effective_regions),
                        "store_codes": list(store_codes),
                        "use_template_apps": use_template_apps,
                        "custom_apps": list(custom_apps),
                        "effective_apps": list(eff_apps),
                        "app_roles": app_roles,
                    }
                ctx["rows"] = enriched_rows
                ctx["audit"] = _format_audit_rows(svc.recent_audit(30), name_map=name_map)
                ctx["boot_json"] = json.dumps(
                    {
                        "accounts": accounts_boot,
                        "templates": template_apps_map,
                        "stores": all_stores,
                        "appLabels": dict(APP_LABEL),
                        "roleLabels": dict(ROLE_LABEL),
                        "roleDescs": {k: v.get("description", "") for k, v in DEFAULT_ROLE_TEMPLATES.items()},
                    },
                    ensure_ascii=False,
                ).replace("</", "<\\/")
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


@app.post("/admin/accounts/template")
def accounts_save_template():
    actor = _admin_actor()
    if not actor:
        if _wants_json():
            return jsonify({"ok": False, "error": "需要以管理员身份登录"}), 403
        return Response("403 需要以管理员身份登录", 403, mimetype="text/plain; charset=utf-8")
    from mhero_auth.policy import TEMPLATE_APP_IDS, get_account_binding, save_role_template

    data_in = request.get_json(silent=True) if request.is_json else None
    if isinstance(data_in, dict):
        role = str(data_in.get("role") or "").strip()
        raw_apps = data_in.get("apps") or []
        selected = [a for a in raw_apps if a in TEMPLATE_APP_IDS]
    else:
        role = (request.form.get("role") or "").strip()
        selected = [a for a in request.form.getlist("apps") if a in TEMPLATE_APP_IDS]

    if role not in ("readonly_admin", "supervisor", "store", "user"):
        err_msg = "超级管理员模板已锁定全部系统，仅可编辑其余四类角色模板"
        if _wants_json():
            return jsonify({"ok": False, "error": err_msg}), 400
        return _acct_render(err=err_msg, status=400)
    pol_path = _writable_policy_path()
    try:
        save_role_template(pol_path, role, selected)
    except Exception as exc:
        err_msg = f"保存权限模板失败：{exc}"
        if _wants_json():
            return jsonify({"ok": False, "error": err_msg}), 400
        return _acct_render(err=err_msg, status=400)

    # 同步 Casdoor mhero-app-* 角色成员（仅跟随模板的同角色账号，最佳努力不阻断策略落盘）
    svc = get_account_service()
    synced_cnt = 0
    if svc is not None:
        target_apps = sorted(set(selected) | {"hub"})
        try:
            for row in svc.snapshot():
                if not isinstance(row, dict) or row.get("level") != role:
                    continue
                uname = str(row.get("name") or "").strip()
                if not uname:
                    continue
                binding = get_account_binding(uname, pol_path)
                if not binding.get("use_template_apps", True):
                    continue
                cur_apps = sorted(row.get("apps") or [])
                if cur_apps != target_apps and hasattr(svc, "set_apps"):
                    try:
                        svc.set_apps(actor.name, uname, target_apps)
                        synced_cnt += 1
                    except Exception:
                        pass
        except Exception:
            pass
        if hasattr(svc, "audit"):
            apps_zh = "、".join(_app_label(a) for a in selected) or "无"
            svc.audit(actor.name, "update_template", _role_label(role), f"默认系统：{apps_zh}（同步 {synced_cnt} 个账号）")

    ok_msg = f"已更新「{_role_label(role)}」权限模板（共 {len(selected)} 个系统）"
    if _wants_json():
        return jsonify({
            "ok": True,
            "message": ok_msg,
            "role": role,
            "apps": selected,
            "app_labels": [_app_label(a) for a in selected],
            "synced": synced_cnt,
        })
    return redirect("/admin/accounts?msg=" + urllib.parse.quote(ok_msg))


def _build_enriched_account_payload(svc, target_name: str, actor_name: str) -> dict | None:
    from mhero_auth.policy import (
        TEMPLATE_APP_IDS,
        get_account_binding,
        lookup_contacts_supervisor_regions,
        normalize_regions,
        normalize_store_codes,
        policy_file_exists,
        resolve_effective_apps,
    )
    from mhero_auth.roles import APP_ROLE_LABEL, ROLE_LABEL

    rows = [r for r in svc.snapshot() if isinstance(r, dict)]
    row = next((r for r in rows if str(r.get("name") or "").strip().lower() == target_name.lower()), None)
    if row is None:
        return None
    pol_path = _active_policy_path()
    has_pol = policy_file_exists(pol_path)
    all_stores = _load_all_stores()
    store_name_map = {st["code"]: st["name"] for st in all_stores}
    uname = str(row.get("name") or "").strip()
    uname_low = uname.lower()
    level = str(row.get("level") or "user")
    clean_disp = _safe_display_name(uname, str(row.get("display") or ""), fallback="未命名账号")
    binding = get_account_binding(uname_low, pol_path) if has_pol else {
        "regions": [], "store_codes": [], "use_template_apps": True, "custom_apps": []
    }
    explicit_regions = tuple(normalize_regions(binding.get("regions") or []))
    contacts_regions = lookup_contacts_supervisor_regions(uname, clean_disp) if level == "supervisor" else ()
    effective_regions = explicit_regions or contacts_regions
    store_codes = tuple(normalize_store_codes(binding.get("store_codes") or []))
    store_names = tuple(store_name_map.get(c, c) for c in store_codes)
    use_template_apps = bool(binding.get("use_template_apps", True))
    custom_apps = tuple(a for a in (binding.get("custom_apps") or []) if a in TEMPLATE_APP_IDS)
    if level == "admin":
        eff_apps = tuple(TEMPLATE_APP_IDS)
    elif has_pol:
        eff_apps = resolve_effective_apps(
            uname_low,
            level,
            global_admin=False,
            global_readonly_admin=(level == "readonly_admin"),
            token_apps=row.get("apps") or (),
            path=pol_path,
        )
    else:
        eff_apps = tuple(a for a in (row.get("apps") or []) if a in TEMPLATE_APP_IDS)
    scope_label, scope_tone, scope_title = _compute_account_scope(level, effective_regions, store_codes, store_names)
    app_roles = dict(row.get("app_roles") or {})
    return {
        "name": uname,
        "display": clean_disp,
        "is_phone": _is_phone_str(uname),
        "level": level,
        "level_label": ROLE_LABEL.get(level, level),
        "disabled": bool(row.get("disabled")),
        "need_update_password": bool(row.get("need_update_password")),
        "is_self": uname == actor_name,
        "explicit_regions": list(explicit_regions),
        "contacts_regions": list(contacts_regions),
        "effective_regions": list(effective_regions),
        "store_codes": list(store_codes),
        "store_names": list(store_names),
        "use_template_apps": use_template_apps,
        "custom_apps": list(custom_apps),
        "effective_apps": list(eff_apps),
        "effective_app_labels": [_app_label(a) for a in eff_apps if a in TEMPLATE_APP_IDS],
        "scope_label": scope_label,
        "scope_tone": scope_tone,
        "scope_title": scope_title,
        "app_roles": app_roles,
        "app_role_tags": [f"{_app_label(a)}：{APP_ROLE_LABEL.get(ro, ro)}" for a, ro in app_roles.items()],
    }


@app.post("/admin/accounts/binding")
def accounts_save_binding():
    actor = _admin_actor()
    if not actor:
        if _wants_json():
            return jsonify({"ok": False, "error": "需要以管理员身份登录"}), 403
        return Response("403 需要以管理员身份登录", 403, mimetype="text/plain; charset=utf-8")
    svc = get_account_service()
    if svc is None:
        if _wants_json():
            return jsonify({"ok": False, "error": "账号服务未配置"}), 400
        return _acct_render(err="账号服务未配置", status=400)

    from mhero_auth.accounts import AccountError
    from mhero_auth.casdoor_admin import CasdoorError
    from mhero_auth.policy import (
        TEMPLATE_APP_IDS,
        get_role_template_apps,
        normalize_regions,
        normalize_store_codes,
        save_account_binding,
    )
    from mhero_auth.roles import ROLES

    name = (request.form.get("name") or "").strip().lower()
    level = (request.form.get("level") or "").strip()
    if not name or level not in ROLES:
        if _wants_json():
            return jsonify({"ok": False, "error": "账号或角色参数无效"}), 400
        return _acct_render(err="账号或角色参数无效", status=400)

    try:
        rows = [r for r in svc.snapshot() if isinstance(r, dict)]
    except Exception as exc:
        err_msg = f"读取账号列表失败：{exc}"
        if _wants_json():
            return jsonify({"ok": False, "error": err_msg}), 502
        return _acct_render(err=err_msg, status=502)
    target = next((r for r in rows if str(r.get("name") or "").strip().lower() == name), None)
    if target is None:
        if _wants_json():
            return jsonify({"ok": False, "error": "未找到目标账号"}), 404
        return _acct_render(err="未找到目标账号", status=404)

    target_raw_name = str(target.get("name") or name)
    target_disp = _safe_display_name(target_raw_name, str(target.get("display") or ""), fallback="指定账号")
    cur_level = str(target.get("level") or "user")

    regions = normalize_regions(request.form.getlist("regions")) if level == "supervisor" else []
    store_codes = normalize_store_codes(request.form.getlist("store_codes")) if level == "store" else []
    use_template_apps = True if level == "admin" else ((request.form.get("use_template_apps") or "1") != "0")
    custom_apps = [] if (level == "admin" or use_template_apps) else [
        a for a in request.form.getlist("custom_apps") if a in TEMPLATE_APP_IDS
    ]

    pol_path = _writable_policy_path()
    try:
        if level != cur_level:
            try:
                svc.set_level(
                    actor.name,
                    target_raw_name,
                    level,
                    force_relogin=(_auth.cfg.login_mode != "feishu_otp"),
                )
            except TypeError:
                svc.set_level(actor.name, target_raw_name, level)
        save_account_binding(
            pol_path,
            name,
            regions=regions,
            store_codes=store_codes,
            use_template_apps=use_template_apps,
            custom_apps=custom_apps,
            global_role=level,
        )
        # 同步 Casdoor 系统准入角色（非 admin）
        if level != "admin" and hasattr(svc, "set_apps"):
            eff = list(get_role_template_apps(level, pol_path)) if use_template_apps else list(custom_apps)
            desired_apps = sorted(set(eff) | {"hub"})
            if sorted(target.get("apps") or []) != desired_apps:
                try:
                    svc.set_apps(actor.name, target_raw_name, desired_apps)
                except Exception:
                    pass
        # 可选单系统角色覆盖
        app_role_app = (request.form.get("app_role_app") or "").strip()
        app_role_val = (request.form.get("app_role_val") or "").strip()
        if app_role_app and level != "admin" and hasattr(svc, "set_app_role"):
            cur_ar = (target.get("app_roles") or {}).get(app_role_app, "")
            if cur_ar != app_role_val:
                svc.set_app_role(actor.name, target_raw_name, app_role_app, app_role_val)
    except AccountError as exc:
        if _wants_json():
            return jsonify({"ok": False, "error": str(exc)}), (exc.status if exc.status != 404 else 400)
        return _acct_render(err=str(exc), status=exc.status if exc.status != 404 else 400)
    except CasdoorError as exc:
        svc.audit(actor.name, "update_binding", target_raw_name, f"FAILED: {exc}", ok=False)
        if _wants_json():
            return jsonify({"ok": False, "error": f"保存账号权限失败：{exc}"}), 502
        return _acct_render(err=f"保存账号权限失败：{exc}", status=502)

    scope_parts = [f"角色：{_role_label(level)}"]
    if level == "supervisor":
        scope_parts.append("区域：" + ("、".join(regions) if regions else "自动跟随联络人"))
    elif level == "store":
        scope_parts.append(f"门店：{len(store_codes)} 家" if store_codes else "门店：未绑定")
    if level != "admin" and not use_template_apps:
        scope_parts.append("自定义系统：" + ("、".join(_app_label(a) for a in custom_apps) or "无"))
    if hasattr(svc, "audit"):
        svc.audit(actor.name, "update_binding", target_raw_name, "；".join(scope_parts))
    ok_msg = f"已更新「{target_disp}」的权限与数据范围"
    if _wants_json():
        return jsonify({
            "ok": True,
            "message": ok_msg,
            "account": _build_enriched_account_payload(svc, target_raw_name, actor.name),
        })
    return redirect("/admin/accounts?msg=" + urllib.parse.quote(ok_msg))


@app.post("/admin/accounts/toggle-disabled")
def accounts_toggle_disabled():
    actor = _admin_actor()
    if not actor:
        return jsonify({"ok": False, "error": "需要以管理员身份登录"}), 403
    svc = get_account_service()
    if svc is None:
        return jsonify({"ok": False, "error": "账号服务未配置"}), 400
    payload = request.get_json(silent=True) or request.form.to_dict()
    name = str(payload.get("name") or "").strip().lower()
    want_disabled = str(payload.get("disabled") or "").strip().lower() in ("1", "true", "yes")
    if not name:
        return jsonify({"ok": False, "error": "缺少目标账号参数"}), 400
    from mhero_auth.accounts import AccountError
    from mhero_auth.casdoor_admin import CasdoorError
    try:
        rows = [r for r in svc.snapshot() if isinstance(r, dict)]
        target = next((r for r in rows if str(r.get("name") or "").strip().lower() == name), None)
        raw_name = str((target or {}).get("name") or name)
        disp = _safe_display_name(raw_name, str((target or {}).get("display") or ""), fallback="指定账号")
        svc.set_disabled(actor.name, raw_name, want_disabled)
    except AccountError as exc:
        return jsonify({"ok": False, "error": str(exc)}), (exc.status if exc.status != 404 else 400)
    except CasdoorError as exc:
        svc.audit(actor.name, "set_disabled", name, f"FAILED: {exc}", ok=False)
        return jsonify({"ok": False, "error": f"操作失败：{exc}"}), 502
    verb = "停用" if want_disabled else "启用"
    return jsonify({
        "ok": True,
        "message": f"已{verb}账号「{disp}」",
        "disabled": want_disabled,
        "account": _build_enriched_account_payload(svc, raw_name, actor.name),
    })


def _form_params() -> tuple[str, dict]:
    f = request.form
    action = f.get("action", "")
    p = {
        "name": (f.get("name") or "").strip().lower(),
        "display": (f.get("display") or "").strip(),
        "password": f.get("password", ""),
        "level": f.get("level", ""),
        "apps": sorted(f.getlist("apps")),
        "disabled": f.get("disabled", ""),
        "app": f.get("app", ""),
        "app_role": f.get("app_role", ""),
        "regions": sorted(x.strip() for x in f.getlist("regions") if x.strip()),
        "store_codes": sorted(x.strip().upper() for x in f.getlist("store_codes") if x.strip()),
    }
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
        if _wants_json():
            return jsonify({"ok": False, "error": "需要以管理员身份登录"}), 403
        return Response("403 需要以管理员身份登录", 403, mimetype="text/plain; charset=utf-8")
    svc = get_account_service()
    action, p = _form_params()
    if svc is None or action not in _ACTIONS or not p["name"]:
        if _wants_json():
            return jsonify({"ok": False, "error": "请求无效或账号服务未配置"}), 400
        return _acct_render(err="请求无效或账号服务未配置", status=400)
    from mhero_auth.accounts import AccountError, check_password
    try:
        if action in ("create", "reset_password"):
            check_password(p["name"], p["password"])
    except AccountError as exc:
        if _wants_json():
            return jsonify({"ok": False, "error": str(exc)}), 400
        return _acct_render(err=str(exc), status=400)
    token = svc.make_token(actor.name, action, p)
    apps_zh = "、".join(_app_label(a) for a in p["apps"]) or "无"
    target_label = _safe_display_name(p["name"], p["display"], fallback="指定账号")
    extra_scope = ""
    if action == "create":
        if p["level"] == "supervisor" and p.get("regions"):
            extra_scope = f"，负责区域：{'、'.join(p['regions'])}"
        elif p["level"] == "store" and p.get("store_codes"):
            extra_scope = f"，绑定门店：{len(p['store_codes'])} 家"
    summary = {"create": f"新建账号「{target_label}」，身份 {_role_label(p['level'])}{extra_scope}，系统：{apps_zh}。初始密码由你设定，首次登录强制改密。",
               "reset_password": f"为「{target_label}」设定新密码；对方旧登录立即作废，下次登录必须改密。",
               "set_level": f"把「{target_label}」的身份改为 {_role_label(p['level'])}；对方需要重新登录。",
               "set_apps": f"把「{target_label}」可访问的系统改为：{apps_zh}；对方需要重新登录。",
               "set_app_role": f"把「{target_label}」在「{_app_label(p['app'])}」里的角色设为：{_role_label(p['app_role'])}；对方需要重新登录。",
               "set_disabled": f"{'停用' if p['disabled'] == '1' else '启用'}账号「{target_label}」；{'对方登录立即作废。' if p['disabled'] == '1' else ''}"}[action]
    confirm_obj = {"action": action, "title": _ACTIONS[action], "summary": summary, "params": p, "token": token}
    if _wants_json():
        return jsonify({"ok": True, "confirm": confirm_obj})
    return _acct_render(confirm=confirm_obj)


@app.post("/admin/accounts/execute")
def accounts_execute():
    actor = _admin_actor()
    if not actor:
        if _wants_json():
            return jsonify({"ok": False, "error": "需要以管理员身份登录"}), 403
        return Response("403 需要以管理员身份登录", 403, mimetype="text/plain; charset=utf-8")
    svc = get_account_service()
    action, p = _form_params()
    if svc is None or action not in _ACTIONS or not svc.check_token(request.form.get("token", ""), actor.name, action, p):
        if svc is not None:
            svc.audit(actor.name, action or "?", p["name"], "DENIED: 确认已过期或被篡改", ok=False)
        if _wants_json():
            return jsonify({"ok": False, "error": "确认已过期或内容被改动，请重新操作"}), 400
        return _acct_render(err="确认已过期或内容被改动，请重新操作", status=400)
    from mhero_auth.accounts import AccountError
    from mhero_auth.casdoor_admin import CasdoorError
    from mhero_auth.policy import TEMPLATE_APP_IDS, get_role_template_apps, normalize_regions, normalize_store_codes, save_account_binding
    try:
        if action == "create":
            create_apps = list(p["apps"])
            if not create_apps and p["level"] != "admin":
                create_apps = sorted(set(get_role_template_apps(p["level"], _active_policy_path())) | {"hub"})
            svc.create(actor.name, p["name"], p["display"], p["password"], p["level"], create_apps)
            # 保存区域 / 门店绑定及模板跟随策略
            pol_active = _active_policy_path()
            regs = normalize_regions(p.get("regions") or []) if p["level"] == "supervisor" else []
            scodes = normalize_store_codes(p.get("store_codes") or []) if p["level"] == "store" else []
            if pol_active or regs or scodes:
                pol_path = _writable_policy_path()
                tpl_apps = set(get_role_template_apps(p["level"], pol_path))
                chosen_biz_apps = [a for a in create_apps if a in TEMPLATE_APP_IDS]
                use_tpl = True if (p["level"] == "admin" or set(chosen_biz_apps) == tpl_apps or not chosen_biz_apps) else False
                try:
                    save_account_binding(
                        pol_path,
                        p["name"],
                        regions=regs,
                        store_codes=scodes,
                        use_template_apps=use_tpl,
                        custom_apps=[] if use_tpl else chosen_biz_apps,
                    )
                except Exception:
                    pass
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
        if _wants_json():
            return jsonify({"ok": False, "error": str(exc)}), (exc.status if exc.status != 404 else 400)
        return _acct_render(err=str(exc), status=exc.status if exc.status != 404 else 400)
    except CasdoorError as exc:
        svc.audit(actor.name, action, p["name"], f"FAILED: {exc}", ok=False)
        if _wants_json():
            return jsonify({"ok": False, "error": f"账号操作失败：{exc}"}), 502
        return _acct_render(err=f"账号操作失败：{exc}", status=502)
    target_label = _safe_display_name(p["name"], p["display"], fallback="指定账号")
    ok_msg = f"已完成：{_ACTIONS[action]}（{target_label}）"
    if _wants_json():
        return jsonify({
            "ok": True,
            "message": ok_msg,
            "action": action,
            "account": _build_enriched_account_payload(svc, p["name"], actor.name),
        })
    return redirect("/admin/accounts?msg=" + urllib.parse.quote(ok_msg))


def _self_session():
    s = getattr(g, "mhero_session", None)
    if s is None or s.via != "session":
        return None
    return s


def _account_render(msg="", err="", status=200):
    from mhero_auth.policy import TEMPLATE_APP_IDS
    s = _self_session()
    is_ph = _is_phone_str(s.name)
    is_internal = is_ph or str(s.name or "").startswith("fs_")
    has_bound_phone = is_ph
    svc = get_account_service()
    if svc is not None and hasattr(svc, "get_account_phone"):
        try:
            has_bound_phone = bool(svc.get_account_phone(s.name))
        except Exception:
            has_bound_phone = is_ph
    display_name = _safe_display_name(s.name, s.display, fallback="用户")
    scope_lbl, scope_tone, _ = _compute_account_scope(
        s.role,
        tuple(getattr(s, "regions", ()) or ()),
        tuple(getattr(s, "store_codes", ()) or ()),
        tuple(getattr(s, "store_names", ()) or ()),
    )
    eff_ids = list(TEMPLATE_APP_IDS) if s.ga else [a for a in (getattr(s, "apps", ()) or ()) if a in TEMPLATE_APP_IDS]
    # 严禁向模板透传任何手机号数字或内部 fs_* 账号名
    visible_name = "" if is_internal else s.name
    resp = Response(
        render_template(
            "account.html",
            display=display_name,
            name=visible_name,
            is_phone_account=is_internal,
            is_internal_account=is_internal,
            has_bound_phone=has_bound_phone,
            role=s.role,
            role_label=_hub_role_label(s.role),
            scope_label=scope_lbl,
            scope_tone=scope_tone,
            effective_app_labels=[_app_label(a) for a in eff_ids],
            login_mode=_auth.cfg.login_mode,
            msg=msg,
            err=err,
        ),
        status=status,
        mimetype="text/html",
    )
    resp.headers["Cache-Control"] = "no-store"
    return resp


# ---------------------------------------------------------------- 统一飞书验证码登录（feishu_otp 模式，挂载于 /_auth/* 零 Nginx 冲突）
_otp_store_singleton = None
_LOGOUT_CLEAR_COOKIES = (
    "mh_sso",
    "mh_hub",
    "mh_contacts",
    "mh_heroclaw",
    "mh_groups",
    "mh_nss",
    "mh_cleaner",
    "mh_accident",
    "mh_vip",
    "mh_district",
    "mh_reportdb",
    "reportdb_session",
)


def _get_otp_store():
    global _otp_store_singleton
    if app.config.get("OTP_STORE") is not None:
        return app.config["OTP_STORE"]
    if _otp_store_singleton is None:
        from mhero_auth.otp import OtpStore, otp_store_path
        sec = _auth.cfg.sso_secret or _auth.cfg.session_secret or "hub-dev-otp-secret-0000000000000000"
        p = app.config.get("OTP_FILE") or otp_store_path(overrides_file=_auth.cfg.overrides_file or None)
        _otp_store_singleton = OtpStore(sec, p)
    return _otp_store_singleton


def _client_ip() -> str:
    for hdr in ("CF-Connecting-IP", "X-Forwarded-For", "X-Real-IP"):
        val = (request.headers.get(hdr) or "").split(",")[0].strip()
        if val:
            return val
    return str(request.remote_addr or "")


def _current_req_host() -> str:
    raw = (request.headers.get("X-Forwarded-Host") or request.headers.get("Host") or "").split(",")[0].strip()
    return raw.split("/")[0].split(":")[0].lower()


def _is_https_request() -> bool:
    if _auth.cfg.cookie_secure:
        return True
    proto = (request.headers.get("X-Forwarded-Proto") or "").split(",")[0].strip().lower()
    if proto == "https":
        return True
    return request.is_secure


def _resolve_post_login_redirect(raw_next: str, sso_payload: dict) -> str:
    from mhero_auth.core import is_allowed_return_url, mint_sso_ticket
    nxt = str(raw_next or "").strip()
    if not nxt:
        return "/"
    if nxt.startswith("/") and not nxt.startswith("//") and "\\" not in nxt and not nxt.startswith("/_auth"):
        return nxt
    if is_allowed_return_url(nxt, extra_hosts=_auth.cfg.allowed_return_hosts):
        parsed = urllib.parse.urlsplit(nxt)
        target_host = (parsed.hostname or "").lower()
        target_path = (parsed.path or "/") + (("?" + parsed.query) if parsed.query else "")
        if target_host == _current_req_host():
            return target_path if not target_path.startswith("/_auth") else "/"
        sso_sec = _auth.cfg.sso_secret or _auth.cfg.session_secret
        tkt = mint_sso_ticket(sso_sec, {**sso_payload, "next": target_path}, ttl=60, now=_auth.cfg.clock())
        return f"{parsed.scheme}://{parsed.netloc}/_auth/callback?ticket={urllib.parse.quote(tkt, safe='')}"
    return "/"


def _send_otp_via_heroclaw(phone: str, code: str, ttl_minutes: int = 5, *, scene: str = "login") -> tuple[int, dict]:
    custom_sender = app.config.get("OTP_SENDER")
    if custom_sender is not None:
        import inspect
        try:
            sig = inspect.signature(custom_sender)
            accepts_scene = (
                "scene" in sig.parameters
                or any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())
            )
        except (TypeError, ValueError):
            accepts_scene = False
        if accepts_scene:
            return custom_sender(phone, code, ttl_minutes, scene=scene)
        return custom_sender(phone, code, ttl_minutes)
    hc_url = (os.getenv("MHERO_HEROCLAW_URL") or "http://127.0.0.1:9017").strip().rstrip("/")
    hc_tok = (os.getenv("MHERO_HEROCLAW_TOKEN") or "").strip()
    headers = {"Content-Type": "application/json; charset=utf-8"}
    if hc_tok:
        headers["Authorization"] = f"Bearer {hc_tok}"
    body = json.dumps({"phone": phone, "code": code, "ttl_minutes": ttl_minutes, "scene": scene}).encode("utf-8")
    req = urllib.request.Request(f"{hc_url}/api/v1/auth/send-otp", data=body, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=15.0) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            return int(resp.status), (json.loads(raw) if raw.strip() else {"ok": True})
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        try:
            parsed = json.loads(raw) if raw.strip() else {}
        except Exception:
            parsed = {}
        return int(exc.code), parsed if isinstance(parsed, dict) else {"ok": False, "message": "验证码发送失败，请稍后重试"}
    except Exception:
        return 502, {"ok": False, "error": "heroclaw_unreachable", "message": "验证码服务暂时不可用，请稍后重试"}


_FEISHU_STATE_COOKIE = "mh_feishu_st"
_FEISHU_STATE_PREFIX = "mhero_feishu_st_v1"
_FEISHU_STATE_TTL = 600


def _feishu_oauth_credentials() -> tuple[str, str]:
    cfg_id = str(app.config.get("FEISHU_OAUTH_APP_ID") or "").strip()
    cfg_sec = str(app.config.get("FEISHU_OAUTH_APP_SECRET") or "").strip()
    if cfg_id and cfg_sec:
        return cfg_id, cfg_sec
    for id_k, sec_k in (
        ("HEROCLAW_FEISHU_APP_ID", "HEROCLAW_FEISHU_APP_SECRET"),
        ("MHERO_FEISHU_APP_ID", "MHERO_FEISHU_APP_SECRET"),
        ("FEISHU_APP_ID", "FEISHU_APP_SECRET"),
    ):
        aid = (os.getenv(id_k) or "").strip()
        sec = (os.getenv(sec_k) or "").strip()
        if aid and sec:
            return aid, sec
    return "", ""


def _hub_gateway_base() -> str:
    from mhero_auth.core import GATEWAY_HOST
    raw_host = (request.headers.get("X-Forwarded-Host") or request.headers.get("Host") or "").split(",")[0].strip()
    host_only = raw_host.split("/")[0].split(":")[0].lower()
    if host_only == GATEWAY_HOST:
        return f"https://{GATEWAY_HOST}"
    if raw_host and host_only not in ("", "localhost", "127.0.0.1"):
        scheme = "https" if _is_https_request() else (request.scheme or "http")
        return f"{scheme}://{raw_host}".rstrip("/")
    base_cfg = (os.getenv("MHERO_AUTH_BASE_URL") or os.getenv("MHERO_PUBLIC_BASE_URL") or "").strip().rstrip("/")
    if base_cfg:
        return base_cfg
    scheme = "https" if _is_https_request() else "http"
    return f"{scheme}://{raw_host or '127.0.0.1:9004'}".rstrip("/")


def _normalize_cn_mobile(raw) -> str:
    digits = "".join(ch for ch in str(raw or "") if ch.isdigit())
    if digits.startswith("86") and len(digits) == 13:
        digits = digits[2:]
    return digits if (len(digits) == 11 and digits.startswith("1")) else ""


def _b64e(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode("ascii")


def _b64d(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def _sign_feishu_state(payload: dict) -> str:
    sec = _hub_sso_secret()
    body = _b64e(json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8"))
    mac = hmac.new(sec.encode("utf-8"), (_FEISHU_STATE_PREFIX + "." + body).encode("utf-8"), hashlib.sha256).digest()
    return body + "." + _b64e(mac)


def _verify_feishu_state(token: str) -> dict | None:
    if not token or "." not in token:
        return None
    sec = _hub_sso_secret()
    try:
        body, mac = token.rsplit(".", 1)
        exp_mac = hmac.new(sec.encode("utf-8"), (_FEISHU_STATE_PREFIX + "." + body).encode("utf-8"), hashlib.sha256).digest()
        if not hmac.compare_digest(_b64e(exp_mac), mac):
            return None
        data = json.loads(_b64d(body).decode("utf-8"))
        if not isinstance(data, dict):
            return None
        if float(data.get("exp") or 0) < _auth.cfg.clock():
            return None
        return data
    except Exception:
        return None


def _build_feishu_state_cookie(val: str, max_age: int, *, secure: bool) -> str:
    parts = [
        f"{_FEISHU_STATE_COOKIE}={val}",
        "Path=/_auth",
        "HttpOnly",
        "SameSite=Lax",
        f"Max-Age={int(max_age)}",
    ]
    if secure:
        parts.append("Secure")
    return "; ".join(parts)


def _is_feishu_webview() -> bool:
    ua = request.headers.get("User-Agent") or ""
    return ("Lark/" in ua) or ("Feishu/" in ua)


def _safe_next_param(raw_next: str) -> str:
    nxt = str(raw_next or "").strip()
    if not nxt:
        return "/"
    if nxt.startswith("/") and not nxt.startswith("//") and "\\" not in nxt and not nxt.startswith("/_auth"):
        return nxt
    from mhero_auth.core import is_allowed_return_url
    if is_allowed_return_url(nxt, extra_hosts=_auth.cfg.allowed_return_hosts):
        return nxt
    return "/"


def _build_sso_session_payload(acct: dict, *, need_password_setup: bool | None = None) -> dict:
    now = _auth.cfg.clock()
    life = int(_auth.cfg.session_hours * 3600)
    role = str(acct.get("level") or "user")
    npw = bool(acct.get("need_password_setup") if need_password_setup is None else need_password_setup)
    return {
        "sub": str(acct["name"]),
        "name": str(acct["name"]),
        "dn": str(acct.get("display") or acct["name"]),
        "em": str(acct.get("email") or ""),
        "role": role,
        "ga": (role == "admin"),
        "gr": (role == "readonly_admin"),
        "ap": list(acct.get("apps") or ()),
        "iat": now,
        "exp": now + life,
        "rv": 0.0,
        "npw": npw,
    }


def _set_password_redirect_url(raw_next: str) -> str:
    safe_nxt = _safe_next_param(raw_next)
    if safe_nxt and safe_nxt != "/":
        return "/_auth/set-password?" + urllib.parse.urlencode({"next": safe_nxt})
    return "/_auth/set-password"


def _attach_sso_cookies(resp, sso_payload: dict) -> None:
    from mhero_auth.core import build_sso_cookie, sign_sso_token
    life = int(_auth.cfg.session_hours * 3600)
    sso_sec = _auth.cfg.sso_secret or _auth.cfg.session_secret
    sso_tok = sign_sso_token(sso_sec, sso_payload)
    hub_tok = _auth._sign({**sso_payload, "app": "hub"})
    is_sec = _is_https_request()
    resp.headers.add(
        "Set-Cookie",
        build_sso_cookie(sso_tok, secure=is_sec, max_age=life, cookie_name=_auth.cfg.sso_cookie_name, domain=_auth.cfg.cookie_domain),
    )
    resp.headers.add("Set-Cookie", _auth._cookie(_auth.cfg.cookie_name, hub_tok, life))


def _exchange_feishu_oauth_token(app_id: str, app_secret: str, code: str, redirect_uri: str) -> str:
    custom = app.config.get("FEISHU_TOKEN_EXCHANGER")
    if custom is not None:
        return str(custom(app_id, app_secret, code, redirect_uri) or "").strip()
    body = json.dumps(
        {
            "grant_type": "authorization_code",
            "client_id": app_id,
            "client_secret": app_secret,
            "code": code,
            "redirect_uri": redirect_uri,
        }
    ).encode("utf-8")
    req = urllib.request.Request(
        "https://open.feishu.cn/open-apis/authen/v2/oauth/token",
        data=body,
        headers={"Content-Type": "application/json; charset=utf-8"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=12.0) as resp:
        parsed = json.loads(resp.read().decode("utf-8", errors="replace") or "{}")
    if isinstance(parsed, dict):
        code_val = parsed.get("code")
        if code_val not in (None, 0, "0"):
            raise RuntimeError(str(parsed.get("error_description") or parsed.get("msg") or "飞书授权换取令牌失败"))
        tok = str(parsed.get("access_token") or ((parsed.get("data") or {}).get("access_token") if isinstance(parsed.get("data"), dict) else "") or "").strip()
        if tok:
            return tok
    raise RuntimeError("飞书未返回有效访问令牌")


def _fetch_feishu_oauth_userinfo(access_token: str) -> dict:
    custom = app.config.get("FEISHU_USERINFO_FETCHER")
    if custom is not None:
        res = custom(access_token)
        return dict(res) if isinstance(res, dict) else {}
    req = urllib.request.Request(
        "https://open.feishu.cn/open-apis/authen/v1/user_info",
        headers={"Authorization": f"Bearer {access_token}"},
        method="GET",
    )
    with urllib.request.urlopen(req, timeout=12.0) as resp:
        parsed = json.loads(resp.read().decode("utf-8", errors="replace") or "{}")
    if not isinstance(parsed, dict):
        raise RuntimeError("飞书用户信息格式无效")
    code_val = parsed.get("code")
    if code_val not in (None, 0, "0"):
        raise RuntimeError(str(parsed.get("msg") or "读取飞书用户信息失败"))
    data = parsed.get("data") if isinstance(parsed.get("data"), dict) else parsed
    return {
        "open_id": str(data.get("open_id") or "").strip(),
        "name": str(data.get("name") or data.get("en_name") or "").strip(),
        "mobile": _normalize_cn_mobile(data.get("mobile") or ""),
    }


def _resolve_open_id_via_heroclaw(open_id: str, feishu_name: str, candidate_phones: list[str]) -> str:
    custom = app.config.get("OPENID_RESOLVER")
    if custom is not None:
        res = custom(open_id, feishu_name, candidate_phones)
        if isinstance(res, dict):
            return _normalize_cn_mobile(res.get("phone") or "")
        return _normalize_cn_mobile(res or "")
    hc_url = (os.getenv("MHERO_HEROCLAW_URL") or "http://127.0.0.1:9017").strip().rstrip("/")
    hc_tok = (os.getenv("MHERO_HEROCLAW_TOKEN") or "").strip()
    headers = {"Content-Type": "application/json; charset=utf-8"}
    if hc_tok:
        headers["Authorization"] = f"Bearer {hc_tok}"
    body = json.dumps(
        {
            "open_id": open_id,
            "name": feishu_name,
            "candidate_phones": list(candidate_phones),
        },
        ensure_ascii=False,
    ).encode("utf-8")
    req = urllib.request.Request(f"{hc_url}/api/v1/auth/resolve-open-id", data=body, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=8.0) as resp:
            parsed = json.loads(resp.read().decode("utf-8", errors="replace") or "{}")
            if isinstance(parsed, dict) and parsed.get("ok") and parsed.get("phone"):
                return _normalize_cn_mobile(parsed.get("phone"))
    except Exception:
        pass
    return ""


def _feishu_login_fail_redirect(err_msg: str, next_url: str = ""):
    params: dict[str, str] = {"manual": "1", "err": str(err_msg or "飞书登录失败，请重试或改用验证码登录")[:160]}
    safe_nxt = _safe_next_param(next_url) if next_url else ""
    if safe_nxt and safe_nxt != "/":
        params["next"] = safe_nxt
    resp = redirect("/_auth/login?" + urllib.parse.urlencode(params), code=302)
    resp.headers["Cache-Control"] = "no-store"
    resp.headers.add("Set-Cookie", _build_feishu_state_cookie("", 0, secure=_is_https_request()))
    return resp


@app.get("/_auth/login")
def otp_login_page():
    raw_next = (request.args.get("next") or "/").strip()
    sess = _self_session()
    if sess is not None:
        if getattr(sess, "need_password_setup", False):
            return redirect(_set_password_redirect_url(raw_next), code=302)
        sso_payload = {
            "sub": sess.sub or sess.name,
            "name": sess.name,
            "dn": sess.display or sess.name,
            "em": sess.email or "",
            "role": sess.global_role or sess.role,
            "ga": bool(sess.ga),
            "gr": bool(sess.gr),
            "ap": list(sess.apps or ()),
            "iat": sess.iat or _auth.cfg.clock(),
            "exp": sess.exp or (_auth.cfg.clock() + _auth.cfg.session_hours * 3600),
            "rv": 0.0,
            "npw": False,
        }
        return redirect(_resolve_post_login_redirect(raw_next, sso_payload), code=302)

    app_id, app_secret = _feishu_oauth_credentials()
    feishu_oauth_enabled = bool(app_id and app_secret)
    initial_err = (request.args.get("err") or "").strip()[:160]
    raw_mode = (request.args.get("mode") or "").strip().lower()
    initial_mode = "password" if raw_mode == "password" else "otp"
    safe_next = _safe_next_param(raw_next)
    feishu_login_url = "/_auth/feishu/login" + (
        ("?" + urllib.parse.urlencode({"next": safe_next})) if safe_next and safe_next != "/" else ""
    )

    resp = Response(
        render_template(
            "login_otp.html",
            next_url=safe_next,
            feishu_oauth_enabled=feishu_oauth_enabled,
            feishu_login_url=feishu_login_url,
            initial_err=initial_err,
            initial_mode=initial_mode,
        ),
        mimetype="text/html",
    )
    resp.headers["Cache-Control"] = "no-store"
    return resp


@app.get("/_auth/feishu/login")
def feishu_oauth_login():
    raw_next = _safe_next_param((request.args.get("next") or "/").strip())
    app_id, app_secret = _feishu_oauth_credentials()
    if not (app_id and app_secret):
        return _feishu_login_fail_redirect("飞书一键登录暂未启用，请使用验证码登录", raw_next)

    state_nonce = secrets.token_urlsafe(24)
    st_cookie_val = _sign_feishu_state(
        {"st": state_nonce, "next": raw_next, "exp": _auth.cfg.clock() + _FEISHU_STATE_TTL}
    )
    redirect_uri = f"{_hub_gateway_base()}/_auth/feishu/callback"
    auth_url = "https://accounts.feishu.cn/open-apis/authen/v1/authorize?" + urllib.parse.urlencode(
        {
            "client_id": app_id,
            "redirect_uri": redirect_uri,
            "response_type": "code",
            "state": state_nonce,
        }
    )
    resp = redirect(auth_url, code=302)
    resp.headers["Cache-Control"] = "no-store"
    resp.headers.add(
        "Set-Cookie",
        _build_feishu_state_cookie(st_cookie_val, _FEISHU_STATE_TTL, secure=_is_https_request()),
    )
    return resp


@app.get("/_auth/feishu/callback")
def feishu_oauth_callback():
    from mhero_auth.accounts import AccountError
    from mhero_auth.casdoor_admin import CasdoorError

    err_param = (request.args.get("error") or "").strip()
    if err_param:
        return _feishu_login_fail_redirect("已取消飞书登录，您可以重新授权或改用验证码登录")

    code = (request.args.get("code") or "").strip()
    state = (request.args.get("state") or "").strip()
    raw_cookie = (request.cookies.get(_FEISHU_STATE_COOKIE) or "").strip()
    st_data = _verify_feishu_state(raw_cookie)
    if st_data is None or not state or not hmac.compare_digest(str(st_data.get("st") or ""), state):
        return _feishu_login_fail_redirect("登录状态校验失败或已过期，请重新点击飞书登录")

    raw_next = _safe_next_param(str(st_data.get("next") or "/"))
    if not code:
        return _feishu_login_fail_redirect("未获取到飞书登录授权码，请重试", raw_next)

    app_id, app_secret = _feishu_oauth_credentials()
    if not (app_id and app_secret):
        return _feishu_login_fail_redirect("飞书登录服务暂未配置，请改用验证码登录", raw_next)

    redirect_uri = f"{_hub_gateway_base()}/_auth/feishu/callback"
    try:
        access_token = _exchange_feishu_oauth_token(app_id, app_secret, code, redirect_uri)
        user_info = _fetch_feishu_oauth_userinfo(access_token)
    except Exception:
        app.logger.exception("feishu oauth token/userinfo exchange failed")
        return _feishu_login_fail_redirect("飞书授权校验失败，请重试或改用验证码登录", raw_next)

    open_id = str(user_info.get("open_id") or "").strip()
    feishu_name = str(user_info.get("name") or "").strip()
    mobile = _normalize_cn_mobile(user_info.get("mobile") or "")
    if not open_id:
        return _feishu_login_fail_redirect("未能识别您的飞书账号信息，请改用验证码登录", raw_next)

    svc = get_account_service()
    if svc is None:
        return _feishu_login_fail_redirect("账号服务暂不可用，请联系管理员", raw_next)

    candidate_phone = ""
    if not mobile:
        candidates: list[str] = []
        if feishu_name:
            try:
                for u in svc.c.list_users():
                    if not isinstance(u, dict):
                        continue
                    disp = str(u.get("displayName") or "").strip()
                    if disp != feishu_name:
                        continue
                    for raw_p in (u.get("name"), u.get("phone")):
                        d = _normalize_cn_mobile(raw_p)
                        if d and d not in candidates:
                            candidates.append(d)
            except Exception:
                pass
        candidate_phone = _resolve_open_id_via_heroclaw(open_id, feishu_name, candidates)

    try:
        acct = svc.register_or_load_feishu_oauth_user(
            open_id,
            feishu_name,
            mobile=mobile,
            candidate_phone=candidate_phone,
            policy_file=_active_policy_path(),
        )
    except AccountError as exc:
        if exc.status == 403:
            feishu_login_url = "/_auth/feishu/login" + (
                ("?" + urllib.parse.urlencode({"next": raw_next})) if raw_next and raw_next != "/" else ""
            )
            resp = Response(
                render_template(
                    "login_otp.html",
                    next_url=raw_next,
                    feishu_oauth_enabled=True,
                    feishu_login_url=feishu_login_url,
                    initial_err=str(exc),
                ),
                status=403,
                mimetype="text/html",
            )
            resp.headers["Cache-Control"] = "no-store"
            resp.headers.add("Set-Cookie", _build_feishu_state_cookie("", 0, secure=_is_https_request()))
            return resp
        return _feishu_login_fail_redirect(str(exc), raw_next)
    except CasdoorError:
        return _feishu_login_fail_redirect("账号服务暂时不可用，请稍后重试", raw_next)

    need_pw = bool(acct.get("need_password_setup"))
    sso_payload = _build_sso_session_payload(acct, need_password_setup=need_pw)
    dest = _set_password_redirect_url(raw_next) if need_pw else _resolve_post_login_redirect(raw_next, sso_payload)
    resp = redirect(dest, code=302)
    resp.headers["Cache-Control"] = "no-store"
    _attach_sso_cookies(resp, sso_payload)
    resp.headers.add("Set-Cookie", _build_feishu_state_cookie("", 0, secure=_is_https_request()))
    return resp


@app.post("/_auth/password/login")
def password_login():
    from mhero_auth.accounts import AccountError
    from mhero_auth.casdoor_admin import CasdoorError
    from mhero_auth.otp import OtpError

    payload = request.get_json(silent=True) or request.form.to_dict()
    identifier = str(payload.get("identifier") or payload.get("username") or payload.get("account") or "").strip()
    password = str(payload.get("password") or "")
    raw_next = str(payload.get("next") or "/").strip()
    if not identifier or not password:
        return jsonify({"ok": False, "error": "missing_credentials", "message": "请输入手机号或用户名以及登录密码"}), 400

    store = _get_otp_store()
    ip = _client_ip()
    try:
        store.check_password_rate_limit(identifier, ip=ip)
    except OtpError as exc:
        return jsonify({"ok": False, "error": exc.code, "message": exc.message, "retry_after": exc.retry_after}), exc.status

    svc = get_account_service()
    if svc is None:
        return jsonify({"ok": False, "error": "service_unavailable", "message": "账号服务未配置，请联系管理员"}), 503

    try:
        acct = svc.verify_password_login(identifier, password, policy_file=_active_policy_path())
    except AccountError as exc:
        if exc.status == 401:
            fail = store.record_password_failure(identifier, ip=ip)
            if fail.get("locked"):
                return jsonify(
                    {
                        "ok": False,
                        "error": "password_locked",
                        "message": "密码连续输错次数过多，账号已暂时锁定，请 15 分钟后再试",
                        "retry_after": int(fail.get("retry_after") or 900),
                        "remaining_attempts": 0,
                    }
                ), 429
            rem = int(fail.get("remaining_attempts") or 0)
            msg = f"账号或密码错误，还可重试 {rem} 次" if rem > 0 else "账号或密码错误"
            return jsonify({"ok": False, "error": "invalid_credentials", "message": msg, "remaining_attempts": rem}), 401
        return jsonify({"ok": False, "error": "account_denied", "message": str(exc)}), exc.status
    except CasdoorError:
        return jsonify({"ok": False, "error": "account_backend_error", "message": "账号服务暂时不可用，请稍后重试"}), 502

    store.clear_password_failures(identifier)
    if acct.get("name") and str(acct["name"]).lower() != identifier.lower():
        store.clear_password_failures(str(acct["name"]))

    need_pw = bool(acct.get("need_password_setup"))
    sso_payload = _build_sso_session_payload(acct, need_password_setup=need_pw)
    dest = _set_password_redirect_url(raw_next) if need_pw else _resolve_post_login_redirect(raw_next, sso_payload)

    resp = jsonify({"ok": True, "redirect": dest, "need_password_setup": need_pw})
    resp.headers["Cache-Control"] = "no-store"
    _attach_sso_cookies(resp, sso_payload)
    return resp, 200


@app.route("/_auth/set-password", methods=["GET", "POST"])
def set_password_page():
    from mhero_auth.accounts import AccountError
    from mhero_auth.casdoor_admin import CasdoorError

    sess = _self_session()
    if request.method == "GET":
        raw_next = _safe_next_param((request.args.get("next") or "/").strip())
        if sess is None:
            return redirect("/_auth/login?" + urllib.parse.urlencode({"next": raw_next}), code=302)
        if not getattr(sess, "need_password_setup", False):
            sso_payload = {
                "sub": sess.sub or sess.name,
                "name": sess.name,
                "dn": sess.display or sess.name,
                "em": sess.email or "",
                "role": sess.global_role or sess.role,
                "ga": bool(sess.ga),
                "gr": bool(sess.gr),
                "ap": list(sess.apps or ()),
                "iat": sess.iat or _auth.cfg.clock(),
                "exp": sess.exp or (_auth.cfg.clock() + _auth.cfg.session_hours * 3600),
                "rv": 0.0,
                "npw": False,
            }
            return redirect(_resolve_post_login_redirect(raw_next, sso_payload), code=302)
        resp = Response(
            render_template(
                "set_password.html",
                next_url=raw_next,
                user_display=_hub_user_display(sess),
                initial_err="",
            ),
            mimetype="text/html",
        )
        resp.headers["Cache-Control"] = "no-store"
        return resp

    # POST /_auth/set-password
    payload = request.get_json(silent=True) if request.is_json else request.form.to_dict()
    payload = payload if isinstance(payload, dict) else {}
    raw_next = _safe_next_param(str(payload.get("next") or request.args.get("next") or "/").strip())
    if sess is None:
        if _wants_json():
            return jsonify({"ok": False, "error": "unauthorized", "message": "登录已过期，请重新登录"}), 401
        return redirect("/_auth/login?" + urllib.parse.urlencode({"next": raw_next}), code=302)

    new_pw = str(payload.get("new_password") or payload.get("new") or payload.get("password") or "")
    confirm_pw = str(payload.get("confirm_password") or payload.get("new2") or payload.get("confirm") or "")
    if not new_pw or not confirm_pw:
        err_msg = "请输入并确认新密码"
        if _wants_json():
            return jsonify({"ok": False, "error": "missing_password", "message": err_msg}), 400
        return Response(render_template("set_password.html", next_url=raw_next, user_display=_hub_user_display(sess), initial_err=err_msg), status=400, mimetype="text/html")
    if new_pw != confirm_pw:
        err_msg = "两次输入的密码不一致"
        if _wants_json():
            return jsonify({"ok": False, "error": "password_mismatch", "message": err_msg}), 400
        return Response(render_template("set_password.html", next_url=raw_next, user_display=_hub_user_display(sess), initial_err=err_msg), status=400, mimetype="text/html")

    svc = get_account_service()
    if svc is None:
        err_msg = "账号服务暂不可用，请联系管理员"
        if _wants_json():
            return jsonify({"ok": False, "error": "service_unavailable", "message": err_msg}), 503
        return Response(render_template("set_password.html", next_url=raw_next, user_display=_hub_user_display(sess), initial_err=err_msg), status=503, mimetype="text/html")

    try:
        svc.complete_password_setup(sess.name, new_pw, actor_display=_hub_user_display(sess))
    except AccountError as exc:
        if _wants_json():
            return jsonify({"ok": False, "error": "invalid_password", "message": str(exc)}), exc.status
        return Response(render_template("set_password.html", next_url=raw_next, user_display=_hub_user_display(sess), initial_err=str(exc)), status=exc.status, mimetype="text/html")
    except CasdoorError:
        err_msg = "密码保存失败，请稍后重试"
        if _wants_json():
            return jsonify({"ok": False, "error": "backend_error", "message": err_msg}), 502
        return Response(render_template("set_password.html", next_url=raw_next, user_display=_hub_user_display(sess), initial_err=err_msg), status=502, mimetype="text/html")

    now = _auth.cfg.clock()
    life = int(_auth.cfg.session_hours * 3600)
    sso_payload = {
        "sub": sess.sub or sess.name,
        "name": sess.name,
        "dn": sess.display or sess.name,
        "em": sess.email or "",
        "role": sess.global_role or sess.role,
        "ga": bool(sess.ga),
        "gr": bool(sess.gr),
        "ap": list(sess.apps or ()),
        "iat": now,
        "exp": now + life,
        "rv": 0.0,
        "npw": False,
    }
    dest = _resolve_post_login_redirect(raw_next, sso_payload)
    if _wants_json():
        resp = jsonify({"ok": True, "redirect": dest, "message": "登录密码设置成功"})
    else:
        resp = redirect(dest, code=302)
    resp.headers["Cache-Control"] = "no-store"
    _attach_sso_cookies(resp, sso_payload)
    return resp


@app.post("/_auth/otp/send")
def otp_send():
    from mhero_auth.otp import OtpError, generate_otp_code
    payload = request.get_json(silent=True) or request.form.to_dict()
    phone = str(payload.get("phone") or "").strip()
    store = _get_otp_store()
    ip = _client_ip()
    try:
        clean_phone = store.check_can_send(phone, client_ip=ip)
    except OtpError as exc:
        return jsonify({"ok": False, "error": exc.code, "message": exc.message, "retry_after": exc.retry_after}), exc.status

    # 停用账号在发码前即直接拒绝，避免无效飞书推送
    svc = get_account_service()
    if svc is not None and hasattr(svc, "find_by_phone"):
        try:
            existing = svc.find_by_phone(clean_phone)
            if existing is not None and (existing.get("disabled") or existing.get("deleted")):
                return jsonify({"ok": False, "error": "account_disabled", "message": "该账号已被停用，请联系管理员"}), 403
        except Exception:
            pass

    code = generate_otp_code()
    ttl_min = max(1, int(store.ttl_seconds // 60))
    status, res_body = _send_otp_via_heroclaw(clean_phone, code, ttl_minutes=ttl_min)
    if status != 200 or not res_body.get("ok"):
        err_code = str(res_body.get("error") or "send_failed")
        err_msg = str(res_body.get("message") or "验证码发送失败，请稍后重试")
        return jsonify({"ok": False, "error": err_code, "message": err_msg}), (status if 400 <= status < 600 else 502)

    store.record_challenge(
        clean_phone,
        code,
        client_ip=ip,
        feishu_name=str(res_body.get("name") or ""),
        open_id=str(res_body.get("open_id") or ""),
    )
    resp = jsonify({"ok": True, "cooldown": store.cooldown_seconds, "ttl_seconds": store.ttl_seconds})
    resp.headers["Cache-Control"] = "no-store"
    return resp, 200


@app.post("/_auth/otp/verify")
def otp_verify():
    from mhero_auth.accounts import AccountError
    from mhero_auth.casdoor_admin import CasdoorError
    from mhero_auth.core import build_sso_cookie, sign_sso_token
    from mhero_auth.otp import OtpError

    payload = request.get_json(silent=True) or request.form.to_dict()
    phone = str(payload.get("phone") or "").strip()
    code = str(payload.get("code") or "").strip()
    raw_next = str(payload.get("next") or "/").strip()
    store = _get_otp_store()
    try:
        verified = store.verify_challenge(phone, code)
    except OtpError as exc:
        body = {"ok": False, "error": exc.code, "message": exc.message}
        if exc.remaining_attempts is not None:
            body["remaining_attempts"] = exc.remaining_attempts
        return jsonify(body), exc.status

    svc = get_account_service()
    if svc is None:
        return jsonify({"ok": False, "error": "service_unavailable", "message": "账号服务未配置，请联系管理员"}), 503

    try:
        acct = svc.register_or_load_feishu_user(
            verified["phone"],
            verified.get("feishu_name", ""),
            policy_file=_active_policy_path(),
        )
    except AccountError as exc:
        return jsonify({"ok": False, "error": "account_denied", "message": str(exc)}), exc.status
    except CasdoorError:
        return jsonify({"ok": False, "error": "account_backend_error", "message": "账号服务暂时不可用，请稍后重试"}), 502

    need_pw = bool(acct.get("need_password_setup"))
    sso_payload = _build_sso_session_payload(acct, need_password_setup=need_pw)
    dest = _set_password_redirect_url(raw_next) if need_pw else _resolve_post_login_redirect(raw_next, sso_payload)

    resp = jsonify({
        "ok": True,
        "redirect": dest,
        "is_new_user": bool(acct.get("is_new_user")),
        "need_password_setup": need_pw,
    })
    resp.headers["Cache-Control"] = "no-store"
    _attach_sso_cookies(resp, sso_payload)
    return resp, 200


@app.get("/_auth/logout")
def otp_logout():
    from mhero_auth.core import clear_sso_cookie
    is_sec = _is_https_request()
    resp = redirect("/_auth/login?manual=1", code=302)
    resp.headers["Cache-Control"] = "no-store"
    seen = set()
    for cname in (_auth.cfg.sso_cookie_name, _auth.cfg.cookie_name, *_LOGOUT_CLEAR_COOKIES):
        if cname and cname not in seen:
            seen.add(cname)
            resp.headers.add("Set-Cookie", clear_sso_cookie(secure=is_sec, cookie_name=cname, domain=_auth.cfg.cookie_domain))
    resp.headers.add("Set-Cookie", _build_feishu_state_cookie("", 0, secure=is_sec))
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


@app.post("/account/password/otp/send")
def account_password_otp_send():
    from mhero_auth.accounts import AccountError
    from mhero_auth.casdoor_admin import CasdoorError
    from mhero_auth.otp import OtpError, generate_otp_code

    s = _self_session()
    if not s:
        return jsonify({"ok": False, "error": "请先登录"}), 401
    svc = get_account_service()
    if svc is None:
        return jsonify({"ok": False, "error": "账号服务未配置，请联系管理员"}), 503
    try:
        bound_phone = svc.get_account_phone(s.name)
    except AccountError as exc:
        return jsonify({"ok": False, "error": str(exc)}), exc.status
    except CasdoorError:
        return jsonify({"ok": False, "error": "账号服务暂时不可用，请稍后重试"}), 502
    if not bound_phone:
        return jsonify({"ok": False, "error": "当前账号尚未绑定手机号，请先完成手机号绑定后再修改密码"}), 400

    store = _get_otp_store()
    ip = _client_ip()
    purpose = f"pwd:{s.name.lower()}"
    try:
        store.check_can_send(bound_phone, client_ip=ip, purpose=purpose)
    except OtpError as exc:
        return jsonify({"ok": False, "error": exc.message, "code": exc.code, "retry_after": exc.retry_after}), exc.status

    code = generate_otp_code()
    ttl_min = max(1, int(store.ttl_seconds // 60))
    status, res_body = _send_otp_via_heroclaw(bound_phone, code, ttl_minutes=ttl_min, scene="change_password")
    if status != 200 or not res_body.get("ok"):
        err_msg = str(res_body.get("message") or "验证码发送失败，请稍后重试")
        return jsonify({"ok": False, "error": err_msg}), (status if 400 <= status < 600 else 502)

    store.record_challenge(
        bound_phone,
        code,
        client_ip=ip,
        feishu_name=str(res_body.get("name") or ""),
        open_id=str(res_body.get("open_id") or ""),
        purpose=purpose,
    )
    resp = jsonify({
        "ok": True,
        "cooldown": store.cooldown_seconds,
        "ttl_seconds": store.ttl_seconds,
        "message": "修改密码验证码已发送至您的飞书私聊",
    })
    resp.headers["Cache-Control"] = "no-store"
    return resp, 200


@app.post("/account/password")
def account_password():
    from mhero_auth.accounts import AccountError, check_password
    from mhero_auth.casdoor_admin import CasdoorError
    from mhero_auth.otp import OtpError

    s = _self_session()
    if not s:
        if _wants_json():
            return jsonify({"ok": False, "error": "请先登录"}), 401
        return Response("403 请先登录", 403, mimetype="text/plain; charset=utf-8")

    data_in = request.get_json(silent=True) if request.is_json else None
    if isinstance(data_in, dict):
        code = str(data_in.get("code") or data_in.get("otp_code") or "").strip()
        new = str(data_in.get("new") or data_in.get("new_password") or "")
        new2 = str(data_in.get("new2") or data_in.get("confirm_password") or "")
    else:
        code = request.form.get("code", "").strip()
        new = request.form.get("new", "")
        new2 = request.form.get("new2", "")

    def _fail(msg: str, status: int = 400):
        if _wants_json():
            return jsonify({"ok": False, "error": msg}), status
        return _account_render(err=msg, status=status)

    if not code:
        return _fail("请输入 6 位飞书验证码", 400)
    if new != new2:
        return _fail("两次输入的新密码不一致", 400)
    svc = get_account_service()
    if svc is None:
        return _fail("账号服务未配置，暂时无法修改密码，请联系管理员", 503)

    try:
        bound_phone = svc.get_account_phone(s.name)
    except AccountError as exc:
        return _fail(str(exc), exc.status)
    except CasdoorError:
        return _fail("账号服务暂时不可用，请稍后重试", 502)
    if not bound_phone:
        return _fail("当前账号尚未绑定手机号，请先完成手机号绑定后再修改密码", 400)

    try:
        check_password(s.name, new)
        if bound_phone.lower() != s.name.lower():
            check_password(bound_phone, new)
    except AccountError as exc:
        return _fail(str(exc), 400)

    store = _get_otp_store()
    purpose = f"pwd:{s.name.lower()}"
    try:
        store.verify_challenge(bound_phone, code, purpose=purpose)
    except OtpError as exc:
        if _wants_json():
            body = {"ok": False, "error": exc.message, "code": exc.code}
            if exc.remaining_attempts is not None:
                body["remaining_attempts"] = exc.remaining_attempts
            return jsonify(body), exc.status
        return _account_render(err=exc.message, status=exc.status)

    try:
        svc.change_own_password_by_otp(s.name, new, actor_display=_hub_user_display(s))
    except AccountError as exc:
        return _fail(str(exc), exc.status)
    except CasdoorError:
        return _fail("密码修改失败，请稍后重试", 502)
    except Exception:
        return _fail("密码修改失败，请稍后重试", 502)

    store.clear_password_failures(s.name)
    if bound_phone.lower() != s.name.lower():
        store.clear_password_failures(bound_phone)

    now = _auth.cfg.clock()
    life = int(_auth.cfg.session_hours * 3600)
    sso_payload = {
        "sub": s.sub or s.name,
        "name": s.name,
        "dn": s.display or s.name,
        "em": s.email or "",
        "role": s.global_role or s.role,
        "ga": bool(s.ga),
        "gr": bool(s.gr),
        "ap": list(s.apps or ()),
        "iat": now,
        "exp": now + life,
        "rv": 0.0,
        "npw": False,
    }
    ok_msg = "密码已修改，下次登录请使用新密码"
    if _wants_json():
        resp = jsonify({"ok": True, "message": ok_msg})
    else:
        resp = redirect("/account?msg=" + urllib.parse.quote(ok_msg))
    resp.headers["Cache-Control"] = "no-store"
    _attach_sso_cookies(resp, sso_payload)
    return resp


@app.post("/account/phone/otp/send")
def account_phone_otp_send():
    from mhero_auth.accounts import AccountError
    from mhero_auth.casdoor_admin import CasdoorError
    from mhero_auth.otp import OtpError, generate_otp_code

    s = _self_session()
    if not s:
        return jsonify({"ok": False, "error": "请先登录"}), 401
    svc = get_account_service()
    if svc is None:
        return jsonify({"ok": False, "error": "账号服务未配置，请联系管理员"}), 503

    payload = request.get_json(silent=True) or request.form.to_dict()
    phone = str(payload.get("phone") or "").strip()
    pol_path = _active_policy_path()
    try:
        clean_phone = svc.check_can_bind_phone(s.name, phone, policy_file=pol_path)
    except AccountError as exc:
        return jsonify({"ok": False, "error": str(exc)}), exc.status
    except CasdoorError:
        return jsonify({"ok": False, "error": "账号服务暂时不可用，请稍后重试"}), 502

    store = _get_otp_store()
    ip = _client_ip()
    purpose = f"bind:{s.name.lower()}"
    try:
        store.check_can_send(clean_phone, client_ip=ip, purpose=purpose)
    except OtpError as exc:
        return jsonify({"ok": False, "error": exc.message, "code": exc.code, "retry_after": exc.retry_after}), exc.status

    code = generate_otp_code()
    ttl_min = max(1, int(store.ttl_seconds // 60))
    status, res_body = _send_otp_via_heroclaw(clean_phone, code, ttl_minutes=ttl_min, scene="bind_phone")
    if status != 200 or not res_body.get("ok"):
        err_msg = str(res_body.get("message") or "验证码发送失败，请稍后重试")
        return jsonify({"ok": False, "error": err_msg}), (status if 400 <= status < 600 else 502)

    verified_oid = str(res_body.get("open_id") or "").strip()
    if verified_oid:
        try:
            svc.check_can_bind_phone(s.name, clean_phone, policy_file=pol_path, verified_open_id=verified_oid)
        except AccountError as exc:
            return jsonify({"ok": False, "error": str(exc)}), exc.status

    store.record_challenge(
        clean_phone,
        code,
        client_ip=ip,
        feishu_name=str(res_body.get("name") or ""),
        open_id=verified_oid,
        purpose=purpose,
    )
    resp = jsonify({
        "ok": True,
        "cooldown": store.cooldown_seconds,
        "ttl_seconds": store.ttl_seconds,
        "message": "验证码已发送至该手机号对应的飞书私聊",
    })
    resp.headers["Cache-Control"] = "no-store"
    return resp, 200


@app.post("/account/phone")
def account_phone_bind():
    from mhero_auth.accounts import AccountError
    from mhero_auth.casdoor_admin import CasdoorError
    from mhero_auth.otp import OtpError

    s = _self_session()
    if not s:
        return jsonify({"ok": False, "error": "请先登录"}), 401
    svc = get_account_service()
    if svc is None:
        return jsonify({"ok": False, "error": "账号服务未配置，请联系管理员"}), 503

    payload = request.get_json(silent=True) or request.form.to_dict()
    phone = str(payload.get("phone") or "").strip()
    code = str(payload.get("code") or payload.get("otp_code") or "").strip()
    if not code:
        return jsonify({"ok": False, "error": "请输入 6 位飞书验证码"}), 400

    pol_path = _active_policy_path()
    try:
        clean_phone = svc.check_can_bind_phone(s.name, phone, policy_file=pol_path)
    except AccountError as exc:
        return jsonify({"ok": False, "error": str(exc)}), exc.status
    except CasdoorError:
        return jsonify({"ok": False, "error": "账号服务暂时不可用，请稍后重试"}), 502

    store = _get_otp_store()
    purpose = f"bind:{s.name.lower()}"
    try:
        verified = store.verify_challenge(clean_phone, code, purpose=purpose)
    except OtpError as exc:
        body = {"ok": False, "error": exc.message, "code": exc.code}
        if exc.remaining_attempts is not None:
            body["remaining_attempts"] = exc.remaining_attempts
        return jsonify(body), exc.status

    try:
        updated = svc.change_own_phone(
            s.name,
            clean_phone,
            verified_open_id=str(verified.get("open_id") or ""),
            feishu_name=str(verified.get("feishu_name") or ""),
            actor_display=_hub_user_display(s),
            policy_file=pol_path,
        )
    except AccountError as exc:
        return jsonify({"ok": False, "error": str(exc)}), exc.status
    except CasdoorError:
        return jsonify({"ok": False, "error": "更换手机号失败，请稍后重试"}), 502

    try:
        hub_store.migrate_account_username(_hub_db(), updated["old_name"], updated["name"])
    except Exception:
        app.logger.exception("hub_store migrate_account_username failed")

    store.clear_password_failures(updated["old_name"])
    store.clear_password_failures(updated["name"])

    sso_payload = _build_sso_session_payload(
        updated,
        need_password_setup=bool(updated.get("need_password_setup")),
    )
    resp = jsonify({
        "ok": True,
        "has_bound_phone": True,
        "display": _safe_display_name(updated["name"], updated.get("display", ""), fallback="用户"),
        "message": "登录手机号已绑定更新，后续请使用新手机号登录",
    })
    resp.headers["Cache-Control"] = "no-store"
    _attach_sso_cookies(resp, sso_payload)
    return resp, 200


# ---------------------------------------------------------------- 权限申请与超管审批（仅限只读权限；绝不挂 /api/*）
def _decorate_access_request(req: dict) -> dict:
    apps = list(req.get("requested_apps") or [])
    return {
        **req,
        "applicant_role_label": _hub_role_label(req.get("applicant_role", "user")),
        "requested_app_labels": [_app_label(a) for a in apps],
        "status_label": {"pending": "待审批", "approved": "已通过", "rejected": "已驳回"}.get(req.get("status", ""), req.get("status", "")),
    }


def _notify_admins_new_access_request(req: dict) -> int:
    from mhero_auth.core import sign_action_token
    base = _hub_public_base()
    sso_sec = _hub_sso_secret()
    rid = str(req["id"])
    tok_approve = sign_action_token(sso_sec, "access_approve", rid, ttl=72 * 3600)
    tok_reject = sign_action_token(sso_sec, "access_reject", rid, ttl=72 * 3600)
    apps_zh = "、".join(_app_label(a) for a in (req.get("requested_apps") or []))
    role_zh = _hub_role_label(req.get("applicant_role", "user"))
    reason = str(req.get("reason") or "未填写").strip()
    title = f"权限申请待审批 · {req['applicant_name']}"
    body = (
        f"**申请人**：{req['applicant_name']}（{role_zh}）\n"
        f"**申请系统（只读）**：{apps_zh}\n"
        f"**申请理由**：{reason}\n"
        f"**提交时间**：{req['created_at']}"
    )
    buttons = [
        {"label": "同意", "type": "primary", "url": f"{base}/admin/access-requests/{rid}/quick-action?decision=approve&token={urllib.parse.quote(tok_approve, safe='')}"},
        {"label": "驳回", "type": "danger", "url": f"{base}/admin/access-requests/{rid}/quick-action?decision=reject&token={urllib.parse.quote(tok_reject, safe='')}"},
        {"label": "查看详情", "type": "default", "url": f"{base}/admin/access-requests"},
    ]

    targets: list[tuple[str, str, str]] = []  # (phone, open_id, display_name)
    svc = get_account_service()
    if svc is not None:
        try:
            for row in svc.snapshot():
                if not isinstance(row, dict) or row.get("level") != "admin" or row.get("disabled"):
                    continue
                uname = str(row.get("name") or "").strip()
                disp = _safe_display_name(uname, str(row.get("display") or ""), fallback="超级管理员")
                ph = uname if _is_phone_str(uname) else ""
                if ph:
                    targets.append((ph, "", disp))
        except Exception:
            pass
    if not targets:
        for oid in (os.getenv("MHERO_ADMIN_OPEN_IDS") or "").split(","):
            oid = oid.strip()
            if oid:
                targets.append(("", oid, "超级管理员"))

    sent = 0
    for ph, oid, disp in targets:
        if _send_heroclaw_card(
            phone=ph,
            open_id=oid,
            recipient_name=disp,
            recipient_role="admin",
            title=title,
            text=body,
            buttons=buttons,
            scene="权限申请待审批",
            biz_key=f"access_req:{rid}",
            event_type="access_request_submitted",
        ):
            sent += 1
    return sent


def _notify_applicant_review_result(req: dict, decision: str) -> bool:
    base = _hub_public_base()
    apps = list(req.get("requested_apps") or [])
    apps_zh = "、".join(_app_label(a) for a in apps)
    uname = str(req.get("applicant_username") or "").strip()
    ph = uname if _is_phone_str(uname) else ""
    note = str(req.get("review_note") or "").strip()
    if decision == "approve":
        title = "权限申请已通过"
        body = (
            f"您申请的只读访问系统已审批通过，立即生效（无需重新登录）：\n"
            f"**开通系统（只读）**：{apps_zh}\n"
            f"**审批人**：{req.get('reviewer_name') or '超级管理员'}"
        )
        if note:
            body += f"\n**审批说明**：{note}"
        first_url = _app_entry_url(apps[0]) if apps else f"{base}/"
        buttons = [
            {"label": "立即前往使用", "type": "primary", "url": first_url},
            {"label": "查看申请记录", "type": "default", "url": f"{base}/access-requests"},
        ]
    else:
        title = "权限申请已驳回"
        body = (
            f"您提交的只读权限申请未通过审批：\n"
            f"**申请系统**：{apps_zh}\n"
            f"**审批人**：{req.get('reviewer_name') or '超级管理员'}"
        )
        if note:
            body += f"\n**驳回原因**：{note}"
        buttons = [
            {"label": "查看申请记录", "type": "primary", "url": f"{base}/access-requests"},
        ]
    if not ph and app.config.get("HEROCLAW_DISPATCHER") is None:
        return False
    return _send_heroclaw_card(
        phone=ph,
        recipient_name=str(req.get("applicant_name") or "用户"),
        recipient_role=str(req.get("applicant_role") or "user"),
        title=title,
        text=body,
        buttons=buttons,
        scene="权限申请审批结果",
        biz_key=f"access_req:{req['id']}",
        event_type="access_request_reviewed",
    )


def _execute_access_review(req_id: int, decision: str, actor, note: str = "") -> tuple[bool, str, dict | None]:
    if decision not in ("approve", "reject"):
        return False, "审批动作无效", None
    conn = _hub_db()
    existing = hub_store.get_access_request(conn, req_id)
    if existing is None:
        return False, "未找到该权限申请记录", None
    if existing["status"] != "pending":
        st_lbl = "已通过" if existing["status"] == "approved" else "已驳回"
        return False, f"该申请已处理完毕（当前状态：{st_lbl}），无需重复操作", _decorate_access_request(existing)

    reviewer_disp = _safe_display_name(actor.name, actor.display, fallback="超级管理员")
    new_status = "approved" if decision == "approve" else "rejected"
    if decision == "approve":
        from mhero_auth.policy import grant_readonly_apps
        pol_path = _writable_policy_path()
        ov_path = _auth.cfg.overrides_file or None
        svc = get_account_service()
        cur_apps: list[str] = []
        if svc is not None:
            try:
                snap = [r for r in svc.snapshot() if isinstance(r, dict)]
                matched = next((r for r in snap if str(r.get("name") or "").strip().lower() == existing["applicant_username"]), None)
                if matched:
                    cur_apps = list(matched.get("apps") or [])
            except Exception:
                pass
        grant_res = grant_readonly_apps(
            pol_path,
            existing["applicant_username"],
            existing["requested_apps"],
            current_role=existing["applicant_role"],
            current_apps=cur_apps,
            overrides_path=ov_path,
        )
        # 同步 Casdoor mhero-app-* 角色（最佳努力，确保兼容旧 Casdoor 鉴权校验）
        if svc is not None and hasattr(svc, "set_apps"):
            try:
                svc.set_apps(actor.name, existing["applicant_username"], sorted(set(grant_res["apps"]) | {"hub"}))
            except Exception:
                pass
        if svc is not None and hasattr(svc, "audit"):
            apps_zh = "、".join(_app_label(a) for a in existing["requested_apps"])
            svc.audit(actor.name, "approve_access", existing["applicant_username"], f"只读开通：{apps_zh}")
    else:
        svc = get_account_service()
        if svc is not None and hasattr(svc, "audit"):
            apps_zh = "、".join(_app_label(a) for a in existing["requested_apps"])
            svc.audit(actor.name, "reject_access", existing["applicant_username"], f"驳回申请：{apps_zh}" + (f"（{note}）" if note else ""))

    updated = hub_store.update_access_request_status(
        conn,
        req_id,
        status=new_status,
        reviewer_name=reviewer_disp,
        review_note=note,
    )
    if updated is None:
        latest = hub_store.get_access_request(conn, req_id)
        return False, "该申请已被其他管理员处理", (_decorate_access_request(latest) if latest else None)

    _notify_applicant_review_result(updated, decision)
    msg = (
        f"已同意「{updated['applicant_name']}」的只读权限申请，权限已实时生效"
        if decision == "approve"
        else f"已驳回「{updated['applicant_name']}」的权限申请"
    )
    return True, msg, _decorate_access_request(updated)


@app.get("/access-requests")
def access_requests_page():
    sess = _self_session()
    if sess is None:
        return Response("403 请先登录", 403, mimetype="text/plain; charset=utf-8")
    from mhero_auth.policy import TEMPLATE_APP_IDS
    owned = _session_effective_apps(sess)
    svc_map = {s["id"]: s for s in _SERVICE_DEFS}
    available_apps = []
    for aid in TEMPLATE_APP_IDS:
        if aid in owned:
            continue
        meta = svc_map.get(aid) or {}
        available_apps.append({
            "id": aid,
            "name": meta.get("name") or _app_label(aid),
            "desc": meta.get("desc") or "",
            "icon": meta.get("icon") or "appstore",
            "accent": meta.get("accent") or "blue",
        })
    owned_labels = [_app_label(a) for a in TEMPLATE_APP_IDS if a in owned]
    conn = _hub_db()
    my_rows = [_decorate_access_request(r) for r in hub_store.list_access_requests(conn, applicant_username=sess.name)]
    pending_apps = {a for r in my_rows if r["status"] == "pending" for a in r["requested_apps"]}
    resp = Response(
        render_template(
            "access_requests.html",
            available_apps=available_apps,
            owned_labels=owned_labels,
            pending_apps=pending_apps,
            my_requests=my_rows,
            is_global_admin=bool(sess.role == "admin" and sess.ga),
            user_display=_hub_user_display(sess),
            user_role_label=_hub_role_label(sess.global_role or sess.role),
        ),
        mimetype="text/html",
    )
    resp.headers["Cache-Control"] = "no-store"
    return resp


@app.post("/access-requests/submit")
def access_requests_submit():
    sess = _self_session()
    if sess is None:
        return jsonify({"ok": False, "error": "请先登录"}), 401
    if sess.role == "admin" and sess.ga:
        return jsonify({"ok": False, "error": "超级管理员已拥有全平台全部系统权限，无需提交申请"}), 400
    from mhero_auth.policy import TEMPLATE_APP_IDS
    data = request.get_json(silent=True)
    if isinstance(data, dict):
        raw_apps = data.get("apps") or []
        reason = str(data.get("reason") or "").strip()
    else:
        raw_apps = request.form.getlist("apps")
        reason = str(request.form.get("reason") or "").strip()
    if not isinstance(raw_apps, list):
        raw_apps = [raw_apps]
    owned = _session_effective_apps(sess)
    clean_apps = [a for a in TEMPLATE_APP_IDS if a in {str(x).strip() for x in raw_apps} and a not in owned]
    if not clean_apps:
        return jsonify({"ok": False, "error": "请选择尚未开通且允许申请只读权限的业务系统"}), 400
    if not reason:
        return jsonify({"ok": False, "error": "请简要填写申请用途或业务理由"}), 400

    conn = _hub_db()
    applicant_disp = _hub_user_display(sess)
    applicant_role = sess.global_role or sess.role
    req_obj = hub_store.create_access_request(
        conn,
        applicant_username=sess.name,
        applicant_name=applicant_disp,
        applicant_role=applicant_role,
        requested_apps=clean_apps,
        reason=reason,
    )
    _notify_admins_new_access_request(req_obj)
    return jsonify({
        "ok": True,
        "message": "权限申请已提交，已通知超级管理员审批",
        "request": _decorate_access_request(req_obj),
    })


@app.get("/admin/access-requests")
def admin_access_requests_page():
    if not _admin_actor():
        return Response("403 需要以管理员身份登录", 403, mimetype="text/plain; charset=utf-8")
    status_filter = (request.args.get("status") or "").strip()
    if status_filter not in ("", "pending", "approved", "rejected"):
        status_filter = ""
    conn = _hub_db()
    rows = [_decorate_access_request(r) for r in hub_store.list_access_requests(conn, status=status_filter)]
    pending_cnt = hub_store.count_pending_access_requests(conn)
    resp = Response(
        render_template(
            "admin_access_requests.html",
            requests_list=rows,
            status_filter=status_filter,
            pending_count=pending_cnt,
        ),
        mimetype="text/html",
    )
    resp.headers["Cache-Control"] = "no-store"
    return resp


@app.post("/admin/access-requests/<int:req_id>/review")
def admin_access_requests_review(req_id: int):
    actor = _admin_actor()
    if not actor:
        return jsonify({"ok": False, "error": "需要以超级管理员身份登录"}), 403
    data = request.get_json(silent=True) or request.form.to_dict()
    decision = str(data.get("decision") or "").strip().lower()
    note = str(data.get("note") or data.get("review_note") or "").strip()
    ok, msg, updated = _execute_access_review(req_id, decision, actor, note)
    conn = _hub_db()
    pending_cnt = hub_store.count_pending_access_requests(conn)
    return jsonify({"ok": ok, "message": msg, "error": ("" if ok else msg), "request": updated, "pending_count": pending_cnt}), (200 if ok else 400)


@app.route("/admin/access-requests/<int:req_id>/quick-action", methods=["GET", "POST"])
def admin_access_request_quick_action(req_id: int):
    actor = _admin_actor()
    if not actor:
        return Response("403 需要以超级管理员身份登录", 403, mimetype="text/plain; charset=utf-8")
    from mhero_auth.core import verify_action_token

    if request.method == "POST":
        decision = str(request.form.get("decision") or request.args.get("decision") or "").strip().lower()
        token = str(request.form.get("token") or request.args.get("token") or "").strip()
        note = str(request.form.get("note") or "").strip()
    else:
        decision = str(request.args.get("decision") or "").strip().lower()
        token = str(request.args.get("token") or "").strip()
        note = ""

    expected_action = f"access_{decision}" if decision in ("approve", "reject") else "__invalid__"
    verified = verify_action_token(
        _hub_sso_secret(),
        token,
        expected_action=expected_action,
        expected_target=str(req_id),
        now=_auth.cfg.clock(),
    )
    conn = _hub_db()
    req_raw = hub_store.get_access_request(conn, req_id)
    req_obj = _decorate_access_request(req_raw) if req_raw else None

    if verified is None:
        resp = Response(
            render_template(
                "access_quick_action.html",
                req=req_obj,
                decision=decision,
                token="",
                token_valid=False,
                done_ok=False,
                done_msg="该审批链接无效或已过期，请前往审批工作台操作。",
            ),
            status=400,
            mimetype="text/html",
        )
        resp.headers["Cache-Control"] = "no-store"
        return resp

    if req_obj is None:
        resp = Response(
            render_template(
                "access_quick_action.html",
                req=None,
                decision=decision,
                token=token,
                token_valid=False,
                done_ok=False,
                done_msg="未找到该权限申请记录。",
            ),
            status=404,
            mimetype="text/html",
        )
        resp.headers["Cache-Control"] = "no-store"
        return resp

    if request.method == "POST":
        ok, msg, updated = _execute_access_review(req_id, decision, actor, note)
        resp = Response(
            render_template(
                "access_quick_action.html",
                req=updated or req_obj,
                decision=decision,
                token=token,
                token_valid=True,
                done_ok=ok,
                done_msg=msg,
                executed=True,
            ),
            status=(200 if ok else 400),
            mimetype="text/html",
        )
        resp.headers["Cache-Control"] = "no-store"
        return resp

    resp = Response(
        render_template(
            "access_quick_action.html",
            req=req_obj,
            decision=decision,
            token=token,
            token_valid=True,
            done_ok=False,
            done_msg="",
            executed=False,
        ),
        mimetype="text/html",
    )
    resp.headers["Cache-Control"] = "no-store"
    return resp


# ---------------------------------------------------------------- 富文本公告系统（绝不挂 /api/*）
def _target_summary(ann: dict, name_map: dict[str, str] | None = None) -> str:
    ttype = ann.get("target_type", "all")
    tvals = ann.get("target_values") or []
    if ttype == "all":
        return "全体人员"
    if ttype == "roles":
        return "群体：" + ("、".join(_role_label(r) for r in tvals) or "—")
    if ttype == "users":
        nmap = name_map or {}
        labels = [_safe_display_name(u, nmap.get(u) or nmap.get(u.lower()) or "", fallback="指定成员") for u in tvals]
        short = "、".join(labels[:3]) + (f" 等 {len(labels)} 人" if len(labels) > 3 else "")
        return f"指定人员：{short}" if labels else "指定人员"
    return "全体人员"


def _active_accounts_directory() -> tuple[list[dict], dict[str, str]]:
    svc = get_account_service()
    people: list[dict] = []
    name_map: dict[str, str] = {}
    if svc is None:
        return people, name_map
    try:
        for row in svc.snapshot():
            if not isinstance(row, dict) or row.get("disabled"):
                continue
            uname = str(row.get("name") or "").strip()
            if not uname:
                continue
            disp = _safe_display_name(uname, str(row.get("display") or ""), fallback="用户")
            level = str(row.get("level") or "user")
            name_map[uname] = disp
            name_map[uname.lower()] = disp
            people.append({
                "username": uname.lower(),
                "display": disp,
                "role": level,
                "role_label": _role_label(level),
                "phone": _normalize_cn_mobile(row.get("phone")) or (uname if _is_phone_str(uname) else ""),
            })
    except Exception:
        pass
    people.sort(key=lambda x: (x["role"] != "admin", x["display"], x["username"]))
    return people, name_map


def _push_announcement_feishu(ann: dict, people: list[dict]) -> int:
    base = _hub_public_base()
    aid = ann["id"]
    excerpt = ann.get("excerpt") or hub_store.html_to_plain_excerpt(ann.get("content_html", ""), 180)
    title = f"系统公告 · {ann['title']}"
    body = f"{excerpt or '请点击下方按钮查看完整公告内容。'}\n\n**发布人**：{ann.get('author_name') or '管理员'}\n**发布时间**：{ann.get('updated_at') or ann.get('created_at')}"
    buttons = [
        {"label": "查看公告详情", "type": "primary", "url": f"{base}/announcements/{aid}"},
        {"label": "前往工作台", "type": "default", "url": f"{base}/"},
    ]
    targets = [
        p for p in people
        if hub_store.is_announcement_visible(ann, p["username"], p["role"])
        and (p.get("phone") or app.config.get("HEROCLAW_DISPATCHER") is not None)
    ]
    sent = 0
    for p in targets:
        if _send_heroclaw_card(
            phone=p.get("phone", ""),
            recipient_name=p["display"],
            recipient_role=p["role"],
            title=title,
            text=body,
            buttons=buttons,
            scene="系统公告推送",
            biz_key=f"announcement:{aid}",
            event_type="announcement_published",
        ):
            sent += 1
    return sent


@app.get("/announcements")
def announcements_page():
    sess = _self_session()
    if sess is None:
        return Response("403 请先登录", 403, mimetype="text/plain; charset=utf-8")
    only_unread = request.args.get("unread") == "1"
    role_for_ann = sess.global_role or sess.role
    conn = _hub_db()
    items = hub_store.list_visible_announcements(conn, username=sess.name, role=role_for_ann, only_unread=only_unread, limit=100)
    unread_total = len(hub_store.list_visible_announcements(conn, username=sess.name, role=role_for_ann, only_unread=True, limit=99))
    resp = Response(
        render_template(
            "announcements.html",
            announcements=items,
            only_unread=only_unread,
            unread_total=unread_total,
            is_global_admin=bool(sess.role == "admin" and sess.ga),
        ),
        mimetype="text/html",
    )
    resp.headers["Cache-Control"] = "no-store"
    return resp


@app.get("/announcements/<int:ann_id>")
def announcement_detail_page(ann_id: int):
    sess = _self_session()
    if sess is None:
        return Response("403 请先登录", 403, mimetype="text/plain; charset=utf-8")
    conn = _hub_db()
    ann = hub_store.get_announcement(conn, ann_id)
    if ann is None:
        return Response("404 公告不存在", 404, mimetype="text/plain; charset=utf-8")
    is_admin = bool(sess.role == "admin" and sess.ga)
    role_for_ann = sess.global_role or sess.role
    if not is_admin and not hub_store.is_announcement_visible(ann, sess.name, role_for_ann):
        return Response("403 您无权查看该公告", 403, mimetype="text/plain; charset=utf-8")
    if ann["status"] == "published":
        hub_store.mark_announcement_read(conn, ann_id, username=sess.name, display_name=_hub_user_display(sess))
    _, name_map = _active_accounts_directory()
    resp = Response(
        render_template(
            "announcement_detail.html",
            ann=ann,
            target_label=_target_summary(ann, name_map),
            is_global_admin=is_admin,
        ),
        mimetype="text/html",
    )
    resp.headers["Cache-Control"] = "no-store"
    return resp


@app.post("/announcements/<int:ann_id>/read")
def announcement_mark_read(ann_id: int):
    sess = _self_session()
    if sess is None:
        return jsonify({"ok": False, "error": "请先登录"}), 401
    conn = _hub_db()
    ann = hub_store.get_announcement(conn, ann_id)
    if ann is None:
        return jsonify({"ok": False, "error": "公告不存在"}), 404
    is_admin = bool(sess.role == "admin" and sess.ga)
    role_for_ann = sess.global_role or sess.role
    if not is_admin and not hub_store.is_announcement_visible(ann, sess.name, role_for_ann):
        return jsonify({"ok": False, "error": "无权操作该公告"}), 403
    hub_store.mark_announcement_read(conn, ann_id, username=sess.name, display_name=_hub_user_display(sess))
    unread_left = len(hub_store.list_visible_announcements(conn, username=sess.name, role=role_for_ann, only_unread=True, limit=99))
    return jsonify({"ok": True, "unread_count": unread_left})


@app.get("/announcements/media/images/<fname>")
def announcement_serve_image(fname: str):
    if not _self_session() and _auth.effective_mode() == "on":
        return Response("403 请先登录", 403, mimetype="text/plain; charset=utf-8")
    p = hub_store.resolve_safe_media_file("images", fname, db_path=app.config.get("HUB_DB"), media_root=app.config.get("HUB_MEDIA_DIR"))
    if p is None:
        return Response("404 Not Found", 404, mimetype="text/plain; charset=utf-8")
    mime = hub_store._IMAGE_MIMES.get(p.suffix.lower(), "application/octet-stream")
    resp = send_file(str(p), mimetype=mime, conditional=True)
    resp.headers["X-Content-Type-Options"] = "nosniff"
    resp.headers["Cache-Control"] = "private, max-age=86400"
    return resp


@app.get("/announcements/media/files/<fname>")
def announcement_serve_file(fname: str):
    if not _self_session() and _auth.effective_mode() == "on":
        return Response("403 请先登录", 403, mimetype="text/plain; charset=utf-8")
    p = hub_store.resolve_safe_media_file("files", fname, db_path=app.config.get("HUB_DB"), media_root=app.config.get("HUB_MEDIA_DIR"))
    if p is None:
        return Response("404 Not Found", 404, mimetype="text/plain; charset=utf-8")
    orig_name = (request.args.get("name") or p.name).strip()
    orig_name = re.sub(r"[\r\n\x00/\\]+", "_", orig_name)[:120] or p.name
    resp = send_file(str(p), as_attachment=True, download_name=orig_name)
    resp.headers["X-Content-Type-Options"] = "nosniff"
    return resp


@app.get("/admin/announcements")
def admin_announcements_page():
    if not _admin_actor():
        return Response("403 需要以管理员身份登录", 403, mimetype="text/plain; charset=utf-8")
    from mhero_auth.roles import ROLES, ROLE_LABEL
    conn = _hub_db()
    people, name_map = _active_accounts_directory()
    items = hub_store.list_all_announcements(conn)
    for it in items:
        it["target_label"] = _target_summary(it, name_map)
        it["status_label"] = {"published": "已发布", "draft": "草稿", "recalled": "已撤回"}.get(it["status"], it["status"])
    # 严禁在前端 JSON 中暴露手机号字段
    safe_people = [
        {"username": p["username"], "display": p["display"], "role": p["role"], "role_label": p["role_label"]}
        for p in people
    ]
    boot_json = json.dumps(
        {"announcements": items, "people": safe_people},
        ensure_ascii=False,
    ).replace("</", "<\\/")
    resp = Response(
        render_template(
            "admin_announcements.html",
            announcements=items,
            roles_order=list(ROLES),
            role_label_map=dict(ROLE_LABEL),
            people=safe_people,
            boot_json=boot_json,
        ),
        mimetype="text/html",
    )
    resp.headers["Cache-Control"] = "no-store"
    return resp


@app.post("/admin/announcements/save")
def admin_announcements_save():
    actor = _admin_actor()
    if not actor:
        return jsonify({"ok": False, "error": "需要以超级管理员身份登录"}), 403
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({"ok": False, "error": "请求格式无效"}), 400
    ann_id_raw = data.get("id")
    ann_id = int(ann_id_raw) if ann_id_raw else None
    conn = _hub_db()
    prev = hub_store.get_announcement(conn, ann_id) if ann_id else None
    author_disp = _safe_display_name(actor.name, actor.display, fallback="超级管理员")
    try:
        saved = hub_store.save_announcement(
            conn,
            ann_id=ann_id,
            title=str(data.get("title") or ""),
            content_html=str(data.get("content_html") or ""),
            target_type=str(data.get("target_type") or "all"),
            target_values=data.get("target_values") or [],
            is_pinned=bool(data.get("is_pinned")),
            require_popup=bool(data.get("require_popup")),
            push_feishu=bool(data.get("push_feishu")),
            attachments=data.get("attachments") or [],
            author_name=author_disp,
            status=str(data.get("status") or "published"),
        )
    except ValueError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400

    people, name_map = _active_accounts_directory()
    pushed_count = 0
    should_push = (
        saved["status"] == "published"
        and saved["push_feishu"]
        and (prev is None or prev["status"] != "published" or bool(data.get("force_push")))
    )
    if should_push:
        if app.config.get("TESTING") or app.config.get("HEROCLAW_DISPATCHER") is not None:
            pushed_count = _push_announcement_feishu(saved, people)
        else:
            threading.Thread(
                target=_push_announcement_feishu,
                args=(dict(saved), list(people)),
                daemon=True,
            ).start()

    saved["target_label"] = _target_summary(saved, name_map)
    saved["status_label"] = {"published": "已发布", "draft": "草稿", "recalled": "已撤回"}.get(saved["status"], saved["status"])
    verb = "已保存草稿" if saved["status"] == "draft" else ("已更新公告" if ann_id else "公告已发布")
    return jsonify({"ok": True, "message": verb, "announcement": saved, "pushed_count": pushed_count})


@app.post("/admin/announcements/<int:ann_id>/status")
def admin_announcements_status(ann_id: int):
    if not _admin_actor():
        return jsonify({"ok": False, "error": "需要以超级管理员身份登录"}), 403
    data = request.get_json(silent=True) or {}
    action = str(data.get("action") or "").strip().lower()
    conn = _hub_db()
    if action == "delete":
        deleted = hub_store.delete_announcement(conn, ann_id)
        if not deleted:
            return jsonify({"ok": False, "error": "公告不存在"}), 404
        return jsonify({"ok": True, "message": "公告已删除", "deleted": True})
    if action == "pin":
        ann = hub_store.update_announcement_meta(conn, ann_id, is_pinned=bool(data.get("is_pinned")))
        if ann is None:
            return jsonify({"ok": False, "error": "公告不存在"}), 404
        return jsonify({"ok": True, "message": ("已置顶公告" if ann["is_pinned"] else "已取消置顶"), "announcement": ann})
    if action in ("publish", "recall", "draft"):
        st_map = {"publish": "published", "recall": "recalled", "draft": "draft"}
        ann = hub_store.update_announcement_meta(conn, ann_id, status=st_map[action])
        if ann is None:
            return jsonify({"ok": False, "error": "公告不存在"}), 404
        lbl = {"published": "已重新发布公告", "recalled": "已撤回公告", "draft": "已转为草稿"}[ann["status"]]
        return jsonify({"ok": True, "message": lbl, "announcement": ann})
    return jsonify({"ok": False, "error": "不支持的操作"}), 400


@app.get("/admin/announcements/<int:ann_id>/reads")
def admin_announcements_reads(ann_id: int):
    if not _admin_actor():
        return jsonify({"ok": False, "error": "需要以超级管理员身份登录"}), 403
    conn = _hub_db()
    ann = hub_store.get_announcement(conn, ann_id)
    if ann is None:
        return jsonify({"ok": False, "error": "公告不存在"}), 404
    people, name_map = _active_accounts_directory()
    reads_raw = hub_store.list_announcement_reads(conn, ann_id)
    read_map = {r["username"].lower(): r for r in reads_raw}
    read_users = []
    for r in reads_raw:
        u = r["username"].lower()
        disp = _safe_display_name(u, r.get("display_name") or name_map.get(u) or "", fallback="用户")
        read_users.append({"display": disp, "read_at": r["read_at"]})
    unread_users = []
    for p in people:
        if not hub_store.is_announcement_visible(ann, p["username"], p["role"]):
            continue
        if p["username"] not in read_map:
            unread_users.append({"display": p["display"], "role_label": p["role_label"]})
    return jsonify({
        "ok": True,
        "title": ann["title"],
        "read_users": read_users,
        "unread_users": unread_users,
        "read_count": len(read_users),
        "unread_count": len(unread_users),
    })


@app.post("/admin/announcements/upload-image")
def admin_announcements_upload_image():
    if not _admin_actor():
        return jsonify({"ok": False, "error": "需要以超级管理员身份登录"}), 403
    f = request.files.get("file") or request.files.get("image")
    if f is None:
        return jsonify({"ok": False, "error": "请选择要上传的图片"}), 400
    raw = f.read(hub_store.MAX_IMAGE_BYTES + 1)
    try:
        saved = hub_store.save_uploaded_image(
            f.filename or "image.jpg",
            raw,
            db_path=app.config.get("HUB_DB"),
            media_root=app.config.get("HUB_MEDIA_DIR"),
        )
    except ValueError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400
    return jsonify({"ok": True, **saved})


@app.post("/admin/announcements/upload-attachment")
def admin_announcements_upload_attachment():
    if not _admin_actor():
        return jsonify({"ok": False, "error": "需要以超级管理员身份登录"}), 403
    f = request.files.get("file") or request.files.get("attachment")
    if f is None:
        return jsonify({"ok": False, "error": "请选择要上传的附件"}), 400
    raw = f.read(hub_store.MAX_ATTACH_BYTES + 1)
    try:
        saved = hub_store.save_uploaded_attachment(
            f.filename or "attachment",
            raw,
            db_path=app.config.get("HUB_DB"),
            media_root=app.config.get("HUB_MEDIA_DIR"),
        )
    except ValueError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400
    saved["size_text"] = hub_store.format_file_size(saved["size"])
    return jsonify({"ok": True, "attachment": saved})


@app.get("/healthz")
def healthz():
    return "ok"


@app.get("/status.json")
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
    print(f"猛士售后智能管理控制台黄页 http://{args.host}:{args.port}")
    app.run(host=args.host, port=args.port, debug=False, use_reloader=False)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
