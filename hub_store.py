"""猛士售后智能管理黄页持久化存储：权限申请审批、富文本公告系统、媒体上传安全校验与 HTML XSS 白名单清洗。"""
from __future__ import annotations

import json
import os
import re
import secrets
import sqlite3
import urllib.parse
from datetime import datetime, timedelta, timezone
from html import escape
from html.parser import HTMLParser
from pathlib import Path
from typing import Any, Iterable

ROOT = Path(__file__).resolve().parent
BEIJING_TZ = timezone(timedelta(hours=8))

ALLOWED_IMAGE_EXTS: frozenset[str] = frozenset({".png", ".jpg", ".jpeg", ".webp", ".gif"})
ALLOWED_ATTACH_EXTS: frozenset[str] = frozenset({
    ".pdf", ".xlsx", ".xls", ".csv", ".docx", ".doc",
    ".pptx", ".ppt", ".zip", ".txt", ".png", ".jpg", ".jpeg", ".webp",
})
MAX_IMAGE_BYTES = 10 * 1024 * 1024
MAX_ATTACH_BYTES = 30 * 1024 * 1024

_SAFE_FNAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,120}$")
_IMAGE_MIMES = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".gif": "image/gif",
}


def beijing_now_str() -> str:
    return datetime.now(BEIJING_TZ).strftime("%Y-%m-%d %H:%M:%S")


def resolve_db_path(override: str | Path | None = None) -> Path:
    raw = str(override or os.getenv("MHERO_HUB_DB") or "").strip()
    if raw:
        return Path(raw).expanduser()
    return ROOT / "data" / "hub.sqlite3"


def resolve_media_root(db_path: str | Path | None = None, override: str | Path | None = None) -> Path:
    raw = str(override or os.getenv("MHERO_HUB_MEDIA_DIR") or "").strip()
    if raw:
        return Path(raw).expanduser()
    return resolve_db_path(db_path).parent / "hub_media"


def connect(db_path: str | Path | None = None) -> sqlite3.Connection:
    p = resolve_db_path(db_path)
    p.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(p), timeout=15.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=5000")
    ensure_schema(conn)
    return conn


def ensure_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS access_requests (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            applicant_username TEXT NOT NULL,
            applicant_name TEXT NOT NULL,
            applicant_role TEXT NOT NULL,
            requested_apps_json TEXT NOT NULL,
            reason TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL DEFAULT 'pending',
            reviewer_name TEXT NOT NULL DEFAULT '',
            review_note TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL,
            reviewed_at TEXT NOT NULL DEFAULT ''
        );
        CREATE INDEX IF NOT EXISTS idx_ar_status ON access_requests(status, id DESC);
        CREATE INDEX IF NOT EXISTS idx_ar_user ON access_requests(applicant_username, id DESC);

        CREATE TABLE IF NOT EXISTS announcements (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            title TEXT NOT NULL,
            content_html TEXT NOT NULL DEFAULT '',
            target_type TEXT NOT NULL DEFAULT 'all',
            target_values_json TEXT NOT NULL DEFAULT '[]',
            is_pinned INTEGER NOT NULL DEFAULT 0,
            require_popup INTEGER NOT NULL DEFAULT 0,
            push_feishu INTEGER NOT NULL DEFAULT 0,
            attachments_json TEXT NOT NULL DEFAULT '[]',
            author_name TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL DEFAULT 'published',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_ann_status_pin ON announcements(status, is_pinned DESC, id DESC);

        CREATE TABLE IF NOT EXISTS announcement_reads (
            announcement_id INTEGER NOT NULL,
            username TEXT NOT NULL,
            display_name TEXT NOT NULL DEFAULT '',
            read_at TEXT NOT NULL,
            PRIMARY KEY (announcement_id, username)
        );
        """
    )


# ------------------------------------------------------------------ 严格 HTML XSS 白名单清洗
_ALLOWED_TAGS: frozenset[str] = frozenset({
    "p", "br", "div", "span", "h1", "h2", "h3", "h4",
    "strong", "b", "em", "i", "u", "s", "del", "strike",
    "blockquote", "hr", "ul", "ol", "li", "a", "img",
    "table", "thead", "tbody", "tfoot", "tr", "th", "td",
    "pre", "code", "sub", "sup", "font",
})
_VOID_TAGS: frozenset[str] = frozenset({"br", "hr", "img"})
_DROP_CONTENT_TAGS: frozenset[str] = frozenset({
    "script", "style", "iframe", "frame", "frameset", "object",
    "embed", "applet", "svg", "math", "form", "input", "textarea",
    "select", "button", "meta", "link", "base", "noscript",
})
_COLOR_VAL_RE = re.compile(
    r"^(?:#[0-9a-fA-F]{3,6}|rgba?\(\s*\d{1,3}\s*,\s*\d{1,3}\s*,\s*\d{1,3}(?:\s*,\s*(?:0|1|0?\.\d+))?\s*\)|[a-zA-Z]{3,20})$"
)
_ALIGN_VAL_RE = re.compile(r"^(?:left|center|right|justify)$")
_DECORATION_VAL_RE = re.compile(r"^(?:none|underline|line-through)(?:\s+(?:underline|line-through))?$")
_WEIGHT_VAL_RE = re.compile(r"^(?:normal|bold|[1-9]00)$")
_FONT_STYLE_RE = re.compile(r"^(?:normal|italic)$")
_INT_ATTR_RE = re.compile(r"^\d{1,4}$")


def _clean_style(raw: str) -> str:
    kept: list[str] = []
    for part in str(raw or "").split(";"):
        if ":" not in part:
            continue
        k, v = part.split(":", 1)
        prop = k.strip().lower()
        val = v.strip()
        if not val or "url(" in val.lower() or "expression" in val.lower() or "javascript" in val.lower():
            continue
        if prop in ("color", "background-color") and _COLOR_VAL_RE.fullmatch(val):
            kept.append(f"{prop}:{val}")
        elif prop == "text-align" and _ALIGN_VAL_RE.fullmatch(val.lower()):
            kept.append(f"text-align:{val.lower()}")
        elif prop == "text-decoration" and _DECORATION_VAL_RE.fullmatch(val.lower()):
            kept.append(f"text-decoration:{val.lower()}")
        elif prop == "font-weight" and _WEIGHT_VAL_RE.fullmatch(val.lower()):
            kept.append(f"font-weight:{val.lower()}")
        elif prop == "font-style" and _FONT_STYLE_RE.fullmatch(val.lower()):
            kept.append(f"font-style:{val.lower()}")
    return ";".join(kept)


def _is_safe_href(raw: str) -> str:
    u = str(raw or "").strip()
    if not u or any(ch in u for ch in ("\r", "\n", "\x00")):
        return ""
    low = u.lower()
    if low.startswith(("https://", "http://", "mailto:")):
        return u
    if u.startswith("/") and not u.startswith("//"):
        return u
    return ""


def _is_safe_img_src(raw: str) -> str:
    u = str(raw or "").strip()
    if not u or any(ch in u for ch in ("\r", "\n", "\x00")):
        return ""
    low = u.lower()
    if low.startswith(("https://", "http://")):
        return u
    if u.startswith("/announcements/media/images/"):
        return u
    return ""


class _RichHTMLSanitizer(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.out: list[str] = []
        self.drop_depth = 0
        self.open_stack: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = (tag or "").lower()
        if t in _DROP_CONTENT_TAGS:
            self.drop_depth += 1
            return
        if self.drop_depth > 0 or t not in _ALLOWED_TAGS:
            return

        # 兼容 execCommand("foreColor") 产出的 <font color="..."> -> <span style="color:...">
        mapped_tag = "span" if t == "font" else t
        clean_attrs: list[tuple[str, str]] = []
        style_parts: list[str] = []
        attr_map = {str(k or "").lower(): str(v or "") for k, v in attrs}

        if "style" in attr_map:
            cs = _clean_style(attr_map["style"])
            if cs:
                style_parts.append(cs)
        if t == "font" and "color" in attr_map and _COLOR_VAL_RE.fullmatch(attr_map["color"].strip()):
            style_parts.append(f"color:{attr_map['color'].strip()}")
        if mapped_tag == "a":
            href = _is_safe_href(attr_map.get("href", ""))
            if href:
                clean_attrs.append(("href", href))
                if href.lower().startswith(("http://", "https://")):
                    clean_attrs.append(("target", "_blank"))
                    clean_attrs.append(("rel", "noopener noreferrer"))
        elif mapped_tag == "img":
            src = _is_safe_img_src(attr_map.get("src", ""))
            if not src:
                return
            clean_attrs.append(("src", src))
            if attr_map.get("alt"):
                clean_attrs.append(("alt", attr_map["alt"][:120]))
            if attr_map.get("title"):
                clean_attrs.append(("title", attr_map["title"][:120]))
            for dim in ("width", "height"):
                if _INT_ATTR_RE.fullmatch(attr_map.get(dim, "").strip()):
                    clean_attrs.append((dim, attr_map[dim].strip()))
        elif mapped_tag in ("td", "th"):
            for span_attr in ("colspan", "rowspan"):
                val = attr_map.get(span_attr, "").strip()
                if _INT_ATTR_RE.fullmatch(val) and 1 <= int(val) <= 20:
                    clean_attrs.append((span_attr, val))

        if style_parts:
            clean_attrs.append(("style", ";".join(style_parts)))

        attr_str = "".join(f' {k}="{escape(v, quote=True)}"' for k, v in clean_attrs)
        self.out.append(f"<{mapped_tag}{attr_str}>")
        if mapped_tag not in _VOID_TAGS:
            self.open_stack.append(mapped_tag)

    def handle_endtag(self, tag: str) -> None:
        t = (tag or "").lower()
        if t in _DROP_CONTENT_TAGS:
            if self.drop_depth > 0:
                self.drop_depth -= 1
            return
        if self.drop_depth > 0 or t not in _ALLOWED_TAGS or t in _VOID_TAGS:
            return
        mapped_tag = "span" if t == "font" else t
        if mapped_tag in self.open_stack:
            while self.open_stack:
                top = self.open_stack.pop()
                self.out.append(f"</{top}>")
                if top == mapped_tag:
                    break

    def handle_data(self, data: str) -> None:
        if self.drop_depth > 0:
            return
        self.out.append(escape(data, quote=False))

    def finish(self) -> str:
        while self.open_stack:
            self.out.append(f"</{self.open_stack.pop()}>")
        return "".join(self.out).strip()


def sanitize_rich_html(raw_html: str) -> str:
    """严格白名单清洗富文本 HTML：保留安全排版与图片/表格/链接，彻底剥离 script/iframe/on*/javascript:。"""
    parser = _RichHTMLSanitizer()
    parser.feed(str(raw_html or ""))
    parser.close()
    return parser.finish()


def html_to_plain_excerpt(html_text: str, max_len: int = 180) -> str:
    """从安全 HTML 提取纯文本摘要，用于列表卡片与飞书公告推送预览。"""
    raw = re.sub(r"<(br|p|div|li|tr|h[1-6])\b[^>]*>", "\n", str(html_text or ""), flags=re.I)
    raw = re.sub(r"<[^>]+>", "", raw)
    import html as _html
    text = _html.unescape(raw)
    lines = [re.sub(r"\s+", " ", ln).strip() for ln in text.splitlines()]
    joined = " ".join(ln for ln in lines if ln).strip()
    if len(joined) > max_len:
        return joined[: max_len - 1].rstrip() + "…"
    return joined


# ------------------------------------------------------------------ 媒体与附件安全存储
def _detect_image_magic(data: bytes) -> str:
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return ".png"
    if data.startswith(b"\xff\xd8\xff"):
        return ".jpg"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return ".gif"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return ".webp"
    return ""


def save_uploaded_image(
    filename: str,
    data: bytes,
    *,
    db_path: str | Path | None = None,
    media_root: str | Path | None = None,
) -> dict[str, Any]:
    if not data:
        raise ValueError("图片内容为空")
    if len(data) > MAX_IMAGE_BYTES:
        raise ValueError("图片体积不能超过 10 MB")
    ext = Path(str(filename or "")).suffix.lower()
    magic_ext = _detect_image_magic(data)
    if ext not in ALLOWED_IMAGE_EXTS:
        ext = magic_ext
    if ext not in ALLOWED_IMAGE_EXTS or not magic_ext:
        raise ValueError("仅支持 PNG、JPG、JPEG、WEBP、GIF 格式图片")
    out_ext = ".jpg" if ext == ".jpeg" else ext
    root = resolve_media_root(db_path, media_root)
    img_dir = root / "images"
    img_dir.mkdir(parents=True, exist_ok=True)
    ts = datetime.now(BEIJING_TZ).strftime("%Y%m%d_%H%M%S")
    stored_name = f"img_{ts}_{secrets.token_hex(6)}{out_ext}"
    (img_dir / stored_name).write_bytes(data)
    return {
        "stored_name": stored_name,
        "size": len(data),
        "mime": _IMAGE_MIMES.get(out_ext, "application/octet-stream"),
        "url": f"/announcements/media/images/{stored_name}",
    }


def save_uploaded_attachment(
    filename: str,
    data: bytes,
    *,
    db_path: str | Path | None = None,
    media_root: str | Path | None = None,
) -> dict[str, Any]:
    if not data:
        raise ValueError("附件内容为空")
    if len(data) > MAX_ATTACH_BYTES:
        raise ValueError("单个附件体积不能超过 30 MB")
    raw_name = Path(str(filename or "attachment")).name.strip()
    raw_name = re.sub(r"[\r\n\x00/\\]+", "_", raw_name)[:120] or "attachment"
    ext = Path(raw_name).suffix.lower()
    if ext not in ALLOWED_ATTACH_EXTS:
        raise ValueError("不支持的附件类型，请上传 PDF、Excel、Word、PPT、ZIP、TXT 或常见图片")
    root = resolve_media_root(db_path, media_root)
    file_dir = root / "files"
    file_dir.mkdir(parents=True, exist_ok=True)
    ts = datetime.now(BEIJING_TZ).strftime("%Y%m%d_%H%M%S")
    stored_name = f"att_{ts}_{secrets.token_hex(6)}{ext}"
    (file_dir / stored_name).write_bytes(data)
    q_name = urllib.parse.quote(raw_name, safe="")
    return {
        "stored_name": stored_name,
        "original_name": raw_name,
        "size": len(data),
        "ext": ext.lstrip("."),
        "url": f"/announcements/media/files/{stored_name}?name={q_name}",
    }


def resolve_safe_media_file(
    kind: str,
    stored_name: str,
    *,
    db_path: str | Path | None = None,
    media_root: str | Path | None = None,
) -> Path | None:
    if kind not in ("images", "files"):
        return None
    fn = str(stored_name or "").strip()
    if not _SAFE_FNAME_RE.fullmatch(fn) or ".." in fn:
        return None
    base = (resolve_media_root(db_path, media_root) / kind).resolve()
    target = (base / fn).resolve()
    try:
        target.relative_to(base)
    except ValueError:
        return None
    return target if target.is_file() else None


def format_file_size(size: int) -> str:
    n = max(0, int(size or 0))
    if n < 1024:
        return f"{n} B"
    if n < 1024 * 1024:
        return f"{n / 1024:.1f} KB"
    return f"{n / (1024 * 1024):.2f} MB"


# ------------------------------------------------------------------ 权限申请 CRUD
def _row_to_access_request(row: sqlite3.Row) -> dict[str, Any]:
    try:
        apps = json.loads(row["requested_apps_json"] or "[]")
        if not isinstance(apps, list):
            apps = []
    except Exception:
        apps = []
    return {
        "id": int(row["id"]),
        "applicant_username": str(row["applicant_username"]),
        "applicant_name": str(row["applicant_name"]),
        "applicant_role": str(row["applicant_role"]),
        "requested_apps": [str(a) for a in apps if str(a).strip()],
        "reason": str(row["reason"] or ""),
        "status": str(row["status"] or "pending"),
        "reviewer_name": str(row["reviewer_name"] or ""),
        "review_note": str(row["review_note"] or ""),
        "created_at": str(row["created_at"] or ""),
        "reviewed_at": str(row["reviewed_at"] or ""),
    }


def create_access_request(
    conn: sqlite3.Connection,
    *,
    applicant_username: str,
    applicant_name: str,
    applicant_role: str,
    requested_apps: Iterable[str],
    reason: str = "",
) -> dict[str, Any]:
    apps = [str(a).strip() for a in requested_apps if str(a).strip()]
    if not apps:
        raise ValueError("请至少选择一个申请访问的系统")
    now = beijing_now_str()
    with conn:
        cur = conn.execute(
            """
            INSERT INTO access_requests (
                applicant_username, applicant_name, applicant_role,
                requested_apps_json, reason, status, created_at
            ) VALUES (?, ?, ?, ?, ?, 'pending', ?)
            """,
            (
                str(applicant_username or "").strip().lower(),
                str(applicant_name or "").strip() or "用户",
                str(applicant_role or "user").strip(),
                json.dumps(apps, ensure_ascii=False),
                str(reason or "").strip()[:500],
                now,
            ),
        )
        rid = int(cur.lastrowid)
    row = conn.execute("SELECT * FROM access_requests WHERE id = ?", (rid,)).fetchone()
    return _row_to_access_request(row)


def get_access_request(conn: sqlite3.Connection, req_id: int) -> dict[str, Any] | None:
    row = conn.execute("SELECT * FROM access_requests WHERE id = ?", (int(req_id),)).fetchone()
    return _row_to_access_request(row) if row else None


def list_access_requests(
    conn: sqlite3.Connection,
    *,
    applicant_username: str = "",
    status: str = "",
    limit: int = 200,
) -> list[dict[str, Any]]:
    clauses: list[str] = []
    params: list[Any] = []
    if applicant_username:
        clauses.append("applicant_username = ?")
        params.append(applicant_username.strip().lower())
    if status in ("pending", "approved", "rejected"):
        clauses.append("status = ?")
        params.append(status)
    where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
    rows = conn.execute(
        f"SELECT * FROM access_requests{where} ORDER BY CASE WHEN status='pending' THEN 0 ELSE 1 END, id DESC LIMIT ?",
        (*params, max(1, min(int(limit), 500))),
    ).fetchall()
    return [_row_to_access_request(r) for r in rows]


def count_pending_access_requests(conn: sqlite3.Connection) -> int:
    row = conn.execute("SELECT COUNT(*) FROM access_requests WHERE status = 'pending'").fetchone()
    return int(row[0] if row else 0)


def update_access_request_status(
    conn: sqlite3.Connection,
    req_id: int,
    *,
    status: str,
    reviewer_name: str,
    review_note: str = "",
) -> dict[str, Any] | None:
    if status not in ("approved", "rejected"):
        raise ValueError("审批状态无效")
    now = beijing_now_str()
    with conn:
        cur = conn.execute(
            """
            UPDATE access_requests
               SET status = ?, reviewer_name = ?, review_note = ?, reviewed_at = ?
             WHERE id = ? AND status = 'pending'
            """,
            (status, str(reviewer_name or "管理员").strip(), str(review_note or "").strip()[:500], now, int(req_id)),
        )
        if cur.rowcount == 0:
            return None
    return get_access_request(conn, req_id)


# ------------------------------------------------------------------ 公告系统 CRUD
def _row_to_announcement(row: sqlite3.Row) -> dict[str, Any]:
    try:
        targets = json.loads(row["target_values_json"] or "[]")
        if not isinstance(targets, list):
            targets = []
    except Exception:
        targets = []
    try:
        attachments = json.loads(row["attachments_json"] or "[]")
        if not isinstance(attachments, list):
            attachments = []
    except Exception:
        attachments = []
    content_html = str(row["content_html"] or "")
    return {
        "id": int(row["id"]),
        "title": str(row["title"] or ""),
        "content_html": content_html,
        "excerpt": html_to_plain_excerpt(content_html, 160),
        "target_type": str(row["target_type"] or "all"),
        "target_values": [str(x).strip() for x in targets if str(x).strip()],
        "is_pinned": bool(row["is_pinned"]),
        "require_popup": bool(row["require_popup"]),
        "push_feishu": bool(row["push_feishu"]),
        "attachments": [a for a in attachments if isinstance(a, dict) and a.get("stored_name")],
        "author_name": str(row["author_name"] or ""),
        "status": str(row["status"] or "published"),
        "created_at": str(row["created_at"] or ""),
        "updated_at": str(row["updated_at"] or ""),
    }


def is_announcement_visible(ann: dict[str, Any], username: str, role: str) -> bool:
    if ann.get("status") != "published":
        return False
    ttype = str(ann.get("target_type") or "all")
    tvals = ann.get("target_values") or []
    if ttype == "all":
        return True
    if ttype == "roles":
        return str(role or "").strip() in {str(x).strip() for x in tvals}
    if ttype == "users":
        uname = str(username or "").strip().lower()
        return bool(uname) and uname in {str(x).strip().lower() for x in tvals}
    return False


def _sanitize_attachments(raw_attachments: Iterable[dict[str, Any]] | None) -> list[dict[str, Any]]:
    clean: list[dict[str, Any]] = []
    for item in raw_attachments or ():
        if not isinstance(item, dict):
            continue
        sn = str(item.get("stored_name") or "").strip()
        if not _SAFE_FNAME_RE.fullmatch(sn) or ".." in sn:
            continue
        orig = str(item.get("original_name") or sn).strip()[:120]
        sz = max(0, int(item.get("size") or 0))
        ext = Path(orig).suffix.lower().lstrip(".") or Path(sn).suffix.lower().lstrip(".")
        q_name = urllib.parse.quote(orig, safe="")
        clean.append({
            "stored_name": sn,
            "original_name": orig,
            "size": sz,
            "size_text": format_file_size(sz),
            "ext": ext,
            "url": f"/announcements/media/files/{sn}?name={q_name}",
        })
    return clean


def save_announcement(
    conn: sqlite3.Connection,
    *,
    ann_id: int | None = None,
    title: str,
    content_html: str,
    target_type: str = "all",
    target_values: Iterable[str] = (),
    is_pinned: bool = False,
    require_popup: bool = False,
    push_feishu: bool = False,
    attachments: Iterable[dict[str, Any]] = (),
    author_name: str = "管理员",
    status: str = "published",
) -> dict[str, Any]:
    clean_title = str(title or "").strip()[:160]
    if not clean_title:
        raise ValueError("公告标题不能为空")
    clean_html = sanitize_rich_html(content_html)
    ttype = str(target_type or "all").strip()
    if ttype not in ("all", "roles", "users"):
        raise ValueError("发送对象类型无效")
    tvals = [str(v).strip() for v in (target_values or ()) if str(v).strip()]
    if ttype == "users":
        tvals = sorted({v.lower() for v in tvals})
    elif ttype == "roles":
        tvals = list(dict.fromkeys(tvals))
    else:
        tvals = []
    if ttype in ("roles", "users") and not tvals:
        raise ValueError("请至少选择一个接收群体或指定人员")
    st = str(status or "published").strip()
    if st not in ("published", "draft", "recalled"):
        st = "published"
    clean_atts = _sanitize_attachments(attachments)
    now = beijing_now_str()

    with conn:
        if ann_id:
            cur = conn.execute(
                """
                UPDATE announcements
                   SET title = ?, content_html = ?, target_type = ?, target_values_json = ?,
                       is_pinned = ?, require_popup = ?, push_feishu = ?, attachments_json = ?,
                       status = ?, updated_at = ?
                 WHERE id = ?
                """,
                (
                    clean_title,
                    clean_html,
                    ttype,
                    json.dumps(tvals, ensure_ascii=False),
                    1 if is_pinned else 0,
                    1 if require_popup else 0,
                    1 if push_feishu else 0,
                    json.dumps(clean_atts, ensure_ascii=False),
                    st,
                    now,
                    int(ann_id),
                ),
            )
            if cur.rowcount == 0:
                raise ValueError("公告不存在")
            aid = int(ann_id)
        else:
            cur = conn.execute(
                """
                INSERT INTO announcements (
                    title, content_html, target_type, target_values_json,
                    is_pinned, require_popup, push_feishu, attachments_json,
                    author_name, status, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    clean_title,
                    clean_html,
                    ttype,
                    json.dumps(tvals, ensure_ascii=False),
                    1 if is_pinned else 0,
                    1 if require_popup else 0,
                    1 if push_feishu else 0,
                    json.dumps(clean_atts, ensure_ascii=False),
                    str(author_name or "管理员").strip(),
                    st,
                    now,
                    now,
                ),
            )
            aid = int(cur.lastrowid)
    return get_announcement(conn, aid)


def get_announcement(conn: sqlite3.Connection, ann_id: int) -> dict[str, Any] | None:
    row = conn.execute("SELECT * FROM announcements WHERE id = ?", (int(ann_id),)).fetchone()
    if not row:
        return None
    ann = _row_to_announcement(row)
    cnt = conn.execute("SELECT COUNT(*) FROM announcement_reads WHERE announcement_id = ?", (int(ann_id),)).fetchone()
    ann["read_count"] = int(cnt[0] if cnt else 0)
    return ann


def list_all_announcements(conn: sqlite3.Connection, *, status: str = "", limit: int = 200) -> list[dict[str, Any]]:
    where = ""
    params: list[Any] = []
    if status in ("published", "draft", "recalled"):
        where = " WHERE status = ?"
        params.append(status)
    rows = conn.execute(
        f"SELECT * FROM announcements{where} ORDER BY is_pinned DESC, id DESC LIMIT ?",
        (*params, max(1, min(int(limit), 500))),
    ).fetchall()
    read_counts = {
        int(r["announcement_id"]): int(r["cnt"])
        for r in conn.execute("SELECT announcement_id, COUNT(*) AS cnt FROM announcement_reads GROUP BY announcement_id").fetchall()
    }
    out = []
    for r in rows:
        item = _row_to_announcement(r)
        item["read_count"] = read_counts.get(item["id"], 0)
        out.append(item)
    return out


def list_visible_announcements(
    conn: sqlite3.Connection,
    *,
    username: str,
    role: str,
    only_unread: bool = False,
    limit: int = 100,
) -> list[dict[str, Any]]:
    uname = str(username or "").strip().lower()
    rows = conn.execute(
        "SELECT * FROM announcements WHERE status = 'published' ORDER BY is_pinned DESC, id DESC LIMIT 300"
    ).fetchall()
    read_ids: set[int] = set()
    if uname:
        read_ids = {
            int(r["announcement_id"])
            for r in conn.execute("SELECT announcement_id FROM announcement_reads WHERE username = ?", (uname,)).fetchall()
        }
    out: list[dict[str, Any]] = []
    for r in rows:
        ann = _row_to_announcement(r)
        if not is_announcement_visible(ann, uname, role):
            continue
        is_read = ann["id"] in read_ids
        if only_unread and is_read:
            continue
        ann["is_read"] = is_read
        out.append(ann)
        if len(out) >= limit:
            break
    return out


def mark_announcement_read(
    conn: sqlite3.Connection,
    ann_id: int,
    *,
    username: str,
    display_name: str,
) -> None:
    uname = str(username or "").strip().lower()
    if not uname:
        return
    now = beijing_now_str()
    with conn:
        conn.execute(
            """
            INSERT INTO announcement_reads (announcement_id, username, display_name, read_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(announcement_id, username) DO UPDATE SET
                display_name = CASE WHEN excluded.display_name <> '' THEN excluded.display_name ELSE announcement_reads.display_name END
            """,
            (int(ann_id), uname, str(display_name or "").strip(), now),
        )


def list_announcement_reads(conn: sqlite3.Connection, ann_id: int) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT username, display_name, read_at FROM announcement_reads WHERE announcement_id = ? ORDER BY read_at DESC",
        (int(ann_id),),
    ).fetchall()
    return [
        {"username": str(r["username"]), "display_name": str(r["display_name"] or ""), "read_at": str(r["read_at"] or "")}
        for r in rows
    ]


def update_announcement_meta(
    conn: sqlite3.Connection,
    ann_id: int,
    *,
    is_pinned: bool | None = None,
    status: str | None = None,
) -> dict[str, Any] | None:
    sets: list[str] = []
    params: list[Any] = []
    if is_pinned is not None:
        sets.append("is_pinned = ?")
        params.append(1 if is_pinned else 0)
    if status is not None and status in ("published", "draft", "recalled"):
        sets.append("status = ?")
        params.append(status)
    if not sets:
        return get_announcement(conn, ann_id)
    sets.append("updated_at = ?")
    params.append(beijing_now_str())
    params.append(int(ann_id))
    with conn:
        cur = conn.execute(f"UPDATE announcements SET {', '.join(sets)} WHERE id = ?", tuple(params))
        if cur.rowcount == 0:
            return None
    return get_announcement(conn, ann_id)


def delete_announcement(conn: sqlite3.Connection, ann_id: int) -> bool:
    with conn:
        conn.execute("DELETE FROM announcement_reads WHERE announcement_id = ?", (int(ann_id),))
        cur = conn.execute("DELETE FROM announcements WHERE id = ?", (int(ann_id),))
        return cur.rowcount > 0


def migrate_account_username(conn: sqlite3.Connection, old_username: str, new_username: str) -> dict[str, int]:
    """账号换绑手机号后，在同一事务内迁移权限申请、公告已读记录及定向公告目标人员。"""
    old_u = str(old_username or "").strip().lower()
    new_u = str(new_username or "").strip().lower()
    if not old_u or not new_u or old_u == new_u:
        return {"access_requests": 0, "announcement_reads": 0, "announcements": 0}

    ann_updated = 0
    with conn:
        cur_req = conn.execute(
            "UPDATE access_requests SET applicant_username = ? WHERE lower(applicant_username) = ?",
            (new_u, old_u),
        )
        # 若新旧账号对同一公告均存在已读记录，先删除旧账号冲突行避免主键冲突
        conn.execute(
            """
            DELETE FROM announcement_reads
             WHERE lower(username) = ?
               AND announcement_id IN (
                   SELECT announcement_id FROM announcement_reads WHERE lower(username) = ?
               )
            """,
            (old_u, new_u),
        )
        cur_reads = conn.execute(
            "UPDATE announcement_reads SET username = ? WHERE lower(username) = ?",
            (new_u, old_u),
        )
        rows = conn.execute(
            "SELECT id, target_values_json FROM announcements WHERE target_type = 'users'"
        ).fetchall()
        for row in rows:
            try:
                vals = json.loads(row["target_values_json"] or "[]")
            except Exception:
                continue
            if not isinstance(vals, list):
                continue
            changed = False
            dedup: list[str] = []
            seen: set[str] = set()
            for item in vals:
                raw_s = str(item or "").strip()
                if not raw_s:
                    continue
                low = raw_s.lower()
                if low == old_u:
                    mapped = new_u
                    changed = True
                else:
                    mapped = raw_s
                m_low = mapped.lower()
                if m_low not in seen:
                    seen.add(m_low)
                    dedup.append(mapped)
            if changed:
                conn.execute(
                    "UPDATE announcements SET target_values_json = ? WHERE id = ?",
                    (json.dumps(dedup, ensure_ascii=False), int(row["id"])),
                )
                ann_updated += 1
    return {
        "access_requests": int(cur_req.rowcount or 0),
        "announcement_reads": int(cur_reads.rowcount or 0),
        "announcements": ann_updated,
    }
