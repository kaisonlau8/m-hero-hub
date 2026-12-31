"""Stage 2 黄页全链路单测：AJAX 无跳动账号管理、权限申请→卡片按钮签名一键审批→只读权限实时生效、富文本公告/XSS/图片附件/受众隔离/已读回执、全局更名与取消手动刷新。"""
from __future__ import annotations

import importlib.util
import io
import json
import os
import re
import subprocess
import time
from pathlib import Path

from mhero_auth import AuthConfig, Authenticator, Request
from mhero_auth.policy import DEFAULT_ROLE_TEMPLATES, get_account_binding, save_role_template
from mhero_auth.roles import load_overrides

import hub_store

ROOT = Path(__file__).resolve().parents[1]
APP = ROOT / "app.py"


class _FakeAcctSvc:
    def __init__(self, rows: list[dict]):
        self.rows = [dict(r) for r in rows]
        self.audits: list[dict] = []
        self.set_apps_calls: list[tuple[str, list[str]]] = []
        self._tokens: dict[str, tuple[str, str, dict]] = {}

    def snapshot(self):
        return [dict(r) for r in self.rows]

    def recent_audit(self, n: int = 30):
        return list(self.audits[-n:])

    def audit(self, actor: str, action: str, target: str, detail: str = "", ok: bool = True):
        self.audits.append({"ts": "2026-12-31 10:00:00", "actor": actor, "action": action, "target": target, "detail": detail, "ok": ok})

    def make_token(self, actor: str, action: str, params: dict) -> str:
        tok = f"tok-{len(self._tokens) + 1}"
        self._tokens[tok] = (actor, action, dict(params))
        return tok

    def check_token(self, tok: str, actor: str, action: str, params: dict) -> bool:
        return self._tokens.get(tok) == (actor, action, dict(params))

    def set_disabled(self, actor: str, name: str, disabled: bool):
        for r in self.rows:
            if r["name"] == name:
                r["disabled"] = bool(disabled)
        self.audit(actor, "set_disabled", name, "disabled=" + str(disabled))

    def set_apps(self, actor: str, name: str, apps: list[str]):
        self.set_apps_calls.append((name, list(apps)))
        for r in self.rows:
            if r["name"] == name:
                r["apps"] = list(apps)

    def set_level(self, actor: str, name: str, level: str, force_relogin: bool = True):
        for r in self.rows:
            if r["name"] == name:
                r["level"] = level

    def create(self, actor: str, name: str, display: str, password: str, level: str, apps: list[str]):
        self.rows.append({
            "name": name, "display": display, "level": level,
            "apps": list(apps), "app_roles": {}, "disabled": False, "need_update_password": True,
        })
        self.audit(actor, "create", name, f"level={level} apps={','.join(apps)}")

    def reset_password(self, actor: str, name: str, password: str):
        self.audit(actor, "reset_password", name, "")


def _load_stage2_hub(monkeypatch, tmp_path: Path):
    for key in list(os.environ):
        if key.startswith("MHERO_"):
            monkeypatch.delenv(key, raising=False)
    pol_file = tmp_path / "permissions-policy.json"
    ov_file = tmp_path / "auth-role-overrides.json"
    ov_file.write_text("{}", encoding="utf-8")
    for rk in ("readonly_admin", "supervisor", "store", "user"):
        save_role_template(pol_file, rk, DEFAULT_ROLE_TEMPLATES[rk]["apps"])

    sso_sec = "K" * 64
    monkeypatch.setenv("MHERO_AUTH", "on")
    monkeypatch.setenv("MHERO_AUTH_LOGIN_MODE", "feishu_otp")
    monkeypatch.setenv("MHERO_AUTH_BASE_URL", "https://sso-after-sales.m-hero.com")
    monkeypatch.setenv("MHERO_AUTH_SESSION_SECRET", "H" * 64)
    monkeypatch.setenv("MHERO_AUTH_SSO_SECRET", sso_sec)
    monkeypatch.setenv("MHERO_AUTH_POLICY_FILE", str(pol_file))
    monkeypatch.setenv("MHERO_AUTH_ROLE_OVERRIDES_FILE", str(ov_file))
    monkeypatch.setenv("MHERO_PUBLIC_BASE_URL", "https://sso-after-sales.m-hero.com")

    spec = importlib.util.spec_from_file_location(f"hub_s2_{time.time_ns()}", APP)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module._port_open = lambda *a, **k: True
    module._http_ok = lambda *a, **k: True
    module.app.config["TESTING"] = True
    module.app.config["POLICY_FILE"] = str(pol_file)
    module.app.config["HUB_DB"] = str(tmp_path / "hub.sqlite3")
    module.app.config["HUB_MEDIA_DIR"] = str(tmp_path / "hub_media")

    fake_svc = _FakeAcctSvc([
        {"name": "13800138001", "display": "刘明轩", "level": "admin", "apps": [], "app_roles": {}, "disabled": False, "need_update_password": False},
        {"name": "13800138002", "display": "张华东", "level": "supervisor", "apps": ["contacts", "groups", "cleaner", "report", "nss", "accident", "vip", "hub"], "app_roles": {}, "disabled": False, "need_update_password": False},
        {"name": "13800138003", "display": "陈店长", "level": "store", "apps": ["contacts", "report", "hub"], "app_roles": {}, "disabled": False, "need_update_password": False},
        {"name": "13800138004", "display": "林同事", "level": "user", "apps": ["contacts", "report", "hub"], "app_roles": {}, "disabled": False, "need_update_password": False},
    ])
    module.app.config["ACCOUNT_SERVICE"] = fake_svc

    sent_cards: list[dict] = []
    module.app.config["HEROCLAW_DISPATCHER"] = lambda payload: sent_cards.append(dict(payload))
    return module, fake_svc, sent_cards, pol_file, ov_file, sso_sec


def _set_session(c, module, username: str, display: str, role: str, *, ga: bool = False):
    now = module._auth.cfg.clock()
    tok = module._auth._sign({
        "app": "hub", "sub": username, "name": username, "dn": display, "em": "",
        "role": role, "exp": now + 3600, "rv": now + 3600,
        "ap": ["hub"], "ga": ga, "gr": (role == "readonly_admin"), "iat": now,
    })
    c.set_cookie("mh_hub", tok, domain="sso-after-sales.m-hero.com")


def _check_all_inline_js(html: str, tmp_path: Path, prefix: str) -> None:
    scripts = re.findall(r"<script(?![^>]*src=)(?![^>]*application/json)[^>]*>(.*?)</script>", html, flags=re.S | re.I)
    for idx, src in enumerate(scripts):
        p = tmp_path / f"{prefix}_{idx}.js"
        p.write_text(src, encoding="utf-8")
        proc = subprocess.run(["node", "--check", str(p)], capture_output=True, text=True)
        assert proc.returncode == 0, f"{prefix}_{idx}.js failed:\n{proc.stderr}"


def test_ajax_zero_scroll_account_actions_and_global_rename(monkeypatch, tmp_path: Path):
    module, fake_svc, _, pol_file, _, _ = _load_stage2_hub(monkeypatch, tmp_path)
    c = module.app.test_client()
    base = "https://sso-after-sales.m-hero.com"
    _set_session(c, module, "13800138001", "刘明轩", "admin", ga=True)

    # 1) AJAX 停用/启用：直接返回 JSON 与最新账号行，无需跳转刷新
    r_dis = c.post(
        "/admin/accounts/toggle-disabled",
        json={"name": "13800138004", "disabled": "1"},
        headers={"Accept": "application/json", "X-Requested-With": "XMLHttpRequest"},
        base_url=base,
    )
    assert r_dis.status_code == 200
    b_dis = r_dis.get_json()
    assert b_dis["ok"] is True and b_dis["disabled"] is True
    assert b_dis["account"]["disabled"] is True and b_dis["account"]["display"] == "林同事"

    r_en = c.post(
        "/admin/accounts/toggle-disabled",
        json={"name": "13800138004", "disabled": "0"},
        headers={"Accept": "application/json", "X-Requested-With": "XMLHttpRequest"},
        base_url=base,
    )
    assert r_en.status_code == 200 and r_en.get_json()["disabled"] is False

    # 2) AJAX 保存角色模板 + AJAX 编辑权限
    r_tpl = c.post(
        "/admin/accounts/template",
        json={"role": "user", "apps": ["contacts", "report", "nss"]},
        headers={"Accept": "application/json", "X-Requested-With": "XMLHttpRequest"},
        base_url=base,
    )
    assert r_tpl.status_code == 200 and r_tpl.get_json()["ok"] is True

    r_bind = c.post(
        "/admin/accounts/binding",
        data={"name": "13800138002", "level": "supervisor", "regions": ["华东区"]},
        headers={"Accept": "application/json", "X-Requested-With": "XMLHttpRequest"},
        base_url=base,
    )
    assert r_bind.status_code == 200 and r_bind.get_json()["ok"] is True
    assert r_bind.get_json()["account"]["effective_regions"] == ["华东区"]

    # 3) AJAX 两步确认新建账号
    r_prep = c.post(
        "/admin/accounts/prepare",
        data={"action": "create", "name": "13900139088", "display": "周新同事", "password": "Password1234", "level": "user", "apps": ["report", "hub"]},
        headers={"Accept": "application/json", "X-Requested-With": "XMLHttpRequest"},
        base_url=base,
    )
    assert r_prep.status_code == 200
    tok = r_prep.get_json()["confirm"]["token"]
    r_exec = c.post(
        "/admin/accounts/execute",
        data={"action": "create", "token": tok, "name": "13900139088", "display": "周新同事", "password": "Password1234", "level": "user", "apps": ["report", "hub"]},
        headers={"Accept": "application/json", "X-Requested-With": "XMLHttpRequest"},
        base_url=base,
    )
    assert r_exec.status_code == 200 and r_exec.get_json()["ok"] is True
    assert r_exec.get_json()["account"]["display"] == "周新同事"

    # 4) 页面验收：零旧名「猛士服务运营」、无手动刷新、浮层自动提示、全部 JS 语法通过
    for path in ("/", "/admin/accounts", "/access-requests", "/admin/access-requests", "/announcements", "/admin/announcements", "/account"):
        resp = c.get(path, base_url=base)
        assert resp.status_code == 200, f"{path} returned {resp.status_code}"
        html = resp.get_data(as_text=True)
        assert "猛士售后智能管理" in html
        assert "猛士服务运营" not in html
        assert 'id="hub-refresh"' not in html
        assert "▼" not in html and "▾" not in html
        assert "ant-page-header-sub" not in html.split("<body", 1)[1]
        assert '<nav class="hub-nav"' not in html
        assert 'class="hub-nav" role="navigation"' in html
        _check_all_inline_js(html, tmp_path, path.strip("/").replace("/", "_") or "home")

    ann_adm_html = c.get("/admin/announcements", base_url=base).get_data(as_text=True)
    assert ".anm-field[hidden] { display: none !important; }" in ann_adm_html
    assert 'data-cmd="undo" title="撤销"><svg class="ai" aria-hidden="true"><use href="#i-undo"/></svg>撤销</button>' in ann_adm_html


def test_access_request_card_buttons_signed_quick_approval_and_strict_readonly(monkeypatch, tmp_path: Path):
    module, fake_svc, sent_cards, pol_file, ov_file, sso_sec = _load_stage2_hub(monkeypatch, tmp_path)
    c = module.app.test_client()
    base = "https://sso-after-sales.m-hero.com"

    # 1) 督导张华东登录，申请 district 与 heroclaw 的只读权限
    _set_session(c, module, "13800138002", "张华东", "supervisor", ga=False)
    r_pg = c.get("/access-requests", base_url=base)
    assert r_pg.status_code == 200
    pg_html = r_pg.get_data(as_text=True)
    assert "DMS 数据同步控制台" in pg_html and "HeroClaw通知控制台" in pg_html
    assert "仅限申请只读访问权限" in pg_html

    r_sub = c.post(
        "/access-requests/submit",
        json={"apps": ["district", "heroclaw"], "reason": "核对华东区每日数据同步状态与通知触达情况"},
        base_url=base,
    )
    assert r_sub.status_code == 200
    sub_data = r_sub.get_json()
    assert sub_data["ok"] is True
    req_id = sub_data["request"]["id"]

    # 2) 验证 HeroClaw 向超管推送了含 3 个交互按钮（同意 primary / 驳回 danger / 查看详情 default）的飞书卡片
    assert len(sent_cards) == 1
    admin_card = sent_cards[0]
    assert admin_card["phone"] == "13800138001"
    assert "权限申请待审批 · 张华东" in admin_card["title"]
    assert len(admin_card["buttons"]) == 3
    b_app, b_rej, b_det = admin_card["buttons"]
    assert b_app["label"] == "同意" and b_app["type"] == "primary"
    assert b_rej["label"] == "驳回" and b_rej["type"] == "danger"
    assert b_det["label"] == "查看详情" and b_det["type"] == "default"
    assert b_det["url"] == f"{base}/admin/access-requests"
    approve_path = b_app["url"].replace(base, "")

    # 3) 非超管点击快捷审批链接必须 403；超管篡改 token 必须 400 且不审批
    assert c.get(approve_path, base_url=base).status_code == 403
    _set_session(c, module, "13800138001", "刘明轩", "admin", ga=True)
    assert c.get(approve_path + "tampered", base_url=base).status_code == 400

    # 4) 超管 GET 快捷审批页：仅展示确认卡（防飞书预加载器误写库！），此时仍为 pending
    r_qa_get = c.get(approve_path, base_url=base)
    assert r_qa_get.status_code == 200
    qa_html = r_qa_get.get_data(as_text=True)
    assert "张华东" in qa_html and "确认同意（仅开通只读权限）" in qa_html
    assert "13800138002" not in qa_html

    # 5) 超管 POST 确认同意 -> 调用 grant_readonly_apps -> 实时只读生效 + 通知申请人带「立即前往使用」按钮
    r_qa_post = c.post(approve_path, data={"note": "已批准只读查看"}, base_url=base)
    assert r_qa_post.status_code == 200
    assert "已同意「张华东」的只读权限申请" in r_qa_post.get_data(as_text=True)

    # 验证权限策略与 overrides 写入：保留原有 7 系统 + 新增 district/heroclaw，严格只读绝无写权
    b = get_account_binding("13800138002", str(pol_file))
    assert b["use_template_apps"] is False
    assert {"contacts", "groups", "cleaner", "report", "nss", "accident", "vip", "district", "heroclaw", "hub"}.issubset(set(b["custom_apps"]))
    assert set(b["readonly_apps"]) == {"district", "heroclaw"}
    ov = load_overrides(str(ov_file))
    assert ov["13800138002"]["district"] == "readonly_admin"
    assert ov["13800138002"]["heroclaw"] == "readonly_admin"

    # 通过 Authenticator 实时验证：张华东不重登即可 GET /dms/，但 POST /api/crawl 必须 403；原有 cleaner 写权限保留
    from mhero_auth.core import sign_sso_token
    now = module._auth.cfg.clock()
    sup_sso = sign_sso_token(sso_sec, {"sub": "13800138002", "name": "13800138002", "dn": "张华东", "role": "supervisor", "ga": False, "gr": False, "iat": now, "exp": now + 3600})
    dms_auth = Authenticator(AuthConfig(app_name="district", mode="on", login_mode="feishu_otp", base_url=f"{base}/dms", session_secret="S" * 48, sso_secret=sso_sec, policy_file=str(pol_file), overrides_file=str(ov_file), clock=lambda: now + 10))
    assert dms_auth.authorize(Request("GET", "/", {"accept": "text/html"}, {"mh_sso": sup_sso}, {})).kind == "allow"
    assert dms_auth.authorize(Request("POST", "/api/crawl", {"accept": "application/json"}, {"mh_sso": sup_sso}, {})).status == 403

    # 验证申请人收到审批结果卡片，带 [立即前往使用] + [查看申请记录]
    assert len(sent_cards) == 2
    res_card = sent_cards[1]
    assert res_card["phone"] == "13800138002"
    assert res_card["buttons"][0]["label"] == "立即前往使用" and res_card["buttons"][0]["type"] == "primary"
    assert res_card["buttons"][1]["label"] == "查看申请记录"

    # 重复审批拒绝 400
    assert c.post(approve_path, data={}, base_url=base).status_code == 400

    # 6) 测试工作台驳回链路
    _set_session(c, module, "13800138004", "林同事", "user", ga=False)
    r_sub2 = c.post("/access-requests/submit", json={"apps": ["groups"], "reason": "临时查看"}, base_url=base)
    req_id2 = r_sub2.get_json()["request"]["id"]
    _set_session(c, module, "13800138001", "刘明轩", "admin", ga=True)
    r_rej = c.post(f"/admin/access-requests/{req_id2}/review", json={"decision": "reject", "note": "暂不开放"}, base_url=base)
    assert r_rej.status_code == 200 and r_rej.get_json()["request"]["status"] == "rejected"
    assert sent_cards[-1]["title"] == "权限申请已驳回"
    assert sent_cards[-1]["buttons"][0]["label"] == "查看申请记录"


def test_announcements_xss_media_upload_audience_isolation_popup_and_reads(monkeypatch, tmp_path: Path):
    module, _, sent_cards, _, _, _ = _load_stage2_hub(monkeypatch, tmp_path)
    c = module.app.test_client()
    base = "https://sso-after-sales.m-hero.com"

    # 1) 严格 XSS 白名单清洗验证
    dirty = (
        '<h2 style="color:#1677ff;position:fixed">版本通知</h2>'
        '<script>alert("xss")</script>'
        '<iframe src="https://evil.test"></iframe>'
        '<p onclick="evil()">正文内容</p>'
        '<a href="javascript:alert(1)" onclick="x()">恶意链接</a>'
        '<a href="https://sso-after-sales.m-hero.com/report/">安全链接</a>'
        '<img src="javascript:alert(2)" onerror="alert(3)">'
        '<img src="/announcements/media/images/demo.png" alt="配图" onerror="alert(4)">'
    )
    cleaned = hub_store.sanitize_rich_html(dirty)
    assert "<script" not in cleaned and "alert(" not in cleaned
    assert "<iframe" not in cleaned
    assert "onclick" not in cleaned and "onerror" not in cleaned
    assert "javascript:" not in cleaned and "position:fixed" not in cleaned
    assert '<h2 style="color:#1677ff">版本通知</h2>' in cleaned
    assert "<p>正文内容</p>" in cleaned
    assert 'href="https://sso-after-sales.m-hero.com/report/"' in cleaned
    assert 'src="/announcements/media/images/demo.png"' in cleaned

    # 2) 超管上传图片（PNG 魔数校验）与 PDF 附件，并校验拒绝非法扩展/路径穿越
    _set_session(c, module, "13800138001", "刘明轩", "admin", ga=True)
    png_bytes = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32
    r_img = c.post("/admin/announcements/upload-image", data={"file": (io.BytesIO(png_bytes), "notice.png")}, content_type="multipart/form-data", base_url=base)
    assert r_img.status_code == 200
    img_url = r_img.get_json()["url"]
    assert img_url.startswith("/announcements/media/images/")
    r_get_img = c.get(img_url, base_url=base)
    assert r_get_img.status_code == 200 and r_get_img.data == png_bytes
    assert r_get_img.headers.get("X-Content-Type-Options") == "nosniff"
    assert c.post("/admin/announcements/upload-image", data={"file": (io.BytesIO(b"not-an-image"), "bad.png")}, content_type="multipart/form-data", base_url=base).status_code == 400

    pdf_bytes = b"%PDF-1.4 sample report content"
    r_att = c.post("/admin/announcements/upload-attachment", data={"file": (io.BytesIO(pdf_bytes), "售后政策指引.pdf")}, content_type="multipart/form-data", base_url=base)
    assert r_att.status_code == 200
    att_obj = r_att.get_json()["attachment"]
    r_dl = c.get(att_obj["url"], base_url=base)
    assert r_dl.status_code == 200 and r_dl.data == pdf_bytes
    assert "attachment" in (r_dl.headers.get("Content-Disposition") or "")
    assert c.post("/admin/announcements/upload-attachment", data={"file": (io.BytesIO(b"#!/bin/sh"), "run.sh")}, content_type="multipart/form-data", base_url=base).status_code == 400
    assert c.get("/announcements/media/files/..%2Fhub.sqlite3", base_url=base).status_code == 404

    # 3) 发布「仅督导群体」置顶+必读弹窗+飞书推送公告
    r_save = c.post(
        "/admin/announcements/save",
        json={
            "title": "督导月度考核口径更新",
            "content_html": f'<p>请各位督导查阅最新附件。</p><img src="{img_url}" alt="图"><script>bad()</script>',
            "target_type": "roles",
            "target_values": ["supervisor"],
            "is_pinned": True,
            "require_popup": True,
            "push_feishu": True,
            "attachments": [att_obj],
            "status": "published",
        },
        base_url=base,
    )
    assert r_save.status_code == 200
    ann_sup = r_save.get_json()["announcement"]
    assert "<script" not in ann_sup["content_html"]
    # HeroClaw 仅向督导张华东推送，带 [查看公告详情] + [前往工作台] 按钮
    assert len(sent_cards) == 1
    assert sent_cards[0]["phone"] == "13800138002"
    assert sent_cards[0]["buttons"][0]["label"] == "查看公告详情"
    assert sent_cards[0]["buttons"][0]["url"] == f"{base}/announcements/{ann_sup['id']}"
    assert sent_cards[0]["buttons"][1]["label"] == "前往工作台"

    # 发布「指定单人：陈店长」公告
    r_save_u = c.post(
        "/admin/announcements/save",
        json={
            "title": "单店专项通知",
            "content_html": "<p>仅陈店长可见</p>",
            "target_type": "users",
            "target_values": ["13800138003"],
            "push_feishu": False,
            "status": "published",
        },
        base_url=base,
    )
    ann_user = r_save_u.get_json()["announcement"]

    # 4) 严格受众隔离校验：普通用户林同事看不到督导公告与陈店长公告，访问详情返回 403
    _set_session(c, module, "13800138004", "林同事", "user", ga=False)
    assert "督导月度考核口径更新" not in c.get("/", base_url=base).get_data(as_text=True)
    assert "督导月度考核口径更新" not in c.get("/announcements", base_url=base).get_data(as_text=True)
    assert c.get(f"/announcements/{ann_sup['id']}", base_url=base).status_code == 403
    assert c.get(f"/announcements/{ann_user['id']}", base_url=base).status_code == 403

    # 5) 督导张华东登录首页：可见公告条与必读弹窗数据，点击「已知晓」标已读后弹窗不再出现
    _set_session(c, module, "13800138002", "张华东", "supervisor", ga=False)
    home_sup = c.get("/", base_url=base).get_data(as_text=True)
    assert "督导月度考核口径更新" in home_sup
    assert 'id="hub-ann-popup"' in home_sup
    assert "单店专项通知" not in home_sup

    r_rd = c.post(f"/announcements/{ann_sup['id']}/read", base_url=base)
    assert r_rd.status_code == 200 and r_rd.get_json()["unread_count"] == 0
    assert 'id="hub-ann-popup"' not in c.get("/", base_url=base).get_data(as_text=True)

    # 打开详情页包含图片与原名附件下载
    det_html = c.get(f"/announcements/{ann_sup['id']}", base_url=base).get_data(as_text=True)
    assert img_url in det_html and "售后政策指引.pdf" in det_html

    # 6) 超管查看已读/未读人员统计：全实名展示，严禁手机号
    _set_session(c, module, "13800138001", "刘明轩", "admin", ga=True)
    r_stat = c.get(f"/admin/announcements/{ann_sup['id']}/reads", base_url=base)
    assert r_stat.status_code == 200
    st_json = r_stat.get_json()
    assert st_json["read_count"] == 1 and st_json["read_users"][0]["display"] == "张华东"
    assert "13800138002" not in json.dumps(st_json, ensure_ascii=False)

    # 置顶切换 / 撤回 / 删除
    assert c.post(f"/admin/announcements/{ann_sup['id']}/status", json={"action": "recall"}, base_url=base).status_code == 200
    assert c.post(f"/admin/announcements/{ann_sup['id']}/status", json={"action": "delete"}, base_url=base).status_code == 200
