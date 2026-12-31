"""黄页统一飞书验证码登录全链路端到端单测（/_auth/login, /_auth/otp/send, /_auth/otp/verify, /_auth/logout, /account, Impeccable + JS 校验）。"""

from __future__ import annotations

import importlib.util
import json
import os
import re
import subprocess
import time
from pathlib import Path

from mhero_auth.accounts import AccountService
from mhero_auth.core import verify_sso_ticket, verify_sso_token
from mhero_auth.otp import OtpStore
from mhero_auth.policy import DEFAULT_ROLE_TEMPLATES, get_account_binding, save_role_template

ROOT = Path(__file__).resolve().parents[1]
APP = ROOT / "app.py"


class _Clock:
    def __init__(self, start: float = 1_760_000_000.0):
        self.t = start

    def __call__(self) -> float:
        return self.t

    def advance(self, sec: float) -> None:
        self.t += sec


class _FakeCasdoor:
    def __init__(self):
        self.users: dict[str, dict] = {}
        self.roles: dict[str, dict] = {
            "mhero-admin": {"name": "mhero-admin", "users": []},
            "mhero-readonly-admin": {"name": "mhero-readonly-admin", "users": []},
            "mhero-supervisor": {"name": "mhero-supervisor", "users": []},
            "mhero-store": {"name": "mhero-store", "users": []},
        }
        for aid in ("report", "nss", "accident", "vip", "district", "cleaner", "contacts", "groups", "heroclaw", "hub"):
            self.roles[f"mhero-app-{aid}"] = {"name": f"mhero-app-{aid}", "users": []}

    def list_users(self):
        return [dict(u) for u in self.users.values()]

    def get_user(self, name):
        u = self.users.get(name)
        return dict(u) if u else None

    def list_roles(self):
        return {k: {"name": v["name"], "users": list(v["users"])} for k, v in self.roles.items()}

    def ensure_role(self, role_name, display_name=""):
        self.roles.setdefault(role_name, {"name": role_name, "users": []})
        return True

    def set_membership(self, role, user, present):
        uid = f"mhero/{user}"
        r = self.roles[role]
        have = uid in r["users"]
        if have == present:
            return False
        if present:
            r["users"].append(uid)
        else:
            r["users"] = [x for x in r["users"] if x != uid]
        return True

    def add_user(self, name, display, password, *, need_update_password=True, email="", phone="", country_code="CN"):
        self.users[name] = {
            "name": name,
            "displayName": display,
            "password": password,
            "email": email,
            "phone": phone,
            "countryCode": country_code if phone else "",
            "isForbidden": False,
            "isDeleted": False,
            "needUpdatePassword": need_update_password,
        }

    def update_user_contact(self, name, *, phone=None, country_code=None, display_name=None):
        u = self.users.get(name)
        if not u:
            return False
        if phone is not None:
            u["phone"] = phone
        if country_code is not None:
            u["countryCode"] = country_code
        if display_name is not None:
            u["displayName"] = display_name
        return True

    def set_forbidden(self, name, forbidden):
        self.users[name]["isForbidden"] = bool(forbidden)


def _load_otp_hub(monkeypatch, tmp_path: Path):
    for key in list(os.environ):
        if key.startswith("MHERO_"):
            monkeypatch.delenv(key, raising=False)
    pol_file = tmp_path / "permissions-policy.json"
    for rk in ("readonly_admin", "supervisor", "store", "user"):
        save_role_template(pol_file, rk, DEFAULT_ROLE_TEMPLATES[rk]["apps"])
    sso_sec = "S" * 48
    monkeypatch.setenv("MHERO_AUTH", "on")
    monkeypatch.setenv("MHERO_AUTH_LOGIN_MODE", "feishu_otp")
    monkeypatch.setenv("MHERO_AUTH_BASE_URL", "https://sso-after-sales.m-hero.com")
    monkeypatch.setenv("MHERO_AUTH_SESSION_SECRET", "H" * 48)
    monkeypatch.setenv("MHERO_AUTH_SSO_SECRET", sso_sec)
    monkeypatch.setenv("MHERO_AUTH_POLICY_FILE", str(pol_file))

    spec = importlib.util.spec_from_file_location(f"hub_otp_{time.time_ns()}", APP)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module._port_open = lambda *a, **k: True
    module._http_ok = lambda *a, **k: True
    module.app.config["TESTING"] = True
    module.app.config["POLICY_FILE"] = str(pol_file)
    return module, pol_file, sso_sec


def test_feishu_otp_full_login_auto_register_ticket_logout_and_ui_compliance(monkeypatch, tmp_path: Path):
    module, pol_file, sso_sec = _load_otp_hub(monkeypatch, tmp_path)
    clk = _Clock()
    module._auth.cfg.clock = clk
    otp_file = tmp_path / "auth-otp.json"
    otp_store = OtpStore(sso_sec, str(otp_file), clock=clk)
    module.app.config["OTP_STORE"] = otp_store

    fake_cd = _FakeCasdoor()
    fake_cd.add_user("13800138001", "刘明轩", "Pass123456", need_update_password=False, phone="")
    fake_cd.set_membership("mhero-admin", "13800138001", True)
    fake_cd.add_user("13800138099", "停用员工", "Pass123456", need_update_password=False, phone="13800138099")
    fake_cd.set_forbidden("13800138099", True)

    audit_file = tmp_path / "accounts-audit.log"
    svc = AccountService(fake_cd, audit_path=str(audit_file), overrides_path="")
    module.app.config["ACCOUNT_SERVICE"] = svc

    sent_codes: list[tuple[str, str, int]] = []
    feishu_dir = {
        "13800138001": ("ou_adm", "刘明轩"),
        "13900139008": ("ou_new", "林新同事"),
    }

    def fake_sender(phone: str, code: str, ttl_minutes: int):
        if phone not in feishu_dir:
            return 404, {"ok": False, "error": "phone_not_in_feishu", "message": "该手机号未绑定企业飞书账号，请核对后重试"}
        sent_codes.append((phone, code, ttl_minutes))
        oid, nm = feishu_dir[phone]
        return 200, {"ok": True, "open_id": oid, "name": nm, "message_id": "om_otp_1"}

    module.app.config["OTP_SENDER"] = fake_sender
    c = module.app.test_client()
    base_url = "https://sso-after-sales.m-hero.com"

    # 1) 未登录访问首页 -> 302 跳转 /_auth/login?next=%2F；登录页遵守 AGENTS.md + JS 语法校验
    r_home_anon = c.get("/", base_url=base_url)
    assert r_home_anon.status_code == 302
    assert r_home_anon.headers["Location"] == "/_auth/login?next=%2F"

    r_login = c.get("/_auth/login?next=%2Ftimeout%2Fgroups", base_url=base_url)
    assert r_login.status_code == 200
    login_html = r_login.get_data(as_text=True)
    assert "猛士售后智能管理" in login_html and "猛士服务运营" not in login_html and "飞书绑定手机号" in login_html and "获取验证码" in login_html
    assert "▼" not in login_html and "▾" not in login_html
    assert "ant-page-header-sub" not in login_html.split("<body", 1)[1]
    visible_login = re.sub(r"<(script|style)\b[^>]*>.*?</\1>", "", login_html, flags=re.S | re.I)
    visible_login = re.sub(r"<[^>]+>", " ", visible_login)
    for tech in ("Casdoor", "HeroClaw", "OIDC", "SQLite", "JSON"):
        assert tech not in visible_login
    scripts = re.findall(r"<script(?![^>]*src=)[^>]*>(.*?)</script>", login_html, flags=re.S | re.I)
    assert scripts
    for idx, src in enumerate(scripts):
        js_file = tmp_path / f"otp_login_{idx}.js"
        js_file.write_text(src, encoding="utf-8")
        proc = subprocess.run(["node", "--check", str(js_file)], capture_output=True, text=True)
        assert proc.returncode == 0, proc.stderr

    # 2) 停用账号发码前即拦截 403，不触发 HeroClaw 发送；非飞书手机号返回 404
    r_dis = c.post("/_auth/otp/send", json={"phone": "13800138099"}, base_url=base_url)
    assert r_dis.status_code == 403
    assert len(sent_codes) == 0

    r_nf = c.post("/_auth/otp/send", json={"phone": "13700001111"}, base_url=base_url)
    assert r_nf.status_code == 404
    assert r_nf.get_json()["error"] == "phone_not_in_feishu"

    # 3) 新企业飞书员工（13900139008）获取验证码 -> 响应与磁盘均零明文码 -> 60s 冷却拦截 -> 验码自动注册为「用户」
    r_send = c.post("/_auth/otp/send", json={"phone": "13900139008"}, base_url=base_url)
    assert r_send.status_code == 200
    send_body = r_send.get_json()
    assert send_body == {"ok": True, "cooldown": 60, "ttl_seconds": 300}
    assert len(sent_codes) == 1
    new_code = sent_codes[-1][1]
    assert new_code not in otp_file.read_text(encoding="utf-8")
    assert c.post("/_auth/otp/send", json={"phone": "13900139008"}, base_url=base_url).status_code == 429

    # 错误验证码返回剩余次数
    bad_code = "000000" if new_code != "000000" else "999999"
    r_bad = c.post("/_auth/otp/verify", json={"phone": "13900139008", "code": bad_code}, base_url=base_url)
    assert r_bad.status_code == 400 and r_bad.get_json()["remaining_attempts"] == 4

    # 正确验证码登录 -> 自动注册为 user + 签发 mh_sso & mh_hub Cookie
    r_ver = c.post(
        "/_auth/otp/verify",
        json={"phone": "13900139008", "code": new_code, "next": "/timeout/groups"},
        base_url=base_url,
    )
    assert r_ver.status_code == 200
    v_body = r_ver.get_json()
    assert v_body["ok"] is True and v_body["is_new_user"] is True and v_body["redirect"] == "/timeout/groups"
    cookies_hdr = r_ver.headers.getlist("Set-Cookie")
    sso_hdr = next(h for h in cookies_hdr if h.startswith("mh_sso="))
    assert "Path=/" in sso_hdr and "HttpOnly" in sso_hdr
    sso_val = sso_hdr.split("mh_sso=", 1)[1].split(";", 1)[0]
    parsed_sso = verify_sso_token(sso_sec, sso_val, now=clk())
    assert parsed_sso["name"] == "13900139008" and parsed_sso["dn"] == "林新同事" and parsed_sso["role"] == "user"

    # 个人中心 /account：feishu_otp 模式展示真实姓名、角色、范围与开放系统，隐藏改密表单，零手机号
    r_acc = c.get("/account", base_url=base_url)
    assert r_acc.status_code == 200
    acc_html = r_acc.get_data(as_text=True)
    assert "林新同事" in acc_html and "用户" in acc_html and "全国汇总只读" in acc_html
    assert "更改密码" not in acc_html and 'id="pw-go"' not in acc_html
    assert "13900139008" not in acc_html

    # 已登录态访问 /_auth/login：同域 next 直接 302，旧 *.41box.com 域签发 60s 一次性 ticket
    r_re = c.get("/_auth/login?next=%2Fnss%2F", base_url=base_url)
    assert r_re.status_code == 302 and r_re.headers["Location"] == "/nss/"
    r_old = c.get("/_auth/login?next=https%3A%2F%2Fstore-timeout-cleaner.41box.com%2Fgroups", base_url=base_url)
    assert r_old.status_code == 302
    loc_old = r_old.headers["Location"]
    assert loc_old.startswith("https://store-timeout-cleaner.41box.com/_auth/callback?ticket=")
    tkt_val = loc_old.split("ticket=", 1)[1]
    tkt_data = verify_sso_ticket(sso_sec, tkt_val, now=clk())
    assert tkt_data is not None and tkt_data["name"] == "13900139008" and tkt_data["next"] == "/groups"

    # 4) 全站退出登录 /_auth/logout：清除 mh_sso、mh_hub、reportdb_session 并回到 /_auth/login（绝不跳 Casdoor）
    r_lo = c.get("/_auth/logout", base_url=base_url)
    assert r_lo.status_code == 302 and r_lo.headers["Location"] == "/_auth/login"
    lo_cookies = "\n".join(r_lo.headers.getlist("Set-Cookie"))
    for cname in ("mh_sso=;", "mh_hub=;", "reportdb_session=;"):
        assert cname in lo_cookies

    # 5) 已有 11 位手机号超管登录 -> 保留 admin 身份，/admin/accounts 审计正常显示「自动注册」且零手机号，升级角色实时写入 global_role
    c.post("/_auth/otp/send", json={"phone": "13800138001"}, base_url=base_url)
    adm_code = sent_codes[-1][1]
    r_adm_ver = c.post("/_auth/otp/verify", json={"phone": "13800138001", "code": adm_code, "next": "/admin/accounts"}, base_url=base_url)
    assert r_adm_ver.status_code == 200 and r_adm_ver.get_json()["is_new_user"] is False

    r_admin_pg = c.get("/admin/accounts", base_url=base_url)
    assert r_admin_pg.status_code == 200
    admin_html = r_admin_pg.get_data(as_text=True)
    assert "自动注册" in admin_html and "林新同事" in admin_html
    vis_admin = re.sub(r"<(script|style)\b[^>]*>.*?</\1>", "", admin_html, flags=re.S | re.I)
    vis_admin = re.sub(r"<[^>]+>", " ", vis_admin)
    assert "13800138001" not in vis_admin and "13900139008" not in vis_admin

    # 超管在权限中心把林新同事升级为「督导」：写入 policy.json 的 global_role="supervisor" 且免重登生效
    r_up = c.post(
        "/admin/accounts/binding",
        data={"name": "13900139008", "level": "supervisor", "regions": ["华东区"]},
        base_url=base_url,
        follow_redirects=False,
    )
    assert r_up.status_code == 302
    b = get_account_binding("13900139008", str(pol_file))
    assert b.get("global_role") == "supervisor" and b["regions"] == ["华东区"]
