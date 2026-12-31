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

    def check_password(self, name, password):
        u = self.users.get(name)
        return bool(u and u.get("password") == password)

    def set_password(self, name, password, *, need_update_password=True):
        u = self.users[name]
        u["password"] = password
        u["needUpdatePassword"] = bool(need_update_password)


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

    # 正确验证码登录 -> 自动注册为 user + 强制首次设密（npw=True）+ 签发 mh_sso & mh_hub Cookie
    r_ver = c.post(
        "/_auth/otp/verify",
        json={"phone": "13900139008", "code": new_code, "next": "/timeout/groups"},
        base_url=base_url,
    )
    assert r_ver.status_code == 200
    v_body = r_ver.get_json()
    assert v_body["ok"] is True and v_body["is_new_user"] is True and v_body["need_password_setup"] is True
    assert v_body["redirect"] == "/_auth/set-password?next=%2Ftimeout%2Fgroups"
    cookies_hdr = r_ver.headers.getlist("Set-Cookie")
    sso_hdr = next(h for h in cookies_hdr if h.startswith("mh_sso="))
    assert "Path=/" in sso_hdr and "HttpOnly" in sso_hdr
    sso_val = sso_hdr.split("mh_sso=", 1)[1].split(";", 1)[0]
    parsed_sso = verify_sso_token(sso_sec, sso_val, now=clk())
    assert parsed_sso["name"] == "13900139008" and parsed_sso["dn"] == "林新同事" and parsed_sso["role"] == "user" and parsed_sso["npw"] is True

    # 未完成设密前，访问任何页面或 API 均被全站强制拦截至 /_auth/set-password（API 返回 403）
    r_blk_page = c.get("/account", base_url=base_url, headers={"Accept": "text/html"})
    assert r_blk_page.status_code == 302
    assert r_blk_page.headers["Location"] == "https://sso-after-sales.m-hero.com/_auth/set-password?next=%2Faccount"
    r_blk_api = c.get("/api/status", base_url=base_url, headers={"Accept": "application/json"})
    assert r_blk_api.status_code == 403 and r_blk_api.get_json()["error"] == "password_setup_required"

    # GET /_auth/set-password 展示干净设密页，遵守 AGENTS.md + node --check
    r_sp = c.get("/_auth/set-password?next=%2Ftimeout%2Fgroups", base_url=base_url)
    assert r_sp.status_code == 200
    sp_html = r_sp.get_data(as_text=True)
    assert "设置登录密码" in sp_html and "林新同事" in sp_html and "完成设置并进入系统" in sp_html
    assert "▼" not in sp_html and "▾" not in sp_html
    for idx, src in enumerate(re.findall(r"<script(?![^>]*src=)[^>]*>(.*?)</script>", sp_html, flags=re.S | re.I)):
        js_file = tmp_path / f"set_pw_{idx}.js"
        js_file.write_text(src, encoding="utf-8")
        proc = subprocess.run(["node", "--check", str(js_file)], capture_output=True, text=True)
        assert proc.returncode == 0, proc.stderr

    # 弱密码被拒，强密码完成设密 -> 刷新 npw=False Cookie 并跳转原目标
    r_sp_bad = c.post(
        "/_auth/set-password",
        json={"new_password": "weak", "confirm_password": "weak", "next": "/timeout/groups"},
        headers={"X-Requested-With": "XMLHttpRequest", "Accept": "application/json"},
        base_url=base_url,
    )
    assert r_sp_bad.status_code == 400
    r_sp_ok = c.post(
        "/_auth/set-password",
        json={"new_password": "InitStrong2026", "confirm_password": "InitStrong2026", "next": "/timeout/groups"},
        headers={"X-Requested-With": "XMLHttpRequest", "Accept": "application/json"},
        base_url=base_url,
    )
    assert r_sp_ok.status_code == 200
    assert r_sp_ok.get_json()["redirect"] == "/timeout/groups"
    sso_hdr2 = next(h for h in r_sp_ok.headers.getlist("Set-Cookie") if h.startswith("mh_sso="))
    assert verify_sso_token(sso_sec, sso_hdr2.split("mh_sso=", 1)[1].split(";", 1)[0], now=clk())["npw"] is False

    # 个人中心 /account：展示真实姓名、角色、范围、开放系统与「修改登录密码」卡片，零手机号；支持 AJAX 自助改密
    r_acc = c.get("/account", base_url=base_url)
    assert r_acc.status_code == 200
    acc_html = r_acc.get_data(as_text=True)
    assert "林新同事" in acc_html and "用户" in acc_html and "全国汇总只读" in acc_html
    assert "修改登录密码" in acc_html and 'id="pw-go"' in acc_html
    assert "13900139008" not in acc_html
    for idx, src in enumerate(re.findall(r"<script(?![^>]*src=)[^>]*>(.*?)</script>", acc_html, flags=re.S | re.I)):
        js_file = tmp_path / f"acc_pw_{idx}.js"
        js_file.write_text(src, encoding="utf-8")
        proc = subprocess.run(["node", "--check", str(js_file)], capture_output=True, text=True)
        assert proc.returncode == 0, proc.stderr

    r_chg_ok = c.post(
        "/account/password",
        json={"old": "InitStrong2026", "new": "ChangedPass2027", "new2": "ChangedPass2027"},
        headers={"X-Requested-With": "XMLHttpRequest", "Accept": "application/json"},
        base_url=base_url,
    )
    assert r_chg_ok.status_code == 200 and r_chg_ok.get_json()["ok"] is True
    assert fake_cd.check_password("13900139008", "ChangedPass2027") is True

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

    # 4) 全站退出登录 /_auth/logout：清除 mh_sso、mh_hub、reportdb_session 并回到 /_auth/login?manual=1（绝不跳 Casdoor / 防飞书端内死循环）
    r_lo = c.get("/_auth/logout", base_url=base_url)
    assert r_lo.status_code == 302 and r_lo.headers["Location"] == "/_auth/login?manual=1"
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


def test_feishu_oauth_full_flow_candidate_match_auto_register_disabled_ua_antiloop_csrf(monkeypatch, tmp_path: Path):
    import hashlib
    import urllib.parse

    module, pol_file, sso_sec = _load_otp_hub(monkeypatch, tmp_path)
    monkeypatch.setenv("HEROCLAW_FEISHU_APP_ID", "cli_a999_feishu")
    monkeypatch.setenv("HEROCLAW_FEISHU_APP_SECRET", "sec_a999_feishu")

    clk = _Clock()
    module._auth.cfg.clock = clk
    fake_cd = _FakeCasdoor()
    fake_cd.add_user("13800138001", "刘明轩", "Pass123456", need_update_password=False, phone="")
    fake_cd.set_membership("mhero-admin", "13800138001", True)
    fake_cd.add_user("13800138099", "停用员工", "Pass123456", need_update_password=False, phone="13800138099")
    fake_cd.set_forbidden("13800138099", True)

    audit_file = tmp_path / "accounts-audit.log"
    svc = AccountService(fake_cd, audit_path=str(audit_file), overrides_path="")
    module.app.config["ACCOUNT_SERVICE"] = svc

    base_url = "https://sso-after-sales.m-hero.com"
    c = module.app.test_client()

    # 1) 默认展示「飞书验证码登录（飞书 OTP）」为主面板 + 底部双方式「通过飞书登录」/「通过密码登录」，零工程词、JS 语法通过
    r_pc = c.get("/_auth/login?next=%2Freport%2F", base_url=base_url, headers={"User-Agent": "Mozilla/5.0 Chrome/125"})
    assert r_pc.status_code == 200
    pc_html = r_pc.get_data(as_text=True)
    assert "飞书绑定手机号" in pc_html and "其他登录方式" in pc_html and "通过飞书登录" in pc_html and "通过密码登录" in pc_html
    assert "/_auth/feishu/login?next=%2Freport%2F" in pc_html
    assert "▼" not in pc_html and "▾" not in pc_html
    visible_pc = re.sub(r"<(script|style)\b[^>]*>.*?</\1>", "", pc_html, flags=re.S | re.I)
    visible_pc = re.sub(r"<[^>]+>", " ", visible_pc)
    for tech in ("OAuth", "Casdoor", "HeroClaw", "OIDC", "open_id", "SQLite", "JSON"):
        assert tech not in visible_pc
    for idx, src in enumerate(re.findall(r"<script(?![^>]*src=)[^>]*>(.*?)</script>", pc_html, flags=re.S | re.I)):
        js_file = tmp_path / f"oauth_login_{idx}.js"
        js_file.write_text(src, encoding="utf-8")
        proc = subprocess.run(["node", "--check", str(js_file)], capture_output=True, text=True)
        assert proc.returncode == 0, proc.stderr

    # 2) 飞书内嵌浏览器（UA 含 Lark/ 或 Feishu/）也不再自动跳走，同样默认进入飞书 OTP 登录页；?mode=password 直达密码面板
    feishu_ua = {"User-Agent": "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0) AppleWebKit/605.1.15 Lark/7.22.0"}
    r_feishu_view = c.get("/_auth/login?next=%2Fcontacts%2F", base_url=base_url, headers=feishu_ua)
    assert r_feishu_view.status_code == 200
    assert "飞书绑定手机号" in r_feishu_view.get_data(as_text=True) and "通过飞书登录" in r_feishu_view.get_data(as_text=True)

    r_pw_mode = c.get("/_auth/login?mode=password&next=%2Freport%2F", base_url=base_url)
    assert r_pw_mode.status_code == 200
    pw_mode_html = r_pw_mode.get_data(as_text=True)
    assert 'data-mode="password"' in pw_mode_html and "通过飞书验证码登录" in pw_mode_html

    r_err = c.get("/_auth/login?err=%E5%B7%B2%E5%8F%96%E6%B6%88", base_url=base_url, headers={"User-Agent": "Feishu/7.10"})
    assert r_err.status_code == 200 and "已取消" in r_err.get_data(as_text=True)

    # 3) GET /_auth/feishu/login：重定向飞书授权页，redirect_uri 严格等于统一网关回调地址，下发 HttpOnly SameSite=Lax Cookie
    r_go = c.get("/_auth/feishu/login?next=%2Fadmin%2Faccounts", base_url=base_url)
    assert r_go.status_code == 302
    loc = r_go.headers["Location"]
    assert loc.startswith("https://accounts.feishu.cn/open-apis/authen/v1/authorize?")
    qs = urllib.parse.parse_qs(urllib.parse.urlsplit(loc).query)
    assert qs["client_id"] == ["cli_a999_feishu"]
    assert qs["redirect_uri"] == ["https://sso-after-sales.m-hero.com/_auth/feishu/callback"]
    assert qs["response_type"] == ["code"]
    state_1 = qs["state"][0]
    st_cookie_hdr = next(h for h in r_go.headers.getlist("Set-Cookie") if h.startswith("mh_feishu_st="))
    assert "HttpOnly" in st_cookie_hdr and "SameSite=Lax" in st_cookie_hdr

    # 4) CSRF 防护：错误 state 或用户拒绝 -> 302 /_auth/login?manual=1&err=...，严禁死循环
    r_csrf = c.get(f"/_auth/feishu/callback?code=code_1&state=tampered_state", base_url=base_url)
    assert r_csrf.status_code == 302
    assert r_csrf.headers["Location"].startswith("/_auth/login?manual=1&err=")

    r_deny = c.get("/_auth/feishu/callback?error=access_denied", base_url=base_url)
    assert r_deny.status_code == 302
    assert r_deny.headers["Location"].startswith("/_auth/login?manual=1&err=")

    # 5) 老账号无 mobile 场景：通过 candidate_phones 经 HeroClaw 精准验真匹配 13800138001，保留 admin 身份并持久化 open_id
    exchanged_uris: list[str] = []
    resolver_calls: list[tuple[str, str, list[str]]] = []

    def fake_exchange(aid, asec, code, ruri):
        assert aid == "cli_a999_feishu" and asec == "sec_a999_feishu"
        exchanged_uris.append(ruri)
        return f"uat_{code}"

    userinfo_map = {
        "uat_adm_code": {"open_id": "ou_admin_lmx", "name": "刘明轩", "mobile": ""},
        "uat_new_code": {"open_id": "ou_brand_new_staff", "name": "周新员工", "mobile": ""},
        "uat_dis_code": {"open_id": "ou_disabled_emp", "name": "停用员工", "mobile": ""},
    }

    def fake_userinfo(tok):
        return userinfo_map[tok]

    def fake_resolver(oid, name, cands):
        resolver_calls.append((oid, name, list(cands)))
        if oid == "ou_admin_lmx" and "13800138001" in cands:
            return {"ok": True, "found": True, "phone": "13800138001"}
        if oid == "ou_disabled_emp" and "13800138099" in cands:
            return {"ok": True, "found": True, "phone": "13800138099"}
        return {"ok": True, "found": False, "phone": ""}

    module.app.config["FEISHU_TOKEN_EXCHANGER"] = fake_exchange
    module.app.config["FEISHU_USERINFO_FETCHER"] = fake_userinfo
    module.app.config["OPENID_RESOLVER"] = fake_resolver

    # 重新发起一次完整登录获取新鲜 state
    r_go2 = c.get("/_auth/feishu/login?next=%2Fadmin%2Faccounts", base_url=base_url)
    st_adm = urllib.parse.parse_qs(urllib.parse.urlsplit(r_go2.headers["Location"]).query)["state"][0]
    r_cb_adm = c.get(f"/_auth/feishu/callback?code=adm_code&state={st_adm}", base_url=base_url)
    assert r_cb_adm.status_code == 302 and r_cb_adm.headers["Location"] == "/admin/accounts"
    assert exchanged_uris[-1] == "https://sso-after-sales.m-hero.com/_auth/feishu/callback"
    assert resolver_calls[-1] == ("ou_admin_lmx", "刘明轩", ["13800138001"])
    adm_sso_hdr = next(h for h in r_cb_adm.headers.getlist("Set-Cookie") if h.startswith("mh_sso="))
    adm_sso = verify_sso_token(sso_sec, adm_sso_hdr.split("mh_sso=", 1)[1].split(";", 1)[0], now=clk())
    assert adm_sso["name"] == "13800138001" and adm_sso["role"] == "admin" and adm_sso["ga"] is True
    assert get_account_binding("13800138001", str(pol_file)).get("feishu_open_id") == "ou_admin_lmx"

    # 退出后重定向 /_auth/login?manual=1
    r_lo = c.get("/_auth/logout", base_url=base_url)
    assert r_lo.status_code == 302 and r_lo.headers["Location"] == "/_auth/login?manual=1"

    # 6) 全新飞书员工（无 mobile 且无匹配老号）：自动注册 fs_<sha256[:16]> 为「用户」+ 强制设密（npw=True）-> 完成设密后跳旧域 60s ticket -> 可用新密码登录
    c_new = module.app.test_client()
    r_go_new = c_new.get(
        "/_auth/feishu/login?next=https%3A%2F%2Fstore-timeout-cleaner.41box.com%2Fgroups",
        base_url=base_url,
    )
    st_new = urllib.parse.parse_qs(urllib.parse.urlsplit(r_go_new.headers["Location"]).query)["state"][0]
    r_cb_new = c_new.get(f"/_auth/feishu/callback?code=new_code&state={st_new}", base_url=base_url)
    assert r_cb_new.status_code == 302
    assert r_cb_new.headers["Location"].startswith("/_auth/set-password?next=")
    expected_uname = f"fs_{hashlib.sha256(b'ou_brand_new_staff').hexdigest()[:16]}"
    assert get_account_binding(expected_uname, str(pol_file)).get("feishu_open_id") == "ou_brand_new_staff"
    audit_txt = audit_file.read_text(encoding="utf-8")
    assert "ou_brand_new_staff" not in audit_txt and "周新员工" in audit_txt

    # 完成设密后返回跨旧域 60s ticket（npw=False）
    r_sp_new = c_new.post(
        "/_auth/set-password",
        json={
            "new_password": "OAuthNewPass2026",
            "confirm_password": "OAuthNewPass2026",
            "next": "https://store-timeout-cleaner.41box.com/groups",
        },
        headers={"X-Requested-With": "XMLHttpRequest", "Accept": "application/json"},
        base_url=base_url,
    )
    assert r_sp_new.status_code == 200
    new_loc = r_sp_new.get_json()["redirect"]
    assert new_loc.startswith("https://store-timeout-cleaner.41box.com/_auth/callback?ticket=")
    tkt_parsed = verify_sso_ticket(sso_sec, new_loc.split("ticket=", 1)[1], now=clk())
    assert tkt_parsed["name"] == expected_uname and tkt_parsed["dn"] == "周新员工" and tkt_parsed["role"] == "user" and tkt_parsed["npw"] is False

    # 7) 停用账号拦截 403，不签发 mh_sso 且清除 mh_feishu_st，无死循环
    c_dis = module.app.test_client()
    r_go_dis = c_dis.get("/_auth/feishu/login?next=%2F", base_url=base_url)
    st_dis = urllib.parse.parse_qs(urllib.parse.urlsplit(r_go_dis.headers["Location"]).query)["state"][0]
    r_cb_dis = c_dis.get(f"/_auth/feishu/callback?code=dis_code&state={st_dis}", base_url=base_url)
    assert r_cb_dis.status_code == 403
    assert "该账号已被停用，请联系管理员" in r_cb_dis.get_data(as_text=True)
    dis_cookies = "\n".join(r_cb_dis.headers.getlist("Set-Cookie"))
    assert "mh_sso=" not in dis_cookies and "mh_feishu_st=;" in dis_cookies

    # 8) POST /_auth/password/login：5 次输错锁定 15 分钟、15 分钟后恢复、支持手机号与新设密用户名登录、停用拦截 403
    otp_store = OtpStore(sso_sec, str(tmp_path / "pw-lock.json"), clock=clk)
    module.app.config["OTP_STORE"] = otp_store
    c_pw = module.app.test_client()

    # 停用账号直接 403
    r_pw_dis = c_pw.post("/_auth/password/login", json={"identifier": "13800138099", "password": "Pass123456"}, base_url=base_url)
    assert r_pw_dis.status_code == 403

    # 连续错 4 次返回 401，第 5 次锁定返回 429，期间即便输对密码也被锁 429
    for _ in range(4):
        r_bad = c_pw.post("/_auth/password/login", json={"identifier": "13800138001", "password": "WrongPassword9"}, base_url=base_url)
        assert r_bad.status_code == 401
    r_lock = c_pw.post("/_auth/password/login", json={"identifier": "13800138001", "password": "WrongPassword9"}, base_url=base_url)
    assert r_lock.status_code == 429 and r_lock.get_json()["error"] == "password_locked"
    r_still = c_pw.post("/_auth/password/login", json={"identifier": "13800138001", "password": "Pass123456"}, base_url=base_url)
    assert r_still.status_code == 429

    # 15 分钟后自动解锁并用正确密码成功登录
    clk.advance(901)
    r_ok_adm = c_pw.post(
        "/_auth/password/login",
        json={"identifier": "13800138001", "password": "Pass123456", "next": "/admin/accounts"},
        base_url=base_url,
    )
    assert r_ok_adm.status_code == 200 and r_ok_adm.get_json()["redirect"] == "/admin/accounts" and r_ok_adm.get_json()["need_password_setup"] is False

    # 刚通过飞书注册并完成设密的账号，可用 fs_* 用户名 + 新密码直接登录
    c_pw2 = module.app.test_client()
    r_ok_fs = c_pw2.post(
        "/_auth/password/login",
        json={"identifier": expected_uname, "password": "OAuthNewPass2026", "next": "/report/"},
        base_url=base_url,
    )
    assert r_ok_fs.status_code == 200 and r_ok_fs.get_json()["redirect"] == "/report/" and r_ok_fs.get_json()["need_password_setup"] is False
