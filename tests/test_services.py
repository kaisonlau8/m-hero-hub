"""黄页服务登记：门店管理 / 一客一档已下线封存（2026-10-19），专用 /healthz 探活机制保留。"""
import importlib.util
import json
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

_helper_path = Path(__file__).with_name("test_feedback_ui.py")
_spec = importlib.util.spec_from_file_location("hub_feedback_helper_services", _helper_path)
_helper = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_helper)
load_app = _helper.load_app


def test_archived_entries_removed(monkeypatch):
    module = load_app(monkeypatch)
    ids = {s["id"] for s in module._SERVICE_DEFS}
    assert "stores" not in ids
    assert "ykyd" not in ids
    names = {s["name"] for s in module._SERVICE_DEFS}
    assert "门店管理" not in names and "一客一档" not in names
    rows = module.probe_services()
    assert all(r["id"] not in ("stores", "ykyd") for r in rows)


def test_health_probe_still_supported(monkeypatch):
    module = load_app(monkeypatch)
    calls = []
    module._port_open = lambda *a, **k: True
    module._http_ok = lambda url, timeout=1.2: calls.append(url) or True
    module._SERVICE_DEFS = module._SERVICE_DEFS + [{"id": "x", "icon": "shop", "name": "x", "desc": "", "local": "http://127.0.0.1:9999", "port": 9999, "accent": "blue", "health": "/healthz"}]
    row = next(r for r in module.probe_services() if r["id"] == "x")
    assert row["online"] is True
    assert "http://127.0.0.1:9999/healthz" in calls
    assert "http://127.0.0.1:9999/" not in calls


def test_api_status_legacy_probe_paths(monkeypatch):
    module = load_app(monkeypatch)
    calls = []
    module._port_open = lambda *a, **k: False
    module._http_ok = lambda url, timeout=1.2: calls.append(url) or True
    payload = module.app.test_client().get("/api/status").get_json()
    assert all(s["id"] not in ("stores", "ykyd") for s in payload["services"])
    assert "http://127.0.0.1:9000/healthz" in calls
    assert "http://127.0.0.1:9002/" in calls
    assert not any(":9014" in u or ":9011" in u for u in calls)


def test_example_config_has_no_archived_hosts():
    data = json.loads((ROOT / "config" / "services.local.json.example").read_text(encoding="utf-8"))
    assert "stores" not in data and "ykyd" not in data


STORE_MAP_URL = "https://storelocation-m-hero.41box.com"
HEATMAP_URL = "https://m-hero-top30-cities-map-heat.41box.com"


def _limited_session(module, apps):
    return module._auth._sign({
        "app": "hub", "sub": "bob", "name": "bob", "dn": "鲍勃", "em": "",
        "role": "user", "exp": time.time() + 3600, "rv": time.time() + 3600,
        "ap": list(apps), "ga": False, "gr": False, "iat": time.time(),
    })


def test_store_map_card_defaults_to_public_site(monkeypatch):
    module = load_app(monkeypatch)
    svc = next(s for s in module._SERVICE_DEFS if s["id"] == "store_map")
    assert svc["name"] == "售后网点地图"
    assert "一网" in svc["desc"] and "二网" in svc["desc"]
    assert svc.get("always_visible") is True
    assert not svc.get("port")
    assert svc["local"].rstrip("/") == STORE_MAP_URL
    sprite = (ROOT / "ds" / "sprite.svg").read_text(encoding="utf-8")
    assert f'id="i-{svc["icon"]}"' in sprite


def test_store_map_visible_to_logged_in_user_without_app_grant(monkeypatch):
    module = load_app(monkeypatch, auth="on")
    module._auth.cfg.require_app = True
    module._port_open = lambda *a, **k: False
    module._http_ok = lambda url, timeout=1.2: True
    client = module.app.test_client()
    client.set_cookie("mh_hub", _limited_session(module, ["nss"]), domain="hub.test")
    payload = client.get("/api/status", base_url="http://hub.test").get_json()
    ids = {s["id"] for s in payload["services"]}
    assert "store_map" in ids
    assert "nss" in ids
    assert "accident" not in ids


def test_store_map_visible_when_auth_off(monkeypatch):
    module = load_app(monkeypatch)
    module._port_open = lambda *a, **k: False
    module._http_ok = lambda url, timeout=1.2: False
    ids = {s["id"] for s in module.probe_services()}
    assert "store_map" in ids
    assert "nss" in ids


def test_store_map_health_probes_resolved_url_not_a_local_port(monkeypatch):
    module = load_app(monkeypatch)
    module._load_public_urls = lambda: {}
    ports = []
    urls = []
    module._port_open = lambda port, *a, **k: ports.append(port) or False
    module._http_ok = lambda url, timeout=1.2: urls.append(url) or True
    row = next(r for r in module.probe_services() if r["id"] == "store_map")
    assert row["online"] is True
    assert row["local_up"] is False
    assert row["url"].rstrip("/") == STORE_MAP_URL
    assert STORE_MAP_URL + "/" in urls
    assert ports == [s["port"] for s in module._SERVICE_DEFS if s.get("port")]

    module._load_public_urls = lambda: {"store_map": "https://maps.example.test"}
    urls.clear()
    module._http_ok = lambda url, timeout=1.2: urls.append(url) or False
    row = next(r for r in module.probe_services() if r["id"] == "store_map")
    assert row["url"] == "https://maps.example.test"
    assert row["online"] is False
    assert "https://maps.example.test/" in urls


def test_example_config_documents_store_map():
    data = json.loads((ROOT / "config" / "services.local.json.example").read_text(encoding="utf-8"))
    assert data["store_map"].rstrip("/") == STORE_MAP_URL


def test_heatmap_card_defaults_to_public_site(monkeypatch):
    module = load_app(monkeypatch)
    ids = [s["id"] for s in module._SERVICE_DEFS]
    # 热力图紧随售后网点地图，方便同属公网静态站点的一组卡片排列在一起
    assert ids.index("heatmap") == ids.index("store_map") + 1
    svc = module._SERVICE_DEFS[ids.index("heatmap")]
    assert svc["name"] == "30城客户热力图"
    assert "TOP 30" in svc["desc"] and "门店" in svc["desc"]
    assert svc.get("always_visible") is True
    assert not svc.get("port")
    assert svc["local"].rstrip("/") == HEATMAP_URL
    assert svc["accent"] in {"blue", "green", "orange", "red", "purple"}
    assert svc["icon"] != "shop"
    sprite = (ROOT / "ds" / "sprite.svg").read_text(encoding="utf-8")
    assert f'id="i-{svc["icon"]}"' in sprite


def test_heatmap_visible_to_logged_in_user_without_app_grant(monkeypatch):
    module = load_app(monkeypatch, auth="on")
    module._auth.cfg.require_app = True
    module._port_open = lambda *a, **k: False
    module._http_ok = lambda url, timeout=1.2: True
    client = module.app.test_client()
    client.set_cookie("mh_hub", _limited_session(module, ["nss"]), domain="hub.test")
    payload = client.get("/api/status", base_url="http://hub.test").get_json()
    ids = {s["id"] for s in payload["services"]}
    assert "heatmap" in ids
    assert "nss" in ids
    assert "accident" not in ids


def test_heatmap_health_probes_resolved_url_not_a_local_port(monkeypatch):
    module = load_app(monkeypatch)
    module._load_public_urls = lambda: {}
    ports = []
    urls = []
    module._port_open = lambda port, *a, **k: ports.append(port) or False
    module._http_ok = lambda url, timeout=1.2: urls.append(url) or True
    row = next(r for r in module.probe_services() if r["id"] == "heatmap")
    assert row["online"] is True
    assert row["local_up"] is False
    assert row["url"].rstrip("/") == HEATMAP_URL
    assert HEATMAP_URL + "/" in urls
    # 热力图自身不占本地端口，只探其它卡片的端口
    assert ports == [s["port"] for s in module._SERVICE_DEFS if s.get("port")]

    module._load_public_urls = lambda: {"heatmap": "https://heat.example.test"}
    urls.clear()
    module._http_ok = lambda url, timeout=1.2: urls.append(url) or False
    row = next(r for r in module.probe_services() if r["id"] == "heatmap")
    assert row["url"] == "https://heat.example.test"
    assert row["online"] is False
    assert "https://heat.example.test/" in urls
    assert HEATMAP_URL + "/" not in urls


def test_example_config_documents_heatmap():
    data = json.loads((ROOT / "config" / "services.local.json.example").read_text(encoding="utf-8"))
    assert data["heatmap"].rstrip("/") == HEATMAP_URL


def test_contacts_card_registered_and_policy_controlled(monkeypatch):
    module = load_app(monkeypatch, auth="on")
    module._auth.cfg.require_app = True
    svc = next(s for s in module._SERVICE_DEFS if s["id"] == "contacts")
    assert svc["group"] == "platform"
    assert svc["name"] == "猛士联络人"
    assert svc["port"] == 9015
    assert svc["health"] == "/healthz"
    assert not svc.get("always_visible")
    sprite = (ROOT / "ds" / "sprite.svg").read_text(encoding="utf-8")
    assert f'id="i-{svc["icon"]}"' in sprite
    module._port_open = lambda *a, **k: True
    module._http_ok = lambda url, timeout=1.2: True
    client = module.app.test_client()
    client.set_cookie("mh_hub", _limited_session(module, ["nss"]), domain="hub.test")
    ids_without = {s["id"] for s in client.get("/api/status", base_url="http://hub.test").get_json()["services"]}
    assert "contacts" not in ids_without
    client.set_cookie("mh_hub", _limited_session(module, ["nss", "contacts"]), domain="hub.test")
    ids_with = {s["id"] for s in client.get("/api/status", base_url="http://hub.test").get_json()["services"]}
    assert "contacts" in ids_with
    data = json.loads((ROOT / "config" / "services.local.json.example").read_text(encoding="utf-8"))
    assert "contacts" in data


def test_groups_card_registered_and_policy_controlled(monkeypatch):
    module = load_app(monkeypatch, auth="on")
    module._auth.cfg.require_app = True
    svc = next(s for s in module._SERVICE_DEFS if s["id"] == "groups")
    assert svc["name"] == "门店与用户分群"
    assert svc["desc"] == "在网门店名录、门店关联、车主档案、车辆档案与用户分群"
    assert "清洗" not in svc["desc"] and "客户群归属" not in svc["desc"]
    for kw in ("车主档案", "车辆档案", "用户分群"):
        assert kw in (svc.get("keywords") or [])
        hits = module.search_services(kw)
        assert any(item["id"] == "groups" for item in hits)
    cleaner = next(s for s in module._SERVICE_DEFS if s["id"] == "cleaner")
    assert cleaner["name"] == "企业微信管理"
    assert "客户群归属" in cleaner["desc"]
    assert "超时机器人统计" not in cleaner["name"]
    assert svc["port"] == 9016
    assert svc["health"] == "/healthz"
    assert not svc.get("always_visible")
    sprite = (ROOT / "ds" / "sprite.svg").read_text(encoding="utf-8")
    assert f'id="i-{svc["icon"]}"' in sprite
    module._port_open = lambda *a, **k: True
    module._http_ok = lambda url, timeout=1.2: True
    client = module.app.test_client()
    client.set_cookie("mh_hub", _limited_session(module, ["nss"]), domain="hub.test")
    ids_without = {s["id"] for s in client.get("/api/status", base_url="http://hub.test").get_json()["services"]}
    assert "groups" not in ids_without
    client.set_cookie("mh_hub", _limited_session(module, ["nss", "groups"]), domain="hub.test")
    ids_with = {s["id"] for s in client.get("/api/status", base_url="http://hub.test").get_json()["services"]}
    assert "groups" in ids_with
    data = json.loads((ROOT / "config" / "services.local.json.example").read_text(encoding="utf-8"))
    assert "groups" in data


def test_heroclaw_card_registered(monkeypatch):
    module = load_app(monkeypatch, auth="on")
    module._auth.cfg.require_app = True
    svc = next(s for s in module._SERVICE_DEFS if s["id"] == "heroclaw")
    assert svc["name"] == "HeroClaw通知控制台"
    assert svc["port"] == 9017
    assert svc["health"] == "/healthz"
    sprite = (ROOT / "ds" / "sprite.svg").read_text(encoding="utf-8")
    assert f'id="i-{svc["icon"]}"' in sprite
    module._port_open = lambda *a, **k: True
    module._http_ok = lambda url, timeout=1.2: True
    client = module.app.test_client()
    client.set_cookie("mh_hub", _limited_session(module, ["nss"]), domain="hub.test")
    ids_unauth = {s["id"] for s in client.get("/api/status", base_url="http://hub.test").get_json()["services"]}
    assert "heroclaw" not in ids_unauth
    client.set_cookie("mh_hub", _limited_session(module, ["nss", "heroclaw"]), domain="hub.test")
    ids_auth = {s["id"] for s in client.get("/api/status", base_url="http://hub.test").get_json()["services"]}
    assert "heroclaw" in ids_auth
    data = json.loads((ROOT / "config" / "services.local.json.example").read_text(encoding="utf-8"))
    assert "heroclaw" in data


def test_hub_groups_four_core_mid_platforms(monkeypatch):
    module = load_app(monkeypatch)
    module._port_open = lambda *a, **k: True
    module._http_ok = lambda *a, **k: True
    html = module.app.test_client().get("/").get_data(as_text=True)
    assert 'data-group="platform"' in html
    assert "核心中台" in html and "业务应用" in html and "网点与热力图" in html
    platform_ids = [s["id"] for s in module._SERVICE_DEFS if s.get("group") == "platform"]
    assert platform_ids == ["district", "contacts", "groups", "heroclaw", "mcp"]
    # 验证渲染的「核心中台」分组包含全部 5 张卡片（含猛士售后MCP）
    plat_start = html.find('data-group="platform"')
    biz_start = html.find('data-group="business"')
    assert plat_start != -1 and biz_start > plat_start
    plat_section = html[plat_start:biz_start]
    for title in ("DMS 数据同步控制台", "猛士联络人", "门店与用户分群", "HeroClaw通知控制台", "猛士售后MCP"):
        assert title in plat_section
    acct_tpl = (ROOT / "templates" / "accounts_data.html").read_text(encoding="utf-8")
    assert "role-template-table" in acct_tpl


def test_mcp_card_all_five_roles_no_probe_and_env_override(monkeypatch, tmp_path):
    from mhero_auth.policy import DEFAULT_ROLE_TEMPLATES, save_role_template

    default_url = "https://m-hero.feishu.cn/docx/DAQpdHOlooUWbCxVX5nc6BchnAe"
    monkeypatch.delenv("MHERO_MCP_DOC_URL", raising=False)
    pol_file = tmp_path / "permissions-policy.json"
    for rk in ("readonly_admin", "supervisor", "store", "user"):
        save_role_template(pol_file, rk, DEFAULT_ROLE_TEMPLATES[rk]["apps"])

    module = load_app(monkeypatch, auth="on")
    monkeypatch.setenv("MHERO_AUTH_POLICY_FILE", str(pol_file))
    module.app.config["POLICY_FILE"] = str(pol_file)
    module._auth.cfg.policy_file = str(pol_file)
    module._auth.cfg.require_app = True

    svc = next(s for s in module._SERVICE_DEFS if s["id"] == "mcp")
    assert svc["group"] == "platform"
    assert svc["icon"] == "control"
    assert svc["name"] == "猛士售后MCP"
    assert svc["accent"] == "purple"
    assert svc.get("always_visible") is True
    assert svc.get("no_probe") is True
    assert not svc.get("port")
    sprite = (ROOT / "ds" / "sprite.svg").read_text(encoding="utf-8")
    assert 'id="i-control"' in sprite

    for kw in ("MCP", "AI", "OAuth", "接入指南", "猛士售后MCP"):
        assert any(item["id"] == "mcp" for item in module.search_services(kw))

    # 不做端口/HTTP 探活，且即使全站探活失败仍恒定在线
    probed_urls = []
    module._port_open = lambda *a, **k: False
    module._http_ok = lambda url, timeout=1.2: probed_urls.append(url) or False

    c = module.app.test_client()
    five_roles = [
        ("u_adm", "超管甲", "admin", True, False),
        ("u_ro", "只读乙", "readonly_admin", False, True),
        ("u_sup", "督导丙", "supervisor", False, False),
        ("u_st", "店长丁", "store", False, False),
        ("u_usr", "员工戊", "user", False, False),
    ]
    for uname, dn, role, ga, gr in five_roles:
        tok = module._auth._sign({
            "app": "hub", "sub": uname, "name": uname, "dn": dn, "em": "",
            "role": role, "exp": time.time() + 3600, "rv": time.time() + 3600,
            "ap": ["hub"], "ga": ga, "gr": gr, "iat": time.time(),
        })
        c.set_cookie("mh_hub", tok, domain="hub.test")
        probed_urls.clear()
        resp = c.get("/", base_url="http://hub.test")
        assert resp.status_code == 200, role
        html = resp.get_data(as_text=True)
        assert 'data-id="mcp"' in html, role
        assert "猛士售后MCP" in html, role
        assert f'href="{default_url}" target="_blank" rel="noopener noreferrer"' in html, role
        assert not any("feishu.cn" in u for u in probed_urls)
        api = c.get("/api/status", base_url="http://hub.test").get_json()
        mcp_row = next(s for s in api["services"] if s["id"] == "mcp")
        assert mcp_row["online"] is True and mcp_row["url"] == default_url

    # 不进入 /access-requests 待申请系统列表
    c.set_cookie("mh_hub", module._auth._sign({
        "app": "hub", "sub": "u_usr", "name": "u_usr", "dn": "员工戊", "em": "",
        "role": "user", "exp": time.time() + 3600, "rv": time.time() + 3600,
        "ap": ["hub"], "ga": False, "gr": False, "iat": time.time(),
    }), domain="hub.test")
    req_html = c.get("/access-requests", base_url="http://hub.test").get_data(as_text=True)
    assert 'value="mcp"' not in req_html

    # 环境变量 MHERO_MCP_DOC_URL 优先覆盖默认飞书文档地址
    custom_url = "https://m-hero.feishu.cn/docx/CustomGuideToken123"
    monkeypatch.setenv("MHERO_MCP_DOC_URL", custom_url)
    api_override = c.get("/api/status", base_url="http://hub.test").get_json()
    assert next(s for s in api_override["services"] if s["id"] == "mcp")["url"] == custom_url


def test_api_status_concurrent_and_never_502_on_probe_exception(monkeypatch):
    module = load_app(monkeypatch)
    module._port_open = lambda *a, **k: False

    def flaky_http(url, timeout=1.2):
        if "storelocation" in url:
            raise RuntimeError("simulated upstream failure")
        return True

    module._http_ok = flaky_http
    resp = module.app.test_client().get("/api/status")
    assert resp.status_code == 200
    svcs = resp.get_json()["services"]
    assert len(svcs) == len(module._SERVICE_DEFS)
    sm = next(s for s in svcs if s["id"] == "store_map")
    assert sm["online"] is False
    assert any(s["online"] is True for s in svcs)


def test_hub_accounts_and_profile_prefer_real_name_and_hide_phones(monkeypatch):
    import re

    module = load_app(monkeypatch, auth="on")

    class Svc:
        def snapshot(self):
            return [
                {"name": "13800138001", "display": "张超管", "level": "admin", "apps": [], "disabled": False, "need_update_password": False},
                {"name": "13900139002", "display": "李督导", "level": "supervisor", "apps": ["report", "hub"], "disabled": False, "need_update_password": False},
            ]

        def recent_audit(self, n):
            return [
                {"ts": "2026-12-29 10:00:00", "actor": "13800138001", "action": "set_apps", "target": "13900139002", "detail": "report -> report,groups", "ok": True},
            ]

    module.app.config["ACCOUNT_SERVICE"] = Svc()
    tok = module._auth._sign({
        "app": "hub", "sub": "u1", "name": "13800138001", "dn": "张超管", "em": "",
        "role": "admin", "exp": time.time() + 3600, "rv": time.time() + 3600,
        "ap": ["hub"], "ga": True, "iat": time.time(),
    })
    c = module.app.test_client()
    c.set_cookie("mh_hub", tok, domain="hub.test")

    # /account 不展示 11 位手机号，只展示真实姓名
    r_prof = c.get("/account", base_url="http://hub.test")
    assert r_prof.status_code == 200
    prof_html = r_prof.get_data(as_text=True)
    assert "张超管" in prof_html
    assert "13800138001" not in prof_html

    # /admin/accounts 表格可见文本与操作记录展示真实姓名、零手机号、零解释段落
    r_acc = c.get("/admin/accounts", base_url="http://hub.test")
    assert r_acc.status_code == 200
    acc_html = r_acc.get_data(as_text=True)
    visible = re.sub(r"<(script|style)\b[^>]*>.*?</\1>", "", acc_html, flags=re.S | re.I)
    visible = re.sub(r"<[^>]+>", " ", visible)
    assert "张超管" in visible and "李督导" in visible
    assert "13800138001" not in visible and "13900139002" not in visible
    assert "超级管理员拥有全部系统及账号管理权限" not in visible
    assert "新账号及重置密码后的账号首次登录须修改密码" not in visible


def test_hub_portal_search_hits_groups_owner_vehicle_cohorts_and_js_valid(monkeypatch, tmp_path):
    import re
    import subprocess

    module = load_app(monkeypatch)
    module._port_open = lambda *a, **k: True
    module._http_ok = lambda *a, **k: True
    c = module.app.test_client()

    # 1) /api/status?q=... 支持按「车主档案」「车辆档案」「用户分群」精确命中 groups
    for kw in ("车主档案", "车辆档案", "用户分群"):
        resp = c.get(f"/api/status?q={kw}")
        assert resp.status_code == 200
        ids = [s["id"] for s in resp.get_json()["services"]]
        assert "groups" in ids, f"keyword {kw} did not match groups: {ids}"

    # 2) 首页 HTML 含搜索输入框与 data-keywords，严守 AGENTS.md（零副标题、零倒三角），且内联脚本通过 node --check
    html = c.get("/").get_data(as_text=True)
    assert ".hub-card[hidden], .hub-section[hidden], #hub-search-empty[hidden]" in html
    assert "display: none !important;" in html
    body_html = html.split("<body", 1)[1]
    assert 'id="hub-search"' in body_html
    assert 'data-keywords="' in body_html
    assert "车主档案" in body_html and "车辆档案" in body_html and "用户分群" in body_html
    assert "ant-page-header-sub" not in body_html
    assert "▼" not in body_html and "▾" not in body_html

    scripts = re.findall(r"<script(?![^>]*src=)[^>]*>(.*?)</script>", html, flags=re.S | re.I)
    assert scripts
    for idx, src in enumerate(scripts):
        js_path = tmp_path / f"hub_inline_{idx}.js"
        js_path.write_text(src, encoding="utf-8")
        proc = subprocess.run(["node", "--check", str(js_path)], capture_output=True, text=True)
        assert proc.returncode == 0, proc.stderr
