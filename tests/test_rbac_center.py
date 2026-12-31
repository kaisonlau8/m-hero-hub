"""黄页五类用户群体权限中心：卡片实时联动过滤、角色权限模板保存、督导区域/门店多选绑定、零手机号与脚本语法校验。"""

from __future__ import annotations

import importlib.util
import json
import re
import subprocess
import time
from pathlib import Path

from mhero_auth.policy import (
    DEFAULT_ROLE_TEMPLATES,
    get_account_binding,
    get_role_template_apps,
    save_account_binding,
    save_role_template,
)

_helper_path = Path(__file__).with_name("test_feedback_ui.py")
_spec = importlib.util.spec_from_file_location("hub_feedback_helper_rbac", _helper_path)
_helper = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_helper)
load_app = _helper.load_app


class FakeAccountService:
    def __init__(self, rows: list[dict]):
        self.rows = [dict(r) for r in rows]
        self.audits: list[dict] = []
        self.set_apps_calls: list[tuple[str, list[str]]] = []
        self.set_level_calls: list[tuple[str, str]] = []
        self.set_app_role_calls: list[tuple[str, str, str]] = []
        self._tokens: dict[str, tuple[str, str, dict]] = {}

    def snapshot(self):
        return [dict(r) for r in self.rows]

    def recent_audit(self, n: int = 30):
        return list(self.audits[-n:])

    def audit(self, actor: str, action: str, target: str, detail: str = "", ok: bool = True):
        self.audits.append({
            "ts": "2026-12-30 12:00:00",
            "actor": actor,
            "action": action,
            "target": target,
            "detail": detail,
            "ok": ok,
        })

    def make_token(self, actor: str, action: str, params: dict) -> str:
        tok = f"tok-{len(self._tokens) + 1}"
        self._tokens[tok] = (actor, action, dict(params))
        return tok

    def check_token(self, tok: str, actor: str, action: str, params: dict) -> bool:
        hit = self._tokens.get(tok)
        return hit == (actor, action, dict(params))

    def create(self, actor: str, name: str, display: str, password: str, level: str, apps: list[str]):
        self.rows.append({
            "name": name,
            "display": display or name,
            "level": level,
            "apps": list(apps),
            "app_roles": {},
            "disabled": False,
            "need_update_password": True,
        })
        self.audit(actor, "create", name, f"level={level} apps={','.join(apps)}")

    def set_level(self, actor: str, name: str, level: str):
        self.set_level_calls.append((name, level))
        for r in self.rows:
            if r["name"] == name:
                r["level"] = level

    def set_apps(self, actor: str, name: str, apps: list[str]):
        self.set_apps_calls.append((name, list(apps)))
        for r in self.rows:
            if r["name"] == name:
                r["apps"] = list(apps)

    def set_app_role(self, actor: str, name: str, app_id: str, app_role: str):
        self.set_app_role_calls.append((name, app_id, app_role))
        for r in self.rows:
            if r["name"] == name:
                ar = dict(r.get("app_roles") or {})
                if app_role:
                    ar[app_id] = app_role
                else:
                    ar.pop(app_id, None)
                r["app_roles"] = ar


def _sign(module, name: str, display: str, role: str, *, ga: bool = False, gr: bool = False, apps=None):
    return module._auth._sign({
        "app": "hub",
        "sub": f"sub-{name}",
        "name": name,
        "dn": display,
        "em": "",
        "role": role,
        "exp": time.time() + 3600,
        "rv": time.time() + 3600,
        "ap": list(apps or []),
        "ga": ga,
        "gr": gr,
        "iat": time.time(),
    })


def test_hub_cards_strictly_follow_five_tier_role_templates_in_real_time(monkeypatch, tmp_path: Path):
    pol_file = tmp_path / "permissions-policy.json"
    for rk in ("readonly_admin", "supervisor", "store", "user"):
        save_role_template(pol_file, rk, DEFAULT_ROLE_TEMPLATES[rk]["apps"])
    save_account_binding(pol_file, "sup_east", regions=["华东区"])
    save_account_binding(pol_file, "store_wh", store_codes=["MSCHUB002"])

    module = load_app(monkeypatch, auth="on")
    monkeypatch.setenv("MHERO_AUTH_POLICY_FILE", str(pol_file))
    module.app.config["POLICY_FILE"] = str(pol_file)
    module._auth.cfg.policy_file = str(pol_file)
    module._port_open = lambda *a, **k: True
    module._http_ok = lambda *a, **k: True
    c = module.app.test_client()

    expected = {
        ("adm", "刘超管", "admin", True, False): set(DEFAULT_ROLE_TEMPLATES["admin"]["apps"]) | {"mcp", "store_map", "heatmap"},
        ("ro", "王只读", "readonly_admin", False, True): set(DEFAULT_ROLE_TEMPLATES["readonly_admin"]["apps"]) | {"mcp", "store_map", "heatmap"},
        ("sup_east", "张华东", "supervisor", False, False): set(DEFAULT_ROLE_TEMPLATES["supervisor"]["apps"]) | {"mcp", "store_map", "heatmap"},
        ("store_wh", "武汉店长", "store", False, False): set(DEFAULT_ROLE_TEMPLATES["store"]["apps"]) | {"mcp", "store_map", "heatmap"},
        ("plain_u", "赵用户", "user", False, False): set(DEFAULT_ROLE_TEMPLATES["user"]["apps"]) | {"mcp", "store_map", "heatmap"},
    }
    for (uname, disp, role, ga, gr), exp_ids in expected.items():
        c.set_cookie("mh_hub", _sign(module, uname, disp, role, ga=ga, gr=gr), domain="hub.test")
        ids = {s["id"] for s in c.get("/api/status", base_url="http://hub.test").get_json()["services"]}
        assert ids == exp_ids, f"role={role}: got {ids}, expected {exp_ids}"

    # 实时取消 store 模板的 contacts：不重登即刻从黄页隐藏 contacts，但 mcp/store_map/heatmap 仍保留
    save_role_template(pol_file, "store", ["cleaner", "report", "nss", "accident", "vip"])
    c.set_cookie("mh_hub", _sign(module, "store_wh", "武汉店长", "store"), domain="hub.test")
    ids_after = {s["id"] for s in c.get("/api/status", base_url="http://hub.test").get_json()["services"]}
    assert "contacts" not in ids_after
    assert "groups" not in ids_after
    assert "mcp" in ids_after and "store_map" in ids_after and "heatmap" in ids_after
    assert "report" in ids_after


def test_permission_center_template_binding_store_picker_and_zero_phone_ui(monkeypatch, tmp_path: Path):
    pol_file = tmp_path / "permissions-policy.json"
    contacts_file = tmp_path / "store_directory.json"
    contacts_file.write_text(
        json.dumps(
            {
                "supervisors": [
                    {"name": "许三林", "phone": "18100001111", "regions": ["华中1区"]},
                ],
                "stores": [
                    {"code": "MSCHUB002", "name": "猛士汽车武汉光谷用户中心", "region": "华中1区", "city": "武汉市", "status": "active"},
                    {"code": "MSCSHA001", "name": "猛士汽车上海体验中心", "region": "华东区", "city": "上海市", "status": "active"},
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    for rk in ("readonly_admin", "supervisor", "store", "user"):
        save_role_template(pol_file, rk, DEFAULT_ROLE_TEMPLATES[rk]["apps"])

    module = load_app(monkeypatch, auth="on")
    monkeypatch.setenv("MHERO_AUTH_POLICY_FILE", str(pol_file))
    monkeypatch.setenv("MHERO_CONTACTS_EXPORT_PATH", str(contacts_file))
    monkeypatch.setenv("MHERO_GROUPS_DISABLE", "1")
    module.app.config["POLICY_FILE"] = str(pol_file)
    module._auth.cfg.policy_file = str(pol_file)

    fake_svc = FakeAccountService([
        {"name": "13800138000", "display": "刘明轩", "level": "admin", "apps": [], "app_roles": {}, "disabled": False, "need_update_password": False},
        {"name": "18100001111", "display": "许三林", "level": "supervisor", "apps": ["report", "hub"], "app_roles": {}, "disabled": False, "need_update_password": False},
        {"name": "13900139009", "display": "陈店长", "level": "store", "apps": ["report", "hub"], "app_roles": {}, "disabled": False, "need_update_password": False},
    ])
    module.app.config["ACCOUNT_SERVICE"] = fake_svc

    c = module.app.test_client()
    c.set_cookie("mh_hub", _sign(module, "13800138000", "刘明轩", "admin", ga=True), domain="hub.test")

    # 1) GET /admin/accounts：展示五类模板矩阵、多维筛选、督导自动匹配华中区、110门店选择器、1360px、零手机号、零倒三角、JS 合法
    r_page = c.get("/admin/accounts", base_url="http://hub.test")
    assert r_page.status_code == 200
    html = r_page.get_data(as_text=True)
    assert "max-width: 1280px" not in html
    assert "五类用户群体权限模板" in html
    assert "当前管理员：" not in html
    assert 'id="acct-table" data-ds-primary' in html
    assert 'id="role-template-table" data-ds-primary data-cards="off"' in html
    assert "table-layout: fixed;" in html
    assert "DMS 同步" in html and "VIP 保养" in html
    assert "华中区（本区可写）" in html
    assert "未绑定门店" in html
    assert "猛士汽车武汉光谷用户中心" in html
    assert "猛士汽车上海体验中心" in html
    assert "▼" not in html and "▾" not in html
    assert "ant-page-header-sub" not in html.split("<body", 1)[1]

    visible = re.sub(r"<(script|style)\b[^>]*>.*?</\1>", "", html, flags=re.S | re.I)
    visible = re.sub(r"<[^>]+>", " ", visible)
    for ph in ("13800138000", "18100001111", "13900139009"):
        assert ph not in visible
    assert "刘明轩" in visible and "许三林" in visible and "陈店长" in visible

    scripts = re.findall(r"<script(?![^>]*src=)(?![^>]*application/json)[^>]*>(.*?)</script>", html, flags=re.S | re.I)
    assert scripts
    for idx, src in enumerate(scripts):
        js_file = tmp_path / f"acct_js_{idx}.js"
        js_file.write_text(src, encoding="utf-8")
        proc = subprocess.run(["node", "--check", str(js_file)], capture_output=True, text=True)
        assert proc.returncode == 0, proc.stderr

    # 2) POST /admin/accounts/template：锁定 admin 拒绝 400；更新 store 模板原子写入并同步同角色账号
    assert c.post("/admin/accounts/template", data={"role": "admin", "apps": ["report"]}, base_url="http://hub.test").status_code == 400
    r_tpl = c.post(
        "/admin/accounts/template",
        data={"role": "store", "apps": ["contacts", "report", "nss"]},
        base_url="http://hub.test",
        follow_redirects=False,
    )
    assert r_tpl.status_code == 302
    assert set(get_role_template_apps("store", str(pol_file))) == {"contacts", "report", "nss"}
    assert any(u == "13900139009" for u, _ in fake_svc.set_apps_calls)

    # 3) POST /admin/accounts/binding：为陈店长绑定双门店（集团多店）+ 自定义系统覆盖 + 单系统角色
    r_bind = c.post(
        "/admin/accounts/binding",
        data={
            "name": "13900139009",
            "level": "store",
            "store_codes": ["MSCHUB002", "MSCSHA001"],
            "use_template_apps": "0",
            "custom_apps": ["report", "vip"],
            "app_role_app": "report",
            "app_role_val": "readonly_admin",
        },
        base_url="http://hub.test",
        follow_redirects=False,
    )
    assert r_bind.status_code == 302
    assert "13900139009" not in r_bind.headers["Location"]
    b = get_account_binding("13900139009", str(pol_file))
    assert b["store_codes"] == ["MSCHUB002", "MSCSHA001"]
    assert b["use_template_apps"] is False
    assert b["custom_apps"] == ["report", "vip"]
    assert ("13900139009", "report", "readonly_admin") in fake_svc.set_app_role_calls

    # 4) 重新渲染页面确认集团多店标签、零手机号审计记录与顶部作用域展示
    html_after = c.get("/admin/accounts", base_url="http://hub.test").get_data(as_text=True)
    assert "等 2 家门店（只读）" in html_after
    visible_after = re.sub(r"<(script|style)\b[^>]*>.*?</\1>", "", html_after, flags=re.S | re.I)
    visible_after = re.sub(r"<[^>]+>", " ", visible_after)
    assert "13900139009" not in visible_after
    assert "陈店长" in visible_after

    # 5) 门店账号登录黄页首页：.hub-user 显示「门店」角色标签 + 门店作用域，零手机号
    c.set_cookie("mh_hub", _sign(module, "13900139009", "陈店长", "store"), domain="hub.test")
    home_store = c.get("/", base_url="http://hub.test").get_data(as_text=True)
    assert "陈店长" in home_store
    assert "门店" in home_store
    assert "2 家门店" in home_store
    assert "13900139009" not in home_store
