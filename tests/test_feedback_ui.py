"""页面反馈：Spin 先于慢请求输出，提交入口与中文文案仍在最终 HTML 里。"""
import importlib.util
import io
import os
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
APP = ROOT / "app.py"


def load_app(monkeypatch, auth="off"):
    for key in list(os.environ):
        if key.startswith("MHERO_"):
            monkeypatch.delenv(key, raising=False)
    if auth == "on":
        monkeypatch.setenv("MHERO_AUTH", "on")
        monkeypatch.setenv("MHERO_AUTH_ISSUER", "http://127.0.0.1:1")
        monkeypatch.setenv("MHERO_AUTH_CLIENT_ID", "cid")
        monkeypatch.setenv("MHERO_AUTH_CLIENT_SECRET", "x")
        monkeypatch.setenv("MHERO_AUTH_BASE_URL", "http://hub.test")
        monkeypatch.setenv("MHERO_AUTH_SESSION_SECRET", "s" * 40)
        monkeypatch.setenv("MHERO_AUTH_ORG", "mhero")
    else:
        monkeypatch.setenv("MHERO_AUTH", "off")
    spec = importlib.util.spec_from_file_location(f"hub_feedback_{auth}_{time.time_ns()}", APP)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module._port_open = lambda *a, **k: True
    module.app.config["TESTING"] = True
    return module


def wsgi_iter(module, path="/", cookie=""):
    environ = {
        "REQUEST_METHOD": "GET",
        "PATH_INFO": path,
        "QUERY_STRING": "",
        "SERVER_NAME": "hub.test",
        "SERVER_PORT": "80",
        "SERVER_PROTOCOL": "HTTP/1.1",
        "wsgi.version": (1, 0),
        "wsgi.url_scheme": "http",
        "wsgi.input": io.BytesIO(),
        "wsgi.errors": io.StringIO(),
        "wsgi.multithread": False,
        "wsgi.multiprocess": False,
        "wsgi.run_once": False,
        "HTTP_HOST": "hub.test",
    }
    if cookie:
        environ["HTTP_COOKIE"] = cookie

    def start_response(status, headers, exc_info=None):
        return None

    return module.app.wsgi_app(environ, start_response)


def test_index_spins_before_probe_and_keeps_cards(monkeypatch):
    module = load_app(monkeypatch)
    calls = []
    real = module.probe_services

    def wrapped():
        calls.append("probe")
        return real()

    module.probe_services = wrapped
    iterator = wsgi_iter(module)
    first = next(iterator)
    assert b"ant-page-spin" in first
    assert "正在加载服务状态".encode() in first
    assert b'data-id="nss"' not in first
    assert calls == []
    rest = b"".join(iterator)
    body = first + rest
    assert calls == ["probe"]
    assert "NSS 问卷提醒" in body.decode()
    assert "事故车提醒" in body.decode()
    assert b'id="hub-refresh"' not in body
    assert b"/status.json" in body
    assert b"data-ant-upload" in body or b"ant-progress-bg" in body
    assert b"ant-message" in body


def test_account_page_has_password_submit_and_spin(monkeypatch):
    module = load_app(monkeypatch, auth="on")
    token = module._auth._sign({
        "app": "hub", "sub": "alice", "name": "alice", "dn": "爱丽丝", "em": "",
        "role": "admin", "exp": time.time() + 3600, "rv": time.time() + 3600,
        "ap": ["hub"], "ga": True, "iat": time.time(),
    })
    client = module.app.test_client()
    client.set_cookie("mh_hub", token, domain="hub.test")
    page = client.get("/account", base_url="http://hub.test")
    assert page.status_code == 200
    html = page.get_data(as_text=True)
    assert "正在加载账号设置" in html
    assert 'id="pw-go"' in html
    assert "修改密码" in html
    assert "两次输入的新密码不一致" in html
    assert 'action="/account/password"' in html

    anon = module.app.test_client().get("/account", base_url="http://hub.test")
    assert anon.status_code == 302


def test_accounts_stream_snapshot_after_shell(monkeypatch):
    module = load_app(monkeypatch, auth="on")
    events = []

    class Svc:
        def snapshot(self):
            events.append("snapshot")
            return [{
                "name": "alice", "display": "爱丽丝", "level": "admin", "apps": [],
                "disabled": False, "need_update_password": False,
            }], []

        def recent_audit(self, n):
            events.append("audit")
            return [
                {"ts": "2026-12-28 10:00:00", "actor": "alice", "action": "set_apps", "target": "bob",
                 "detail": "report,hub -> report,groups,hub", "ok": True},
                {"ts": "2026-12-28 10:01:00", "actor": "bob", "action": "self_password", "target": "bob",
                 "detail": "FAILED: wrong current password", "ok": False},
            ]

    module.app.config["ACCOUNT_SERVICE"] = Svc()
    token = module._auth._sign({
        "app": "hub", "sub": "alice", "name": "alice", "dn": "爱丽丝", "em": "",
        "role": "admin", "exp": time.time() + 3600, "rv": time.time() + 3600,
        "ap": ["hub"], "ga": True, "iat": time.time(),
    })
    iterator = wsgi_iter(module, "/admin/accounts", cookie="mh_hub=" + token)
    first = next(iterator)
    assert "正在加载账号".encode() in first
    assert b'id="acct-table"' not in first
    assert events == []
    rest = b"".join(iterator)
    body = (first + rest).decode()
    assert events == ["snapshot", "audit"]
    assert 'id="acct-table"' in body
    assert "创建（下一步确认）" in body
    assert "MheroFeedback" in body
    assert "alice" in body
    assert "暂未启用访问拦截" not in body
    assert "写入审计记录" not in body
    assert "修改可访问系统" in body
    assert "区域报表、控制台黄页 → 区域报表、门店与用户分群、控制台黄页" in body
    assert "当前密码不正确" in body
    assert "FAILED:" not in body
    for app_id in ("report", "cleaner", "contacts", "groups", "hub"):
        assert f'name="apps" value="{app_id}" checked' in body


def test_accounts_unconfigured_copy(monkeypatch):
    module = load_app(monkeypatch, auth="on")
    module.app.config["ACCOUNT_SERVICE"] = None
    monkeypatch.delenv("MHERO_ADMIN_CRED_FILE", raising=False)
    token = module._auth._sign({
        "app": "hub", "sub": "alice", "name": "alice", "dn": "爱丽丝", "em": "",
        "role": "admin", "exp": time.time() + 3600, "rv": time.time() + 3600,
        "ap": ["hub"], "ga": True, "iat": time.time(),
    })
    client = module.app.test_client()
    client.set_cookie("mh_hub", token, domain="hub.test")
    page = client.get("/admin/accounts", base_url="http://hub.test")
    assert page.status_code == 200
    assert "账号服务未配置" in page.get_data(as_text=True)
    warned = client.get("/admin/accounts?err=请重新操作", base_url="http://hub.test")
    assert "请重新操作" in warned.get_data(as_text=True)


def test_create_form_modal_layering_ajax_flow_and_no_stuck_button(monkeypatch, tmp_path):
    """P0 回归测试：确认弹窗 z-index 必须严格高于业务弹窗、feedback.js 跳过 defaultPrevented、
    新建账号 AJAX /prepare -> /execute 完整闭环且所有内联脚本通过 node --check。"""
    import re
    import subprocess
    import sys

    auth_tests_dir = ROOT.parent / "m-hero-1" / "m-hero-auth" / "tests"
    if str(auth_tests_dir) not in sys.path:
        sys.path.insert(0, str(auth_tests_dir))
    from fakes import FakeCasdoor
    from mhero_auth.accounts import AccountService

    # 1) 静态层级与事件防卡死硬约束
    fb_js = (ROOT / "ds" / "feedback.js").read_text(encoding="utf-8")
    fb_css = (ROOT / "ds" / "feedback.css").read_text(encoding="utf-8")
    lite_css = (ROOT / "ds" / "antd-lite.css").read_text(encoding="utf-8")
    acct_shell = (ROOT / "templates" / "accounts.html").read_text(encoding="utf-8")
    acct_profile = (ROOT / "templates" / "account.html").read_text(encoding="utf-8")

    # MheroFeedback.confirm 遮罩层 z-index=1950，严格高于 .rbac-modal-mask(1150) 且低于 toast(2010)
    m_rbac = re.search(r"\.rbac-modal-mask\s*\{[^}]*z-index:\s*(\d+)", acct_shell, re.S)
    m_fb_css = re.search(r"\.ds-fb-modal-backdrop\s*\{[^}]*z-index:\s*(\d+)", fb_css, re.S)
    m_lite = re.search(r"\.ds-fb-modal-backdrop\s*\{[^}]*z-index:\s*(\d+)", lite_css, re.S)
    m_msg = re.search(r"\.ant-message\s*\{[^}]*z-index:\s*(\d+)", fb_css, re.S)
    assert m_rbac and m_fb_css and m_lite and m_msg
    assert int(m_rbac.group(1)) < int(m_fb_css.group(1)) < int(m_msg.group(1))
    assert int(m_lite.group(1)) == int(m_fb_css.group(1)) == 1950
    assert 'backdrop.style.zIndex = "1950"' in fb_js
    assert "if (e.defaultPrevented) return;" in fb_js
    assert 'id="account-pw-form"' in acct_profile and "data-feedback-off" in acct_profile

    # feedback.js 语法校验
    proc_fb = subprocess.run(["node", "--check", str(ROOT / "ds" / "feedback.js")], capture_output=True, text=True)
    assert proc_fb.returncode == 0, proc_fb.stderr

    # 2) 真路由 /admin/accounts -> AJAX /prepare -> /execute 完整闭环 + 脚本语法检查
    module = load_app(monkeypatch, auth="on")
    fake = FakeCasdoor()
    fake.seed("alice", "admin")
    svc = AccountService(fake, audit_path=str(tmp_path / "a.log"), revoke_path=str(tmp_path / "rv.json"), secret="k" * 32)
    module.app.config["ACCOUNT_SERVICE"] = svc
    tok = module._auth._sign({
        "app": "hub", "sub": "alice", "name": "alice", "dn": "爱丽丝", "em": "",
        "role": "admin", "exp": time.time() + 3600, "rv": time.time() + 3600,
        "ap": ["hub"], "ga": True, "iat": time.time(),
    })
    c = module.app.test_client()
    c.set_cookie("mh_hub", tok, domain="hub.test")

    page_html = c.get("/admin/accounts", base_url="http://hub.test").get_data(as_text=True)
    assert 'id="create-form" data-feedback-off' in page_html
    assert 'id="hub-reset-form" data-feedback-off' in page_html
    assert "setBtnBusy(btn, false)" in page_html
    assert "document.querySelector('.ds-fb-modal-backdrop')" in page_html

    # 检查渲染后的内联脚本全部通过 node --check
    inline_scripts = re.findall(r"<script(?![^>]*(?:src=|type=[\"']application/json[\"']))[^>]*>(.*?)</script>", page_html, flags=re.S | re.I)
    assert inline_scripts
    for idx, src in enumerate(inline_scripts):
        js_f = tmp_path / f"acct_inline_{idx}.js"
        js_f.write_text(src, encoding="utf-8")
        proc = subprocess.run(["node", "--check", str(js_f)], capture_output=True, text=True)
        assert proc.returncode == 0, proc.stderr

    ajax_hdrs = {
        "Origin": "http://hub.test",
        "Accept": "application/json",
        "X-Requested-With": "XMLHttpRequest",
    }
    # 弱密码被 /prepare 以 400 JSON 拒绝
    r_bad = c.post(
        "/admin/accounts/prepare",
        base_url="http://hub.test",
        headers=ajax_hdrs,
        data={"action": "create", "name": "newstaff", "display": "新员工", "password": "short", "level": "supervisor"},
    )
    assert r_bad.status_code == 400
    assert r_bad.get_json()["ok"] is False and "密码" in r_bad.get_json()["error"]

    # 合法 /prepare -> 返回 confirm.token -> /execute 创建成功并返回 enriched account
    create_data = {
        "action": "create",
        "name": "newstaff",
        "display": "新员工",
        "password": "ValidPassword123",
        "level": "supervisor",
        "apps": ["report", "hub"],
    }
    r_prep = c.post("/admin/accounts/prepare", base_url="http://hub.test", headers=ajax_hdrs, data=create_data)
    assert r_prep.status_code == 200
    prep = r_prep.get_json()
    assert prep["ok"] is True and prep["confirm"]["token"]
    assert "新员工" in prep["confirm"]["summary"]

    r_exec = c.post(
        "/admin/accounts/execute",
        base_url="http://hub.test",
        headers=ajax_hdrs,
        data={**create_data, "token": prep["confirm"]["token"]},
    )
    assert r_exec.status_code == 200
    res = r_exec.get_json()
    assert res["ok"] is True and res["account"]["name"] == "newstaff" and res["account"]["display"] == "新员工"
    assert "newstaff" in fake.users
