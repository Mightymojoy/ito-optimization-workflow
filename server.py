# -*- coding: utf-8 -*-
"""独立优化项 · 网页全流程工作台（录入 / 状态推进 / 记录呈现 / 飞书载体）"""
import json
import os
import re
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import uuid
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, quote, urlparse

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
UPLOAD_DIR = os.path.join(BASE_DIR, "_uploads", "active")
IMG_CACHE_DIR = os.path.join(BASE_DIR, "_imgcache")
CONFIG_PATH = os.path.join(BASE_DIR, "config.json")
os.makedirs(UPLOAD_DIR, exist_ok=True)
os.makedirs(IMG_CACHE_DIR, exist_ok=True)

TEXT_FIELDS = [
    "优化项标题", "需求提出人", "所属分类", "影响范围", "现状与需求描述",
    "期望效果/验收标准", "优先级", "计划完成", "来源出处",
]
DATE_FIELDS = {"提出日期", "计划完成", "实际完成", "生效/上线日期", "验收日期"}
REQUIRED_FIELDS = ["优化项标题", "需求提出人", "所属分类", "现状与需求描述", "期望效果/验收标准", "优先级"]
IMAGE_FIELD = "图片"
FLOW = ["待评审", "已排期", "开发中", "待验收", "已完成"]
ALL_STATUS = FLOW + ["暂缓", "已关闭"]
ALLOWED_EXT = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp"}
MAX_FILE_BYTES = 20 * 1024 * 1024
MAX_FILES = 10
TZ_CN = timezone(timedelta(hours=8))

WRITE_LOCK = threading.Lock()
STATE_LOCK = threading.Lock()
IMG_URL_CACHE = {}
STATE_SNAPSHOT = {}
STATE_READY = False


def load_config():
    default = {
        "auth_mode": "auto",
        "app_id": "",
        "app_secret": "",
        "feishu_host": "https://open.feishu.cn",
        "base_token": "",
        "table_id": "",
        "share_token": "",
        "dingtalk_webhook": "",
        "port": 8765,
    }
    if not os.path.isfile(CONFIG_PATH):
        with open(CONFIG_PATH, "w", encoding="utf-8") as f:
            json.dump(default, f, ensure_ascii=False, indent=2)
        return default
    try:
        with open(CONFIG_PATH, "r", encoding="utf-8") as f:
            cfg = json.load(f)
        merged = dict(default)
        merged.update(cfg or {})
        return merged
    except Exception:
        return default


CONFIG = load_config()
BASE_TOKEN = (CONFIG.get("base_token") or "").strip()
TABLE_ID = (CONFIG.get("table_id") or "").strip()
SHARE_TOKEN = (CONFIG.get("share_token") or "").strip()
BASE_URL = "https://my.feishu.cn/base/" + BASE_TOKEN if BASE_TOKEN else ""


def date_to_ms(value):
    s = str(value or "").strip()
    if not s:
        return None
    if re.fullmatch(r"\d{11,15}", s):
        return int(s)
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
        try:
            return int(datetime.strptime(s, fmt).replace(tzinfo=TZ_CN).timestamp() * 1000)
        except ValueError:
            continue
    return None


def ms_to_date(value):
    s = str(value if value is not None else "").strip()
    if not s:
        return ""
    if re.fullmatch(r"\d{11,15}", s):
        return datetime.fromtimestamp(int(s) / 1000, TZ_CN).strftime("%Y-%m-%d")
    return s[:10]


def first_value(v):
    if isinstance(v, list):
        return first_value(v[0]) if v else ""
    if isinstance(v, dict):
        return v.get("text") or v.get("name") or ""
    return v if v is not None else ""


def normalize_items(items):
    records = []
    for item in items:
        f = item.get("fields") or {}
        rid = item.get("record_id") or ""
        title = first_value(f.get("优化项标题"))
        if not title:
            continue
        imgs = f.get(IMAGE_FIELD)
        images = []
        if isinstance(imgs, list):
            for x in imgs:
                if isinstance(x, dict) and x.get("file_token"):
                    images.append({
                        "file_token": x.get("file_token"),
                        "name": x.get("name") or "",
                        "size": x.get("size") or 0,
                    })
                    url = x.get("url") or ""
                    if url:
                        IMG_URL_CACHE[x["file_token"]] = url
        created = ms_to_date(first_value(f.get("提出日期")))
        r = {
            "record_id": rid,
            "编号": first_value(f.get("编号")),
            "提出日期": created,
            "优化项标题": title,
            "需求提出人": first_value(f.get("需求提出人")),
            "所属分类": first_value(f.get("所属分类")),
            "影响范围": first_value(f.get("影响范围")),
            "现状与需求描述": first_value(f.get("现状与需求描述")),
            "期望效果/验收标准": first_value(f.get("期望效果/验收标准")),
            "优先级": first_value(f.get("优先级")),
            "当前状态": first_value(f.get("当前状态")),
            "计划完成": ms_to_date(first_value(f.get("计划完成"))),
            "实际完成": ms_to_date(first_value(f.get("实际完成"))),
            "生效/上线日期": ms_to_date(first_value(f.get("生效/上线日期"))),
            "来源出处": first_value(f.get("来源出处")),
            "实现方案/关键改动说明": first_value(f.get("实现方案/关键改动说明")),
            "验收人": first_value(f.get("验收人")),
            "验收日期": ms_to_date(first_value(f.get("验收日期"))),
            "备注": first_value(f.get("备注")),
            "图片": images,
            "_sort": created + rid,
        }
        records.append(r)
    records.sort(key=lambda r: r.get("_sort", ""), reverse=True)
    for r in records:
        r.pop("_sort", None)
    return records


class AppClient:
    """飞书自建应用凭证通道：tenant_access_token + 开放平台 REST API，无第三方依赖"""

    def __init__(self):
        self.host = (CONFIG.get("feishu_host") or "https://open.feishu.cn").rstrip("/")
        self.app_id = (CONFIG.get("app_id") or "").strip()
        self.app_secret = (CONFIG.get("app_secret") or "").strip()
        self._token = ""
        self._expire_at = 0
        self._lock = threading.Lock()

    def _raw(self, req, with_auth=True, timeout=60):
        if with_auth:
            req.add_header("Authorization", "Bearer " + self.token())
        req.add_header("User-Agent", "ito-optimization-workflow")
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.read()
        except urllib.error.HTTPError as e:
            raise RuntimeError("飞书接口 HTTP %d: %s" % (e.code, e.read().decode("utf-8", "replace")[:400]))

    def _json(self, req, with_auth=True):
        d = json.loads(self._raw(req, with_auth=with_auth).decode("utf-8", "replace"))
        if d.get("code", 0) not in (0, None):
            raise RuntimeError("飞书接口错误 code=%s: %s" % (d.get("code"), d.get("msg")))
        return d

    def token(self):
        with self._lock:
            if self._token and time.time() < self._expire_at - 60:
                return self._token
            body = json.dumps({"app_id": self.app_id, "app_secret": self.app_secret}).encode("utf-8")
            req = urllib.request.Request(
                self.host + "/open-apis/auth/v3/tenant_access_token/internal",
                data=body,
                headers={"Content-Type": "application/json; charset=utf-8"},
                method="POST",
            )
            d = self._json(req, with_auth=False)
            tok = d.get("tenant_access_token") or ""
            if not tok:
                raise RuntimeError("获取 tenant_access_token 失败: code=%s msg=%s" % (d.get("code"), d.get("msg")))
            self._token = tok
            self._expire_at = time.time() + int(d.get("expire") or 7200)
            return tok

    def _table_path(self):
        return "/open-apis/bitable/v1/apps/%s/tables/%s" % (quote(BASE_TOKEN, safe=""), quote(TABLE_ID, safe=""))

    def _upload(self, fname, data):
        boundary = "----ITOFeishu" + uuid.uuid4().hex
        esc_name = fname.replace('"', "'").replace("\r", "").replace("\n", "")
        parts = []
        for k, v in (("file_name", esc_name), ("parent_type", "bitable_file"),
                     ("parent_node", BASE_TOKEN), ("size", str(len(data)))):
            parts.append(
                ("--" + boundary + "\r\n"
                 'Content-Disposition: form-data; name="' + k + '"\r\n\r\n'
                 + str(v) + "\r\n").encode("utf-8")
            )
        parts.append(
            ("--" + boundary + "\r\n"
             'Content-Disposition: form-data; name="file"; filename="' + esc_name + '"\r\n'
             "Content-Type: application/octet-stream\r\n\r\n").encode("utf-8")
            + data + b"\r\n"
        )
        parts.append(("--" + boundary + "--\r\n").encode("utf-8"))
        req = urllib.request.Request(
            self.host + "/open-apis/drive/v1/medias/upload_all",
            data=b"".join(parts),
            headers={"Content-Type": "multipart/form-data; boundary=" + boundary},
            method="POST",
        )
        d = self._json(req)
        tok = (d.get("data") or {}).get("file_token") or ""
        if not tok:
            raise RuntimeError("图片上传未返回 file_token")
        return tok

    def create_record(self, fields, files):
        payload_fields = {}
        for k, v in fields.items():
            payload_fields[k] = date_to_ms(v) if k in DATE_FIELDS else v
        tokens = []
        for name, fname, data in files:
            if name == "images":
                tokens.append(self._upload(fname, data))
        if tokens:
            payload_fields[IMAGE_FIELD] = [{"file_token": t} for t in tokens]
        req = urllib.request.Request(
            self.host + self._table_path() + "/records",
            data=json.dumps({"fields": payload_fields}, ensure_ascii=False).encode("utf-8"),
            headers={"Content-Type": "application/json; charset=utf-8"},
            method="POST",
        )
        return (self._json(req).get("data") or {}).get("record") or {}

    def list_records(self):
        items = []
        page_token = ""
        while True:
            q = "?page_size=100" + ("&page_token=" + quote(page_token) if page_token else "")
            req = urllib.request.Request(self.host + self._table_path() + "/records" + q, method="GET")
            data = self._json(req).get("data") or {}
            items.extend(data.get("items") or [])
            if not data.get("has_more") or not data.get("page_token"):
                break
            page_token = data["page_token"]
        return normalize_items(items)

    def update_fields(self, record_id, fields):
        payload = {}
        for k, v in fields.items():
            payload[k] = date_to_ms(v) if k in DATE_FIELDS else v
        req = urllib.request.Request(
            self.host + self._table_path() + "/records/" + quote(record_id, safe=""),
            data=json.dumps({"fields": payload}, ensure_ascii=False).encode("utf-8"),
            headers={"Content-Type": "application/json; charset=utf-8"},
            method="PUT",
        )
        return self._json(req)

    def download_image(self, file_token, url_hint="", record_id=""):
        url = url_hint or (self.host + "/open-apis/drive/v1/medias/" + quote(file_token, safe="") + "/download")
        req = urllib.request.Request(url, method="GET")
        raw = self._raw(req, with_auth=True)
        with open(os.path.join(IMG_CACHE_DIR, file_token + ".img"), "wb") as f:
            f.write(raw)
        return raw


class CliClient:
    """本机 lark-cli 兼容通道：供未配置应用凭证时使用"""

    @staticmethod
    def resolve():
        shim = shutil_which("lark-cli")
        if shim and shim.lower().endswith(".cmd"):
            js = os.path.join(os.path.dirname(shim), "node_modules", "@larksuite", "cli", "scripts", "run.js")
            node = shutil_which("node")
            if js and os.path.isfile(js) and node:
                return node, [js]
        if shim:
            return shim, []
        raise RuntimeError("未找到 lark-cli，请在 config.json 配置 app_id / app_secret")

    @staticmethod
    def run(args, expect_ok=True):
        exe, prefix = CliClient.resolve()
        proc = subprocess.run([exe] + prefix + args, cwd=BASE_DIR, capture_output=True,
                              text=True, encoding="utf-8", errors="replace", timeout=180)
        out = (proc.stdout or "").strip()
        try:
            parsed = json.loads(out)
        except Exception:
            raise RuntimeError("飞书接口返回异常: " + (out[:600] or proc.stderr[:600]))
        if proc.returncode != 0 or (expect_ok and not parsed.get("ok", False)) or (isinstance(parsed, dict) and "error" in parsed):
            err = parsed.get("error")
            msg = err.get("message") if isinstance(err, dict) else err
            raise RuntimeError("飞书接口失败: " + str(msg or out[:600] or proc.stderr[:600]))
        return parsed

    def create_record(self, fields, files):
        payload_fields = {k: fields[k] for k in TEXT_FIELDS if fields.get(k)}
        if payload_fields.get("计划完成") and len(payload_fields["计划完成"]) == 10:
            payload_fields["计划完成"] += " 00:00:00"
        paths = []
        for idx, (name, fname, data) in enumerate(files, 1):
            if name != "images":
                continue
            p = os.path.join(UPLOAD_DIR, safe_filename(fname, idx))
            with open(p, "wb") as f:
                f.write(data)
            paths.append(p)
        payload = {"fields": payload_fields}
        if paths:
            payload["attachments"] = {IMAGE_FIELD: paths}
        self.run([
            "base", "+form-submit", "--share-token", SHARE_TOKEN,
            "--base-token", BASE_TOKEN, "--json", json.dumps(payload, ensure_ascii=False),
            "--yes", "--as", "user",
        ])
        return {}

    def list_records(self):
        out = self.run([
            "base", "+record-list", "--base-token", BASE_TOKEN,
            "--table-id", TABLE_ID, "--as", "user", "--format", "json",
        ])
        d = out.get("data") or {}
        cols = d.get("fields") or []
        rids = d.get("record_id_list") or []
        items = []
        for i, row in enumerate(d.get("data") or []):
            f = dict(zip(cols, row))
            f["图片"] = [
                {"file_token": x.get("file_token"), "name": x.get("name"), "size": x.get("size"), "url": x.get("url")}
                for x in (f.get("图片") or []) if isinstance(x, dict) and x.get("file_token")
            ]
            items.append({"record_id": rids[i] if i < len(rids) else "", "fields": f})
        return normalize_items(items)

    def update_fields(self, record_id, fields):
        return self.run([
            "base", "+record-batch-update", "--base-token", BASE_TOKEN,
            "--table-id", TABLE_ID,
            "--json", json.dumps({"update_records": {record_id: fields}}, ensure_ascii=False),
            "--as", "user",
        ])

    def download_image(self, file_token, url_hint="", record_id=""):
        dest = os.path.join(IMG_CACHE_DIR, file_token + ".img")
        self.run([
            "base", "+record-download-attachment", "--base-token", BASE_TOKEN,
            "--table-id", TABLE_ID, "--record-id", record_id, "--file-token", file_token,
            "--output", dest, "--overwrite", "--as", "user",
        ])
        with open(dest, "rb") as f:
            return f.read()


def shutil_which(exe):
    import shutil
    return shutil.which(exe)


def resolve_auth_mode():
    mode = (CONFIG.get("auth_mode") or "auto").strip().lower()
    has_app = bool((CONFIG.get("app_id") or "").strip() and (CONFIG.get("app_secret") or "").strip())
    if mode == "app":
        if not has_app:
            raise RuntimeError("auth_mode=app 但 config.json 缺少 app_id / app_secret")
        return "app"
    if mode == "cli":
        return "cli"
    return "app" if has_app else "cli"


AUTH_MODE = resolve_auth_mode()
BACKEND = AppClient() if AUTH_MODE == "app" else CliClient()


def parse_multipart(content_type, body):
    m = re.search(r"boundary=(?:\"([^\"]+)\"|([^;\s]+))", content_type or "")
    if not m:
        raise ValueError("缺少 multipart boundary")
    boundary = (m.group(1) or m.group(2)).encode("ascii")
    fields, files = {}, []
    for part in body.split(b"--" + boundary):
        if not part or part in (b"\r\n", b"--\r\n", b"--"):
            continue
        part = part.lstrip(b"\r\n")
        if b"\r\n\r\n" not in part:
            continue
        head, data = part.split(b"\r\n\r\n", 1)
        if data.endswith(b"\r\n"):
            data = data[:-2]
        disp = re.search(r"Content-Disposition:\s*form-data;\s*(.+)", head.decode("utf-8", errors="replace"), re.I)
        if not disp:
            continue
        attrs = {}
        for k, v1, v2 in re.findall(r'(\w+)\s*=\s*(?:"([^"]*)"|([^;\s]+))', disp.group(1)):
            attrs[k] = v1 or v2
        name = attrs.get("name", "")
        if not name:
            continue
        if "filename" in attrs or "filename*" in attrs:
            fname = attrs.get("filename*") or attrs.get("filename") or "image.png"
            if fname.lower().startswith("utf-8''"):
                from urllib.parse import unquote
                fname = unquote(fname.split("''", 1)[1])
            fname = os.path.basename(fname.replace("\\", "/"))
            files.append((name, fname, data))
        else:
            fields[name] = data.decode("utf-8", errors="replace").strip()
    return fields, files


def safe_filename(name, index):
    stem, ext = os.path.splitext(name)
    ext = ext.lower()
    stem = re.sub(r'[\\/:*?"<>|\r\n\t]+', "_", stem).strip(". ") or "image"
    return "%02d_%s%s" % (index, stem[:80], ext)


def fetch_records_unlocked():
    return BACKEND.list_records()


def post_dingtalk(title, lines):
    webhook = (CONFIG.get("dingtalk_webhook") or "").strip()
    if not webhook:
        return
    body = json.dumps({"msgtype": "markdown", "markdown": {"title": title, "text": "\n".join(lines)}}).encode("utf-8")
    req = urllib.request.Request(webhook, data=body, headers={"Content-Type": "application/json"})
    try:
        urllib.request.urlopen(req, timeout=10).read()
    except Exception:
        pass


def notify_new(fields, img_count, record):
    title = fields.get("优化项标题", "")
    post_dingtalk(title, [
        "### 新需求提交",
        "- 编号：" + str((record or {}).get("编号") or "生成中"),
        "- 标题：" + title,
        "- 提出人：" + str(fields.get("需求提出人", "")),
        "- 分类：" + str(fields.get("所属分类", "")),
        "- 优先级：" + str(fields.get("优先级", "")),
        "- 图片：" + str(img_count) + " 张",
        "- [查看记录](" + BASE_URL + ")",
    ])


def notify_status(rec, old_status):
    new_status = rec.get("当前状态", "")
    title = rec.get("优化项标题", "")
    heading = "### 开发完成 · 待验收" if new_status == "待验收" else (
        "### 已完成" if new_status == "已完成" else "### 状态变更")
    post_dingtalk(title, [
        heading,
        "- 编号：" + str(rec.get("编号") or ""),
        "- 标题：" + title,
        "- 状态：" + str(old_status or "—") + " → " + str(new_status),
        "- 分类：" + str(rec.get("所属分类") or ""),
        "- 优先级：" + str(rec.get("优先级") or ""),
        "- [查看记录](" + BASE_URL + ")",
    ])


def submit_to_feishu(fields, files):
    missing = [k for k in REQUIRED_FIELDS if not fields.get(k)]
    if missing:
        raise ValueError("缺少必填项: " + "、".join(missing))
    valid_files = []
    for idx, (name, fname, data) in enumerate(files, 1):
        if name != "images":
            continue
        ext = os.path.splitext(fname)[1].lower()
        if ext not in ALLOWED_EXT:
            raise ValueError("不支持的图片格式: " + ext)
        if len(data) > MAX_FILE_BYTES:
            raise ValueError("单张图片不能超过 20MB: " + fname)
        valid_files.append((name, safe_filename(fname, idx), data))
    if len(valid_files) > MAX_FILES:
        raise ValueError("图片最多 %d 张" % MAX_FILES)

    payload_fields = {k: fields[k] for k in TEXT_FIELDS if fields.get(k)}
    res = BACKEND.create_record(payload_fields, valid_files)
    created_id = (res.get("record") or {}).get("record_id") or ""
    created = None
    for _ in range(4):
        try:
            recs = fetch_records_unlocked()
            if created_id:
                created = next((r for r in recs if r.get("record_id") == created_id), None)
            if not created:
                created = next((r for r in recs if r.get("优化项标题") == payload_fields.get("优化项标题")), None)
            if created:
                break
        except Exception:
            pass
        time.sleep(0.6)

    notify_new(payload_fields, len(valid_files), created)
    if created:
        with STATE_LOCK:
            STATE_SNAPSHOT[created.get("record_id")] = created.get("当前状态", "")
    return created


def update_status(record_id, target_status):
    if target_status not in ALL_STATUS:
        raise ValueError("不支持的状态: " + target_status)
    recs = fetch_records_unlocked()
    rec = next((r for r in recs if r.get("record_id") == record_id), None)
    if not rec:
        raise ValueError("未找到记录")
    old = rec.get("当前状态") or "—"
    if old == target_status:
        return rec
    stamp = datetime.now().strftime("%Y-%m-%d %H:%M")
    line = "[%s] %s → %s" % (stamp, old, target_status)
    old_note = rec.get("备注") or ""
    new_note = (old_note + "\n" + line).strip() if old_note else line
    fields = {"当前状态": target_status if AUTH_MODE == "app" else [target_status], "备注": new_note}
    if target_status == "已完成" and not rec.get("实际完成"):
        fields["实际完成"] = datetime.now().strftime("%Y-%m-%d")
    BACKEND.update_fields(record_id, fields)
    updated = None
    for _ in range(4):
        after = fetch_records_unlocked()
        updated = next((r for r in after if r.get("record_id") == record_id), None)
        if updated and updated.get("当前状态") == target_status:
            break
        time.sleep(0.5)
    updated = updated or rec
    with STATE_LOCK:
        STATE_SNAPSHOT[record_id] = target_status
    notify_status(updated, old)
    return updated


def get_image(record_id, file_token):
    if not re.fullmatch(r"[A-Za-z0-9_-]{8,80}", file_token or ""):
        raise ValueError("无效的图片标识")
    if not re.fullmatch(r"rec[A-Za-z0-9]{8,40}", record_id or ""):
        raise ValueError("无效的记录标识")
    dest = os.path.join(IMG_CACHE_DIR, file_token + ".img")
    if os.path.isfile(dest) and os.path.getsize(dest) > 0:
        with open(dest, "rb") as f:
            return f.read()
    return BACKEND.download_image(file_token, IMG_URL_CACHE.get(file_token, ""), record_id)


def watch_state_changes():
    global STATE_READY
    while True:
        try:
            with WRITE_LOCK:
                recs = fetch_records_unlocked()
            with STATE_LOCK:
                if not STATE_READY:
                    for r in recs:
                        STATE_SNAPSHOT[r.get("record_id")] = r.get("当前状态", "")
                    STATE_READY = True
                else:
                    current = {r.get("record_id"): r for r in recs}
                    for rid, r in current.items():
                        old = STATE_SNAPSHOT.get(rid)
                        if old is not None and old != "待验收" and r.get("当前状态") == "待验收":
                            notify_status(r, old)
                    STATE_SNAPSHOT.clear()
                    for rid, r in current.items():
                        STATE_SNAPSHOT[rid] = r.get("当前状态", "")
        except Exception:
            pass
        time.sleep(30)


class Handler(BaseHTTPRequestHandler):
    def _send(self, code, body, ctype="application/json; charset=utf-8"):
        data = body.encode("utf-8") if isinstance(body, str) else body
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        u = urlparse(self.path)
        path = u.path
        try:
            if path in ("/", "/index.html"):
                with open(os.path.join(BASE_DIR, "index.html"), "rb") as f:
                    self._send(200, f.read(), "text/html; charset=utf-8")
            elif path == "/api/records":
                with WRITE_LOCK:
                    recs = fetch_records_unlocked()
                self._send(200, json.dumps({"ok": True, "records": recs, "flow": FLOW, "url": BASE_URL}, ensure_ascii=False))
            elif path == "/api/image":
                q = parse_qs(u.query)
                rid = (q.get("rid") or [""])[0]
                token = (q.get("token") or [""])[0]
                data = get_image(rid, token)
                ctype = "image/png"
                if data[:3] == b"\xff\xd8\xff":
                    ctype = "image/jpeg"
                elif data[:4] == b"GIF8":
                    ctype = "image/gif"
                elif data[:4] == b"RIFF":
                    ctype = "image/webp"
                elif data[:2] == b"BM":
                    ctype = "image/bmp"
                self._send(200, data, ctype)
            else:
                self._send(404, json.dumps({"ok": False, "error": "not found"}))
        except (KeyboardInterrupt, SystemExit):
            raise
        except BaseException as e:
            self._send(200, json.dumps({"ok": False, "error": str(e)}, ensure_ascii=False))

    def do_POST(self):
        path = urlparse(self.path).path
        if path not in ("/api/submit", "/api/status"):
            self._send(404, json.dumps({"ok": False, "error": "not found"}))
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
            body = self.rfile.read(length)
            with WRITE_LOCK:
                if path == "/api/submit":
                    fields, files = parse_multipart(self.headers.get("Content-Type", ""), body)
                    created = submit_to_feishu(fields, files)
                    self._send(200, json.dumps({"ok": True, "record": created, "url": BASE_URL}, ensure_ascii=False))
                else:
                    payload = json.loads(body.decode("utf-8"))
                    updated = update_status(payload.get("record_id", ""), payload.get("status", ""))
                    self._send(200, json.dumps({"ok": True, "record": updated}, ensure_ascii=False))
        except (KeyboardInterrupt, SystemExit):
            raise
        except BaseException as e:
            self._send(200, json.dumps({"ok": False, "error": str(e)}, ensure_ascii=False))

    def log_message(self, fmt, *args):
        sys.stdout.write("[%s] %s\n" % (datetime.now().strftime("%H:%M:%S"), fmt % args))


if __name__ == "__main__":
    port = int(os.environ.get("PORT") or CONFIG.get("port", 8765))
    host = os.environ.get("HOST") or "0.0.0.0"
    threading.Thread(target=watch_state_changes, daemon=True).start()
    print("独立优化项录入服务已启动: http://%s:%d | 飞书授权通道: %s" % (host, port, AUTH_MODE), flush=True)
    ThreadingHTTPServer((host, port), Handler).serve_forever()
