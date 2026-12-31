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


# --- m-hero SSO (Casdoor / Feishu OTP): inert unless MHERO_AUTH[_HUB]=audit|on is set ---
from mhero_auth.flask_adapter import init_app as _mhero_auth_init
_auth = _mhero_auth_init(
    app,
    "hub",
    default_mode="off",
    public_get_paths=["/healthz", "/ds/brand/*", "/favicon.ico"],
    admin_paths=["/admin/*"],
    account_paths=["/admin/accounts*"],
    any_role_paths=["/account/password"],
    user_get_paths=["/*"],
    custom_auth_routes={"/login", "/otp/send", "/otp/verify", "/logout"},
    userbar=True,
    userbar_account_url="/account",
    userbar_accounts_url="/admin/accounts",
)   # top-right user bar: 账号设置 + 退出登录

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
        "group": "platform",
        "icon": "team",
        "name": "猛士联络人",
        "desc": "特约店、服务督导与售后负责人通讯录",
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
    "update_template": "更新角色权限模板",
    "update_binding": "更新账号权限与范围",
    "feishu_register": "自动注册",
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
                    enriched = {
                        **row,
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
        return Response("403 需要以管理员身份登录", 403, mimetype="text/plain; charset=utf-8")
    from mhero_auth.policy import TEMPLATE_APP_IDS, get_account_binding, save_role_template

    role = (request.form.get("role") or "").strip()
    if role not in ("readonly_admin", "supervisor", "store", "user"):
        return _acct_render(err="超级管理员模板已锁定全部系统，仅可编辑其余四类角色模板", status=400)
    selected = [a for a in request.form.getlist("apps") if a in TEMPLATE_APP_IDS]
    pol_path = _writable_policy_path()
    try:
        save_role_template(pol_path, role, selected)
    except Exception as exc:
        return _acct_render(err=f"保存权限模板失败：{exc}", status=400)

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

    return redirect(
        "/admin/accounts?msg="
        + urllib.parse.quote(f"已更新「{_role_label(role)}」权限模板（共 {len(selected)} 个系统）")
    )


@app.post("/admin/accounts/binding")
def accounts_save_binding():
    actor = _admin_actor()
    if not actor:
        return Response("403 需要以管理员身份登录", 403, mimetype="text/plain; charset=utf-8")
    svc = get_account_service()
    if svc is None:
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
        return _acct_render(err="账号或角色参数无效", status=400)

    try:
        rows = [r for r in svc.snapshot() if isinstance(r, dict)]
    except Exception as exc:
        return _acct_render(err=f"读取账号列表失败：{exc}", status=502)
    target = next((r for r in rows if str(r.get("name") or "").strip().lower() == name), None)
    if target is None:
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
            svc.set_level(
                actor.name,
                target_raw_name,
                level,
                force_relogin=(_auth.cfg.login_mode != "feishu_otp"),
            )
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
        return _acct_render(err=str(exc), status=exc.status if exc.status != 404 else 400)
    except CasdoorError as exc:
        svc.audit(actor.name, "update_binding", target_raw_name, f"FAILED: {exc}", ok=False)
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
    return redirect("/admin/accounts?msg=" + urllib.parse.quote(f"已更新「{target_disp}」的权限与数据范围"))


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
        return _acct_render(err=str(exc), status=exc.status if exc.status != 404 else 400)
    except CasdoorError as exc:
        svc.audit(actor.name, action, p["name"], f"FAILED: {exc}", ok=False)
        return _acct_render(err=f"账号操作失败：{exc}", status=502)
    target_label = _safe_display_name(p["name"], p["display"], fallback="指定账号")
    return redirect("/admin/accounts?msg=" + urllib.parse.quote(f"已完成：{_ACTIONS[action]}（{target_label}）"))


def _self_session():
    s = getattr(g, "mhero_session", None)
    if s is None or s.via != "session":
        return None
    return s


def _account_render(msg="", err="", status=200):
    from mhero_auth.policy import TEMPLATE_APP_IDS
    s = _self_session()
    is_ph = _is_phone_str(s.name)
    display_name = _safe_display_name(s.name, s.display, fallback="用户")
    scope_lbl, scope_tone, _ = _compute_account_scope(
        s.role,
        tuple(getattr(s, "regions", ()) or ()),
        tuple(getattr(s, "store_codes", ()) or ()),
        tuple(getattr(s, "store_names", ()) or ()),
    )
    eff_ids = list(TEMPLATE_APP_IDS) if s.ga else [a for a in (getattr(s, "apps", ()) or ()) if a in TEMPLATE_APP_IDS]
    resp = Response(
        render_template(
            "account.html",
            display=display_name,
            name=s.name,
            is_phone_account=is_ph,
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


def _send_otp_via_heroclaw(phone: str, code: str, ttl_minutes: int = 5) -> tuple[int, dict]:
    custom_sender = app.config.get("OTP_SENDER")
    if custom_sender is not None:
        return custom_sender(phone, code, ttl_minutes)
    hc_url = (os.getenv("MHERO_HEROCLAW_URL") or "http://127.0.0.1:9017").strip().rstrip("/")
    hc_tok = (os.getenv("MHERO_HEROCLAW_TOKEN") or "").strip()
    headers = {"Content-Type": "application/json; charset=utf-8"}
    if hc_tok:
        headers["Authorization"] = f"Bearer {hc_tok}"
    body = json.dumps({"phone": phone, "code": code, "ttl_minutes": ttl_minutes}).encode("utf-8")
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


@app.get("/_auth/login")
def otp_login_page():
    raw_next = (request.args.get("next") or "/").strip()
    sess = _self_session()
    if sess is not None:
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
        }
        return redirect(_resolve_post_login_redirect(raw_next, sso_payload), code=302)
    resp = Response(render_template("login_otp.html", next_url=raw_next or "/"), mimetype="text/html")
    resp.headers["Cache-Control"] = "no-store"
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

    now = _auth.cfg.clock()
    life = int(_auth.cfg.session_hours * 3600)
    role = str(acct.get("level") or "user")
    sso_payload = {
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
    }
    sso_sec = _auth.cfg.sso_secret or _auth.cfg.session_secret
    sso_tok = sign_sso_token(sso_sec, sso_payload)
    hub_tok = _auth._sign({**sso_payload, "app": "hub"})
    is_sec = _is_https_request()
    dest = _resolve_post_login_redirect(raw_next, sso_payload)

    resp = jsonify({"ok": True, "redirect": dest, "is_new_user": bool(acct.get("is_new_user"))})
    resp.headers["Cache-Control"] = "no-store"
    resp.headers.add(
        "Set-Cookie",
        build_sso_cookie(sso_tok, secure=is_sec, max_age=life, cookie_name=_auth.cfg.sso_cookie_name, domain=_auth.cfg.cookie_domain),
    )
    resp.headers.add("Set-Cookie", _auth._cookie(_auth.cfg.cookie_name, hub_tok, life))
    return resp, 200


@app.get("/_auth/logout")
def otp_logout():
    from mhero_auth.core import clear_sso_cookie
    is_sec = _is_https_request()
    resp = redirect("/_auth/login", code=302)
    resp.headers["Cache-Control"] = "no-store"
    seen = set()
    for cname in (_auth.cfg.sso_cookie_name, _auth.cfg.cookie_name, *_LOGOUT_CLEAR_COOKIES):
        if cname and cname not in seen:
            seen.add(cname)
            resp.headers.add("Set-Cookie", clear_sso_cookie(secure=is_sec, cookie_name=cname, domain=_auth.cfg.cookie_domain))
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
