"""
Najot Ta'lim ERP MCP server.

Asosiy imkoniyatlar GET orqali o'qish; alohida submit_homework_review tooli
faqat o'qituvchi aniq tasdiqlagandan keyin izoh/bahoni POST qiladi.
Token faqat NAJOT_ACCESS_TOKEN yoki himoyalangan admin token faylidan olinadi.

O'rnatish:
    pip install "mcp[cli]" httpx
Ishga tushirish (test):
    export NAJOT_ACCESS_TOKEN="<yangi token>"      # Windows: set NAJOT_ACCESS_TOKEN=...
    python server.py
"""
import base64
import html
import hmac
import io
import json
import time
import os
import pathlib
import tempfile
import zipfile
import re
from datetime import datetime, timezone
from urllib.parse import parse_qs, parse_qsl, urlparse

import httpx
import py7zr
import rarfile
from dotenv import load_dotenv
from mcp.server.fastmcp import FastMCP
from mcp.types import ImageContent, TextContent, ToolAnnotations
from playwright.async_api import async_playwright

# .env server.py bilan bir papkadan o'qiladi (Claude qaysi papkadan ishga tushirmasin)
load_dotenv(pathlib.Path(__file__).resolve().parent / ".env")

try:
    import h2  # noqa: F401
    USE_H2 = True
except ImportError:
    USE_H2 = False

BASE_URL = "https://erp.api.najottalim.uz"
STATE_DIR = pathlib.Path(os.environ.get("STATE_DIR") or pathlib.Path(__file__).resolve().parent / "data")
TOKEN_FILE = STATE_DIR / "token.txt"


def _current_token() -> str:
    """
    Ikki manba: admin sahifa orqali saqlangan fayl va NAJOT_ACCESS_TOKEN muhit o'zgaruvchisi.
    Muddati (exp) keyingisi tanlanadi, shunda eski token yangisini bosib qolmaydi.
    """
    cands = []
    try:
        cands.append(TOKEN_FILE.read_text(encoding="utf-8").strip())
    except FileNotFoundError:
        pass
    cands.append(os.environ.get("NAJOT_ACCESS_TOKEN", "").strip())
    cands = [c for c in cands if c]
    if not cands:
        return ""
    return max(cands, key=lambda t: _jwt_exp(t) or 0)

API_PREFIX = os.environ.get("NAJOT_API_PREFIX", "/api/staff").rstrip("/")
ALLOWED_HOST = "erp.api.najottalim.uz"
R2_HOST = "pub-7be1d45c4a744f86846c80e90df909eb.r2.dev"  # ommaviy fayl saqlagich (token YUBORILMAYDI)
MAX_OUTPUT = 20000          # chatga ketadigan matn uzunligi limiti
MAX_ZIP_BYTES = 50 * 1024 * 1024
WORKDIR = pathlib.Path(tempfile.gettempdir()) / "najot_unzipped"
WORKDIR.mkdir(exist_ok=True)

# Hamma toollar faqat o'qiydi: mijozlarga (ChatGPT, Claude) buni bildiramiz
_RO = ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=True)

# Transport: "stdio" (Claude Desktop/Code, lokal) yoki "http" (ChatGPT / masofaviy)
TRANSPORT = os.environ.get("MCP_TRANSPORT", "stdio").lower()
# HTTP rejimida URL yo'lini maxfiy qilamiz, shunda begona odam endpointni topa olmaydi.
SECRET = os.environ.get("MCP_SECRET", "")
ADMIN_KEY = os.environ.get("ADMIN_KEY", "")
API_KEY = os.environ.get("MCP_API_KEY", "")  # ixtiyoriy: Bearer header yuboradigan mijozlar uchun
if TRANSPORT == "http" and (len(SECRET) < 16 or len(ADMIN_KEY) < 16):
    raise SystemExit("HTTP rejimi uchun MCP_SECRET va ADMIN_KEY majburiy (har biri kamida 16 belgi, tasodifiy).")

mcp = FastMCP(
    "najot-erp-readonly",
    host="0.0.0.0",
    port=int(os.environ.get("PORT", "8000")),
    streamable_http_path=f"/{SECRET}/mcp" if SECRET else "/mcp",
)


def _headers() -> dict:
    token = _current_token()
    if not token:
        raise RuntimeError(
            "ERP tokeni yo'q yoki eskirgan. Yangi token oling: lokal rejimda NAJOT_ACCESS_TOKEN, "
            "server rejimida admin sahifa orqali."
        )
    return {
        "accept": "application/json, text/plain, */*",
        "authorization": f"Bearer {token}",
        "accept-language": "en-US,en;q=0.9,uz;q=0.8",
        "user-agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/158.0.0.0 Safari/537.36"
        ),
        "origin": "https://erp.admin.najottalim.uz",
        "referer": "https://erp.admin.najottalim.uz/",
    }


def _check_path(path: str) -> str:
    if "://" in path or not path.startswith("/api/") or ".." in path:
        raise ValueError("Faqat '/api/...' ko'rinishidagi yo'llarga ruxsat bor.")
    return path


def _trim(text: str) -> str:
    if len(text) > MAX_OUTPUT:
        return text[:MAX_OUTPUT] + f"\n... [kesildi, jami {len(text)} belgi]"
    return text


async def _get(path: str, params: dict | None = None) -> httpx.Response:
    async with httpx.AsyncClient(base_url=BASE_URL, timeout=30, follow_redirects=False, http2=USE_H2) as c:
        return await c.get(_check_path(path), params=params, headers=_headers())


async def _post(path: str, payload: dict) -> httpx.Response:
    """Faqat aniq belgilangan ERP endpointlariga JSON POST yuborish uchun."""
    async with httpx.AsyncClient(base_url=BASE_URL, timeout=30, follow_redirects=False, http2=USE_H2) as c:
        return await c.post(_check_path(path), json=payload, headers=_headers())


def _render(r: httpx.Response) -> str:
    if r.status_code in (401, 403):
        return (
            f"HTTP {r.status_code}: token eskirgan yoki ruxsat yo'q. "
            "ERP ga qayta login qiling va yangi NAJOT_ACCESS_TOKEN bering."
        )
    try:
        body = json.dumps(r.json(), ensure_ascii=False, indent=2)
    except Exception:
        body = r.text
    return _trim(f"HTTP {r.status_code}\n{body}")


@mcp.tool(annotations=_RO)
async def whoami() -> str:
    """Tokenning egasi (o'qituvchi profili). GET /api/staff/profile."""
    return _render(await _get("/api/staff/profile"))


@mcp.tool(annotations=_RO)
async def api_get(path: str, query: dict | None = None) -> str:
    """
    Faqat GET. path misol: '/api/staff/profile'. query: ixtiyoriy parametrlar.
    Yangi endpointlarni kashf qilish va guruh/mavzu/vazifalarni o'qish uchun.
    """
    return _render(await _get(path, query))


MAX_UNZIPPED_BYTES = 100 * 1024 * 1024
TEXT_EXT = {".py", ".txt", ".md", ".json", ".js", ".ts", ".html", ".css", ".c", ".c++", ".cc", ".hpp", ".cpp", ".fprg",
            ".java", ".cs", ".go", ".php", ".sql", ".csv", ".xml", ".yml", ".yaml"}


def _file_url(u: str) -> str:
    """ERP fayl kalitlari ('files/xxx.zip') nisbiy keladi: ommaviy saqlagich (r2.dev) ostida turadi."""
    if u.startswith("http"):
        return u
    return f"https://{R2_HOST}/{u.lstrip('/')}"


async def _fetch_bytes(url_or_key: str) -> tuple[int, bytes]:
    url = _file_url(url_or_key)
    u = urlparse(url)
    if u.scheme != "https":
        raise ValueError("Faqat https havolalarga ruxsat bor.")
    if u.hostname == ALLOWED_HOST:
        r = await _get(u.path, dict(parse_qsl(u.query)) or None)
    elif u.hostname == R2_HOST:
        async with httpx.AsyncClient(timeout=60, follow_redirects=False) as c:
            r = await c.get(url)  # tokensiz
    else:
        raise ValueError("Bu hostga ruxsat yo'q.")
    return r.status_code, r.content


def _safe_archive_target(out: pathlib.Path, member_name: str) -> pathlib.Path | None:
    """Arxiv ichidagi yo'lni tekshiradi; absolute path, drive va .. taqiqlanadi."""
    normalized = member_name.replace("\\", "/")
    if not normalized or normalized.startswith("/") or re.match(r"^[A-Za-z]:", normalized):
        return None
    parts = pathlib.PurePosixPath(normalized).parts
    if any(part in ("..", "") for part in parts):
        return None
    target = (out / pathlib.Path(*parts)).resolve()
    return target if target.is_relative_to(out.resolve()) else None


def _extract(content: bytes, name: str) -> tuple[pathlib.Path, list[str]]:
    out = pathlib.Path(tempfile.mkdtemp(dir=WORKDIR))
    lower_name = (name or "").lower()
    try:
        if lower_name.endswith(".7z") :
            with py7zr.SevenZipFile(io.BytesIO(content), mode="r") as archive:
                infos = archive.list()
                if len(infos) > 2000 or sum(int(getattr(i, "uncompressed", 0) or 0) for i in infos) > MAX_UNZIPPED_BYTES:
                    raise ValueError("Arxiv juda katta yoki fayllari juda ko'p.")
                for info in infos:
                    if getattr(info, "is_symlink", False):
                        raise ValueError("Arxiv ichidagi symlink fayllar qabul qilinmaydi.")
                    if _safe_archive_target(out, info.filename) is None:
                        raise ValueError("Arxiv ichida xavfli fayl yo'li aniqlandi.")
                archive.extractall(path=out)
        elif lower_name.endswith(".rar") or content.startswith(b"Rar!"):
            with tempfile.NamedTemporaryFile(suffix=".rar", delete=False) as tmp:
                tmp.write(content)
                archive_path = pathlib.Path(tmp.name)
            try:
                with rarfile.RarFile(str(archive_path)) as archive:
                    infos = archive.infolist()
                    if len(infos) > 2000 or sum(int(i.file_size or 0) for i in infos) > MAX_UNZIPPED_BYTES:
                        raise ValueError("Arxiv juda katta yoki fayllari juda ko'p.")
                    for info in infos:
                        target = _safe_archive_target(out, info.filename)
                        if target is None:
                            raise ValueError("Arxiv ichida xavfli fayl yo'li aniqlandi.")
                        if info.is_symlink():
                            raise ValueError("Arxiv ichidagi symlink fayllar qabul qilinmaydi.")
                        if info.is_dir():
                            target.mkdir(parents=True, exist_ok=True)
                        else:
                            target.parent.mkdir(parents=True, exist_ok=True)
                            target.write_bytes(archive.read(info))
            finally:
                archive_path.unlink(missing_ok=True)
        else:
            try:
                with zipfile.ZipFile(io.BytesIO(content)) as archive:
                    infos = archive.infolist()
                    if len(infos) > 2000 or sum(i.file_size for i in infos) > MAX_UNZIPPED_BYTES:
                        raise ValueError("Arxiv juda katta yoki fayllari juda ko'p.")
                    for info in infos:
                        target = _safe_archive_target(out, info.filename)
                        if target is None:
                            continue
                        if info.is_dir():
                            target.mkdir(parents=True, exist_ok=True)
                        else:
                            target.parent.mkdir(parents=True, exist_ok=True)
                            target.write_bytes(archive.read(info))
            except zipfile.BadZipFile:
                safe = pathlib.Path(name.replace("\\", "/")).name or "file.bin"
                (out / safe).write_bytes(content)
    except (py7zr.exceptions.ArchiveError, rarfile.Error) as exc:
        raise ValueError(f"Arxivni ochib bo'lmadi: {exc}") from exc
    files = sorted(str(p.relative_to(out)).replace("\\", "/") for p in out.rglob("*") if p.is_file())
    total_size = sum(p.stat().st_size for p in out.rglob("*") if p.is_file())
    if len(files) > 2000 or total_size > MAX_UNZIPPED_BYTES:
        raise ValueError("Ochilgan arxiv juda katta yoki fayllari juda ko'p.")
    return out, files


def _decode_text_bytes(raw: bytes) -> str:
    """Matn fayllari uchun keng tarqalgan encoding fallback."""
    for encoding in ("utf-8-sig", "cp1251", "latin-1"):
        try:
            return raw.decode(encoding)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def _is_ignored_archive_path(name: str) -> bool:
    parts = pathlib.PurePosixPath(name.replace("\\\\", "/")).parts
    return any(part == "__MACOSX" or part.startswith("._") for part in parts)


def _read_texts(folder: pathlib.Path, names: list[str], budget: int) -> tuple[list[dict], int, list[str]]:
    """Matnli fayllarni UTF-8/cp1251/latin-1 bilan o'qiydi; limit bo'lsa aniq yo'l beradi."""
    items, ignored = [], []
    for n in names:
        if _is_ignored_archive_path(n):
            ignored.append(n)
            continue
        item = {"path": n}
        if pathlib.Path(n).suffix.lower() in TEXT_EXT:
            raw = (folder / n).read_bytes()
            full = _decode_text_bytes(raw)
            txt = full[:max(0, min(6000, budget))]
            budget -= len(txt)
            item["content"] = txt
            if len(full) > len(txt):
                item["truncated"] = True
                item["full_read_tool"] = "read_unzipped_file"
                item["full_read_args"] = {"folder": str(folder), "relative_path": n}
            if budget <= 0 and len(full) > len(txt):
                item["truncated"] = True
        items.append(item)
    return items, budget, ignored


@mcp.tool(annotations=_RO)
async def download_and_unzip(file_url_or_path: str, max_chars: int = 20000) -> str:
    """
    Fayl kaliti ('files/xxx.zip') yoki https havola bo'yicha GET bilan yuklab, zip bo'lsa ochadi
    va ochilgan fayllarning RO'YXATI + matnli/kod fayllari MAZMUNINI qaytaradi.
    Ruxsat etilgan hostlar: erp.api.najottalim.uz (token bilan) va r2.dev saqlagichi (tokensiz).
    Kesilgan fayl ("truncated": true) ni read_unzipped_file bilan to'liq o'qing.
    """
    status, content = await _fetch_bytes(file_url_or_path)
    if status != 200:
        return f"HTTP {status}: fayl yuklanmadi."
    if len(content) > MAX_ZIP_BYTES:
        return "Fayl juda katta (50MB dan oshdi)."
    out, names = _extract(content, file_url_or_path)
    files, _ = _read_texts(out, names, max_chars)
    return _trim(json.dumps({"folder": str(out), "files": files}, ensure_ascii=False, indent=2))


@mcp.tool(annotations=_RO)
def read_unzipped_file(folder: str, relative_path: str) -> str:
    """Ochilgan papkadagi matnli (kod) faylni o'qiydi."""
    base = pathlib.Path(folder).resolve()
    if not base.is_relative_to(WORKDIR.resolve()):
        raise ValueError("Faqat download_and_unzip yaratgan papkalar.")
    target = (base / relative_path).resolve()
    if not target.is_relative_to(base):
        raise ValueError("Papkadan tashqariga chiqib bo'lmaydi.")
    return _trim(_decode_text_bytes(target.read_bytes()))


# ---------------------------------------------------------------------------
# Nomli (hujjatlashtirilgan) toollar. Hammasi faqat GET.
# Yo'llar API_PREFIX bilan birlashtiriladi (standart: /api/staff).
# ---------------------------------------------------------------------------
async def _rel(path: str, params=None) -> httpx.Response:
    return await _get(f"{API_PREFIX}{path}", params)


def _clean(params: dict) -> dict:
    return {k: v for k, v in params.items() if v is not None}


def _items(j):
    """Javobdan ro'yxatni topishga urinadi (data/items/rows/list)."""
    if isinstance(j, list):
        return j
    if isinstance(j, dict):
        for k in ("homework", "data", "items", "rows", "results", "list", "content"):
            v = j.get(k)
            if isinstance(v, list):
                return v
            if isinstance(v, dict):
                inner = _items(v)
                if inner:
                    return inner
    return []


@mcp.tool(annotations=_RO)
async def get_profile() -> str:
    """Tizimga kirgan xodim profili. GET /profile"""
    return _render(await _rel("/profile"))


@mcp.tool(annotations=_RO)
async def get_permissions() -> str:
    """Xodim menyulari va huquqlari. GET /access-control/menus va /permissions"""
    a = await _rel("/access-control/menus")
    b = await _rel("/access-control/permissions")
    return _trim("MENUS:\n" + _render(a) + "\n\nPERMISSIONS:\n" + _render(b))


@mcp.tool(annotations=_RO)
async def get_groups(page: int = 1, per_page: int = 50,
                     statuses: list[int] | None = None,
                     student_control_actions: list[str] | None = None) -> str:
    """Guruhlar ro'yxati (filtr bilan). GET /groups"""
    params = _clean({"page": page, "perPage": per_page,
                     "statuses": statuses,
                     "studentControlActions": student_control_actions})
    return _render(await _rel("/groups", params))


@mcp.tool(annotations=_RO)
async def get_group(group_id: int, with_extra: bool = False) -> str:
    """Guruh haqida ma'lumot. with_extra=True bo'lsa info, parameters va academics ham."""
    out = ["DETAILS:\n" + _render(await _rel(f"/groups/{group_id}"))]
    if with_extra:
        for sub in ("info", "parameters", "academics"):
            out.append(f"{sub.upper()}:\n" + _render(await _rel(f"/groups/{group_id}/{sub}")))
    return _trim("\n\n".join(out))


@mcp.tool(annotations=_RO)
async def get_group_students(group_id: int, page: int = 1, per_page: int = 100,
                             student_id: int | None = None) -> str:
    """Guruh talabalari. GET /groups/{groupId}/students"""
    params = _clean({"page": page, "perPage": per_page, "id": student_id})
    return _render(await _rel(f"/groups/{group_id}/students", params))


@mcp.tool(annotations=_RO)
async def get_group_schedule(group_id: int) -> str:
    """Dars jadvali va davomat sxemasi. GET /schedule-items/{groupId}/group-schema"""
    return _render(await _rel(f"/schedule-items/{group_id}/group-schema"))


@mcp.tool(annotations=_RO)
async def get_group_homework(group_id: int, page: int = 1, per_page: int = 50) -> str:
    """Guruhga berilgan uy vazifalari. GET /groups/{groupId}/homework"""
    return _render(await _rel(f"/groups/{group_id}/homework", {"page": page, "perPage": per_page}))


@mcp.tool(annotations=_RO)
async def get_homework_results(homework_id: int, status: int | None = None) -> str:
    """
    Vazifa natijalari (talabalar ro'yxati). status: 1=kutayotgan (tekshirilmagan),
    2=qaytarilgan, 3=qabul qilingan, 5=bajarmagan.
    GET /homework/{homeworkId}/results
    """
    return _render(await _rel(f"/homework/{homework_id}/results",
                              _clean({"id": homework_id, "status": status})))


@mcp.tool(annotations=_RO)
async def get_homework_chat(homework_id: int, student_id: int) -> str:
    """Ustoz va talaba yozishmalari (oldingi izohlar). GET /homework/{id}/chats"""
    return _render(await _rel(f"/homework/{homework_id}/chats", {"studentId": student_id}))



@mcp.tool(annotations=ToolAnnotations(
    readOnlyHint=False, destructiveHint=False, idempotentHint=False, openWorldHint=True
))
async def submit_homework_review(
    homework_chat_id: int,
    message: str,
    score: float,
    allow_resubmission: bool = False,
    attachments: list[dict] | None = None,
) -> str:
    """
    ERP'ga izoh va baho yuboradi: POST /api/staff/homework-chat/check.

    FAQAT o'qituvchi aynan shu o'quvchi uchun yakuniy izoh va ballni aniq
    tasdiqlagandan keyin chaqiring. "Tekshir", "ko'rib chiq", "izohni tayyorla"
    yuborishga ruxsat emas. O'qituvchi nusxalab tekshirgan/tahrirlagan izohni
    qayta yuborib, "tasdiqlayman, yubor" deganidan keyingina ishlating.
    Bir tasdiq faqat bitta o'quvchi uchun amal qiladi.

    homework_chat_id = get_student_submission natijasidagi talabaning yuborgan
    xabariga tegishli homeworkChatId; message = tasdiqlangan izoh;
    score = bonus qo'shilgan yakuniy jami ball; allow_resubmission = qayta topshirish;
    attachments = ixtiyoriy fayl obyektlari ro'yxati.

    Majburiy qoida: yakuniy score 60 dan kichik bo'lsa, allowResubmission
    avtomatik True qilinadi (caller False yuborgan bo'lsa ham).
    """
    if not isinstance(homework_chat_id, int) or homework_chat_id <= 0:
        raise ValueError("homework_chat_id musbat integer bo'lishi kerak.")
    if not isinstance(message, str) or not message.strip():
        raise ValueError("Izoh bo'sh bo'lmasligi kerak.")
    if isinstance(score, bool) or not isinstance(score, (int, float)) or score < 0:
        raise ValueError("score manfiy bo'lmagan son bo'lishi kerak.")
    if not isinstance(allow_resubmission, bool):
        raise ValueError("allow_resubmission boolean bo'lishi kerak.")
    # Yakuniy ball 60 dan past bo'lsa qayta topshirish har doim yoqiladi.
    allow_resubmission = allow_resubmission or score < 60
    if attachments is None:
        attachments = []
    if not isinstance(attachments, list):
        raise ValueError("attachments ro'yxat bo'lishi kerak.")

    payload = {
        "homeworkChatId": homework_chat_id,
        "message": message.strip(),
        "attachments": attachments,
        "allowResubmission": allow_resubmission,
        "score": score,
    }
    response = await _post(f"{API_PREFIX}/homework-chat/check", payload)
    try:
        result = response.json()
    except Exception:
        result = {"raw": response.text}
    if response.status_code not in (200, 201) or not isinstance(result, dict) or result.get("success") is not True:
        return json.dumps({"success": False, "httpStatus": response.status_code, "response": result},
                          ensure_ascii=False, indent=2)
    return json.dumps({
        "success": True,
        "httpStatus": response.status_code,
        "message": "Izoh va ball ERP'ga yuborildi.",
        "data": result.get("data"),
    }, ensure_ascii=False, indent=2)


@mcp.tool(annotations=_RO)
async def find_unchecked_homework(group_id: int, include_reviewed: bool = False) -> str:
    """
    Waiting/resubmitted vazifalarni chiqaradi. Oxirgi chat xabari va status asosida
    allaqachon ko'rib chiqilgan talabalar default ro'yxatdan chiqariladi.
    """
    found, page, total = [], 1, None

    def rows_from(payload):
        if isinstance(payload, list):
            return payload
        if isinstance(payload, dict):
            for key in ("data", "results", "items", "homework", "rows"):
                value = payload.get(key)
                if isinstance(value, list):
                    return value
                if isinstance(value, dict):
                    nested = rows_from(value)
                    if nested:
                        return nested
        return []

    def student_id_of(row):
        for key in ("studentId", "student_id", "userId", "id"):
            value = row.get(key)
            if isinstance(value, int) and value > 0:
                return value
        student = row.get("student") or row.get("user") or {}
        value = student.get("id") if isinstance(student, dict) else None
        return value if isinstance(value, int) and value > 0 else None

    while True:
        r = await _rel(f"/groups/{group_id}/homework", {"page": page, "perPage": 50})
        if r.status_code != 200:
            return _render(r)
        payload = r.json() or {}
        data = payload.get("data") or {}
        items = data.get("homework") or rows_from(data)
        total = data.get("total", len(items))
        for hw in items:
            lesson = hw.get("lesson") or {}
            desc = (hw.get("homeworkInfo") or {}).get("desc") or ""
            homework_id = hw.get("id")
            status_results = {}
            students = {}
            for status_code, status_name in ((1, "waiting"), (2, "resubmitted"), (3, "accepted")):
                rr = await _rel(f"/homework/{homework_id}/results",
                                _clean({"id": homework_id, "status": status_code}))
                if rr.status_code != 200:
                    status_results[status_name] = {"httpStatus": rr.status_code, "error": rr.text[:500]}
                    continue
                try:
                    result_payload = rr.json()
                except Exception:
                    result_payload = {}
                status_results[status_name] = result_payload
                for row in rows_from(result_payload):
                    sid = student_id_of(row)
                    if sid:
                        students[sid] = {"row": row, "status": status_code}

            student_details = []
            for sid, meta in students.items():
                chat_response = await _rel(f"/homework/{homework_id}/chats", {"studentId": sid})
                chats = []
                if chat_response.status_code == 200:
                    try:
                        chat_data = (chat_response.json() or {}).get("data") or {}
                        chats = chat_data.get("homeworkChats") or chat_data.get("chats") or []
                    except Exception:
                        chats = []
                chats = sorted(chats, key=lambda x: str(x.get("createdAt") or ""))
                last = chats[-1] if chats else {}
                sender = last.get("sender") or {}
                last_from = "teacher" if sender.get("userType") == 1 else (
                    "student" if sender.get("userType") == 2 else "other" if last else None
                )
                status_value = meta["row"].get("status", meta["status"])
                already_reviewed = status_value in (2, 3) or (
                    last_from == "teacher" and any(
                        (chat.get("sender") or {}).get("userType") == 2
                        and str(chat.get("createdAt") or "") < str(last.get("createdAt") or "")
                        for chat in chats[:-1]
                    )
                )
                detail = {
                    "studentId": sid,
                    "student": meta["row"].get("student") or meta["row"].get("user") or meta["row"],
                    "status": status_value,
                    "already_reviewed": already_reviewed,
                    "last_message_from": last_from,
                    "last_score": last.get("score", meta["row"].get("score")),
                    "reviewed_at": last.get("createdAt") if already_reviewed and last_from == "teacher"
                                   else meta["row"].get("reviewedAt") or meta["row"].get("checkedAt"),
                }
                if include_reviewed or not already_reviewed:
                    student_details.append(detail)

            found.append({
                "homeworkId": homework_id,
                "lessonId": lesson.get("id"),
                "lesson": lesson.get("name"),
                "lessonDate": lesson.get("date"),
                "deadline": hw.get("deadline"),
                "waitingCount": sum(1 for x in student_details if not x["already_reviewed"]),
                "resubmissionCount": hw.get("resubmittedHomeworkCount") or hw.get("returnedHomeworkCount") or 0,
                "studentsCount": hw.get("studentsCount"),
                "acceptedCount": hw.get("acceptedHomeworkCount"),
                "taskLinks": re.findall(r'href="([^"]+)"', desc),
                "studentResults": status_results,
                "students": student_details,
            })
        if not items or page * 50 >= total:
            break
        page += 1
    return json.dumps({"groupId": group_id, "totalHomeworks": total, "include_reviewed": include_reviewed,
                       "withUnchecked": found}, ensure_ascii=False, indent=2)


@mcp.tool(annotations=_RO)
async def get_group_students_count(group_id: int) -> str:
    """Guruhdagi talabalar soni. GET /groups/{id}/students/count"""
    return _render(await _rel(f"/groups/{group_id}/students/count"))


@mcp.tool(annotations=_RO)
async def get_schedule_items(page: int = 1, per_page: int = 50) -> str:
    """Umumiy dars jadvallari. GET /schedule-items"""
    return _render(await _rel("/schedule-items", {"page": page, "perPage": per_page}))


@mcp.tool(annotations=_RO)
async def get_student_schedule(schedule_id: int, student_id: int, page: int = 1, per_page: int = 50) -> str:
    """Talabaning dars/davomat sxemasi. GET /schedule-items/{id}/student-schema"""
    return _render(await _rel(f"/schedule-items/{schedule_id}/student-schema",
                              {"studentId": student_id, "page": page, "perPage": per_page}))


@mcp.tool(annotations=_RO)
async def get_homework_chat_count() -> str:
    """Uy vazifasi chatlaridagi xabarlar soni. GET /homework-chat/count"""
    return _render(await _rel("/homework-chat/count"))


@mcp.tool(annotations=_RO)
async def get_notifications_count() -> str:
    """O'qilmagan bildirishnomalar soni. GET /notifications/count"""
    return _render(await _rel("/notifications/count"))


@mcp.tool(annotations=_RO)
async def get_student_submission(homework_id: int, student_id: int, max_chars: int = 20000) -> str:
    """
    Bitta talabaning topshirgan ishini to'liq olib keladi: yozishmalar (talaba xabari, avvalgi
    izohlar) + talaba yuborgan arxiv/fayllarni yuklab ochadi va matnli/kod fayllarini o'qib beradi.
    Talaba faqat ID bilan ko'rsatiladi. Faqat GET.

    AI tekshiruv tartibi: avval faqat shu talabaning topshirig'ini va darsda o'tilgan
    mavzularni solishtirib tahlil qiling. Aniq xato bo'lsa, qaysi masalada va nima sababdan
    ekanini tushuntiring; mayda uslubiy farqlar yoki hali o'tilmagan mavzularni xato demang.
    To'g'ri yechim nimani bajarishi kerakligini ayting. O'zingiz yakuniy ball yoki talaba
    izohini belgilamang: tahlilni ustozga ko'rsating va ustoz izoh hamda ballni berguncha
    kuting. Ustoz javobidan keyingina navbatdagi talabani tekshiring. ERP ga hech narsa yozmang.
    """
    r = await _rel(f"/homework/{homework_id}/chats", {"studentId": student_id})
    if r.status_code != 200:
        return _render(r)
    data = (r.json() or {}).get("data") or {}
    messages, attachments, budget = [], [], max_chars
    for c in data.get("homeworkChats") or []:
        sender = c.get("sender") or {}
        is_student = sender.get("userType") == 2
        messages.append({
            "homeworkChatId": c.get("id"),
            "from": "student" if is_student else "teacher_or_other",
            "message": c.get("message"),
            "status": c.get("status"),
            "createdAt": c.get("createdAt"),
        })
        if not is_student:
            continue
        for a in c.get("attachments") or []:
            key = a.get("url") or a.get("key")
            entry = {"name": a.get("origName"), "size": a.get("size")}
            try:
                status, content = await _fetch_bytes(key)
                if status != 200:
                    entry["error"] = f"HTTP {status}"
                elif len(content) > MAX_ZIP_BYTES:
                    entry["error"] = "fayl juda katta"
                else:
                    folder, names = _extract(content, a.get("origName") or key)
                    entry["folder"] = str(folder)
                    entry["files"], budget, entry["ignored"] = _read_texts(folder, names, budget)
            except Exception as e:  # noqa: BLE001
                entry["error"] = str(e)
            attachments.append(entry)
    return _trim(json.dumps({
        "lesson": (data.get("lesson") or {}).get("name"),
        "homeworkDescriptionHtml": (data.get("homeworkInfo") or {}).get("desc"),
        "messages": messages,
        "attachments": attachments,
    }, ensure_ascii=False, indent=2))


@mcp.tool(annotations=_RO)
async def screenshot_notion_page(notion_url: str, full_page: bool = True, wait_ms: int = 1200, expand_toggles: bool = False):
    """
    Ommaga ochiq Notion sahifasini Chromium'da screenshot qiladi.
    Faqat public Notion URL'lari; login yoki workspace ruxsatini chetlab o'tmaydi.
    """
    parsed = urlparse(notion_url)
    host = (parsed.hostname or "").lower()
    allowed = (
        host == "app.notion.com"
        or host == "notion.so" or host.endswith(".notion.so")
        or host == "notion.site" or host.endswith(".notion.site")
    )
    try:
        port = parsed.port
    except ValueError:
        port = -1
    if parsed.scheme != "https" or not allowed or parsed.username or parsed.password or port not in (None, 443):
        raise ValueError("Faqat HTTPS app.notion.com, notion.so yoki notion.site havolalari qabul qilinadi.")

    wait_ms = max(0, min(int(wait_ms), 2500))
    async with async_playwright() as p:
        launch_options = {"headless": True}
        executable = os.environ.get("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH")
        if executable:
            launch_options["executable_path"] = executable
        browser = await p.chromium.launch(**launch_options)
        try:
            context = await browser.new_context(
                viewport={"width": 1440, "height": 1000},
                device_scale_factor=1,
                locale="en-US",
            )
            page = await context.new_page()
            page.set_default_timeout(30000)

            async def guard_request(route):
                request = route.request
                target = urlparse(request.url)
                target_host = (target.hostname or "").lower()
                target_allowed = (
                    target_host == "app.notion.com"
                    or target_host == "notion.so" or target_host.endswith(".notion.so")
                    or target_host == "notion.site" or target_host.endswith(".notion.site")
                )
                if request.is_navigation_request() and (target.scheme != "https" or not target_allowed):
                    await route.abort()
                elif request.resource_type in {"image", "media", "font"}:
                    await route.abort()
                else:
                    await route.continue_()

            await page.route("**/*", guard_request)
            navigation_error = None
            try:
                await page.goto(notion_url, wait_until="commit", timeout=12000)
            except Exception as exc:
                navigation_error = f"{type(exc).__name__}: {exc}"

            try:
                await page.wait_for_function(
                    "() => document.body && document.body.innerText.trim().length > 20",
                    timeout=5000,
                )
            except Exception:
                pass
            if wait_ms:
                await page.wait_for_timeout(wait_ms)

            if expand_toggles:
                # Faqat sahifa ichidagi toggle boshqaruvlarini ochamiz; tashqi havolalarga o'tmaymiz.
                for _ in range(12):
                    toggles = page.locator('[aria-expanded="false"]')
                    count = min(await toggles.count(), 200)
                    if not count:
                        break
                    changed = False
                    for index in range(count):
                        try:
                            item = toggles.nth(index)
                            if await item.is_visible():
                                await item.click(timeout=1500)
                                changed = True
                        except Exception:
                            continue
                    if not changed:
                        break

            screenshot = None
            screenshot_error = None
            for attempt in range(2):
                try:
                    screenshot = await page.screenshot(
                        full_page=bool(full_page),
                        type="png",
                        timeout=30000,
                        animations="disabled",
                        caret="hide",
                    )
                    break
                except Exception as exc:
                    screenshot_error = exc
                    if attempt == 0:
                        await page.wait_for_timeout(500)
            if screenshot is None:
                raise RuntimeError(f"Screenshot 2 urinishda ham bajarilmadi: {screenshot_error}")
            note = "Public Notion sahifasi screenshoti."
            if navigation_error:
                note += f" Sahifani ochishda xabar: {navigation_error}"
            return [
                TextContent(type="text", text=note),
                ImageContent(type="image", data=base64.b64encode(screenshot).decode("ascii"), mimeType="image/png"),
            ]
        finally:
            await browser.close()


@mcp.tool(annotations=_RO)
async def fetch_notion_page(notion_url: str, max_chars: int = 30000) -> str:
    """
    Public Notion sahifasini HTTP orqali o'qiydi.
    HTML ko'rinadigan matni va Notion'ning serverga joylangan recordMap JSON ma'lumotlarini tahlil qiladi.
    Render'da xotira sarflaydigan Chromium fallback ishlatilmaydi.
    """
    def allowed_notion_url(value: str) -> bool:
        try:
            parsed_url = urlparse(value)
            hostname = (parsed_url.hostname or "").lower().rstrip(".")
            port = parsed_url.port
        except (TypeError, ValueError):
            return False
        allowed_host = (
            hostname == "app.notion.com"
            or hostname == "notion.so" or hostname.endswith(".notion.so")
            or hostname == "notion.site" or hostname.endswith(".notion.site")
        )
        return (
            parsed_url.scheme == "https"
            and allowed_host
            and not parsed_url.username
            and not parsed_url.password
            and port in (None, 443)
        )

    if not allowed_notion_url(notion_url):
        raise ValueError(
            "Faqat HTTPS app.notion.com, notion.so va notion.site URL'lari qabul qilinadi."
        )

    try:
        max_chars = max(1000, min(int(max_chars), 100000))
    except (TypeError, ValueError):
        max_chars = 30000

    headers = {
        "User-Agent": (
            "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
        ),
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9,uz;q=0.8",
        "Cache-Control": "no-cache",
    }

    def extract_html_data(source: str) -> tuple[str, str, list[str]]:
        """HTML ko'rinadigan matni, title va JSON scriptlarini ajratadi."""
        from html.parser import HTMLParser

        class NotionHTMLParser(HTMLParser):
            BLOCK_TAGS = {
                "address", "article", "aside", "blockquote", "br", "dd", "div",
                "dl", "dt", "fieldset", "figcaption", "figure", "footer", "form",
                "h1", "h2", "h3", "h4", "h5", "h6", "header", "hr", "li",
                "main", "nav", "ol", "p", "pre", "section", "table", "td",
                "th", "tr", "ul",
            }
            SKIP_TAGS = {"style", "noscript", "svg", "template"}

            def __init__(self):
                super().__init__(convert_charrefs=True)
                self.parts = []
                self.title_parts = []
                self.scripts = []
                self.current_script = None
                self.skip_stack = []
                self.in_title = False

            def handle_starttag(self, tag, attrs):
                tag = tag.lower()
                attrs = dict(attrs)
                if tag == "script":
                    self.current_script = {
                        "id": attrs.get("id", ""),
                        "type": attrs.get("type", ""),
                        "parts": [],
                    }
                    return
                if tag in self.SKIP_TAGS:
                    self.skip_stack.append(tag)
                    return
                if self.skip_stack:
                    return
                if tag == "title":
                    self.in_title = True
                if tag in self.BLOCK_TAGS:
                    self.parts.append("\n")

            def handle_endtag(self, tag):
                tag = tag.lower()
                if tag == "script" and self.current_script is not None:
                    script_text = "".join(self.current_script["parts"]).strip()
                    if script_text:
                        self.scripts.append({
                            "id": self.current_script["id"],
                            "type": self.current_script["type"],
                            "text": script_text,
                        })
                    self.current_script = None
                    return
                if self.skip_stack:
                    if tag == self.skip_stack[-1]:
                        self.skip_stack.pop()
                    return
                if tag == "title":
                    self.in_title = False
                if tag in self.BLOCK_TAGS:
                    self.parts.append("\n")

            def handle_data(self, data):
                if self.current_script is not None:
                    self.current_script["parts"].append(data)
                    return
                if self.skip_stack:
                    return
                if self.in_title:
                    self.title_parts.append(data)
                else:
                    self.parts.append(data)

        parser = NotionHTMLParser()
        try:
            parser.feed(source)
            parser.close()
        except Exception:
            pass

        title = re.sub(r"\s+", " ", html.unescape(" ".join(parser.title_parts))).strip()
        visible = html.unescape("".join(parser.parts)).replace("\xa0", " ")
        visible = re.sub(r"[ \t\f\v]+", " ", visible)
        visible = re.sub(r" *\n *", "\n", visible)
        visible = re.sub(r"\n{3,}", "\n\n", visible).strip()
        return title, visible, parser.scripts

    def record_map_text(value) -> list[str]:
        """Notion recordMap bloklarini, jumladan nested toggle childlarini tartib bilan yig'adi."""
        found = []
        seen_text = set()
        visited_maps = set()

        def add(text):
            if not isinstance(text, str):
                return
            text = html.unescape(text).replace("\xa0", " ").strip()
            if text and text not in seen_text:
                seen_text.add(text)
                found.append(text)

        def unwrap(entry):
            current = entry
            # Ayrim public API javoblarida value bir necha marta wrapper qilingan bo'ladi.
            for _ in range(5):
                if not isinstance(current, dict):
                    break
                nested = current.get("value")
                if isinstance(nested, dict) and not any(k in current for k in ("properties", "content", "type")):
                    current = nested
                else:
                    break
            return current

        def rich_text(node):
            if isinstance(node, str):
                add(node)
            elif isinstance(node, list):
                if node and isinstance(node[0], str):
                    add(node[0])
                else:
                    for child in node:
                        rich_text(child)
            elif isinstance(node, dict):
                for key in ("plain_text", "text"):
                    item = node.get(key)
                    if isinstance(item, str):
                        add(item)
                    elif isinstance(item, dict):
                        rich_text(item.get("content", item))
                for key in ("title", "rich_text", "caption", "description"):
                    if key in node:
                        rich_text(node[key])

        def collect_blocks(node, depth=0):
            if depth > 40 or not isinstance(node, (dict, list)):
                return
            if isinstance(node, dict):
                record_map = node.get("recordMap")
                if isinstance(record_map, dict):
                    marker = id(record_map)
                    if marker not in visited_maps:
                        visited_maps.add(marker)
                        blocks = record_map.get("block", {})
                        entries = blocks.values() if isinstance(blocks, dict) else (
                            blocks if isinstance(blocks, list) else []
                        )
                        for entry in entries:
                            block = unwrap(entry)
                            if not isinstance(block, dict):
                                continue
                            props = block.get("properties", {})
                            if isinstance(props, dict):
                                for prop_value in props.values():
                                    rich_text(prop_value)
                for child in node.values():
                    collect_blocks(child, depth + 1)
            else:
                for child in node:
                    collect_blocks(child, depth + 1)

        collect_blocks(value)
        return found

    http_error = None
    current_url = notion_url
    try:
        async with httpx.AsyncClient(
            timeout=httpx.Timeout(18.0, connect=7.0, read=15.0),
            follow_redirects=False,
            headers=headers,
            limits=httpx.Limits(max_connections=4, max_keepalive_connections=2),
        ) as client:
            response = None
            for _ in range(8):
                response = await client.get(current_url)
                if response.status_code not in (301, 302, 303, 307, 308):
                    break
                location = response.headers.get("location")
                if not location:
                    break
                next_url = str(httpx.URL(current_url).join(location))
                if not allowed_notion_url(next_url):
                    raise ValueError(
                        f"Notion ruxsat etilmagan hostga yo'naltirdi: {urlparse(next_url).hostname}"
                    )
                current_url = next_url

            if response is None:
                http_error = "HTTP so'rovidan javob olinmadi."
            elif response.status_code != 200:
                http_error = f"Public sahifa HTTP {response.status_code} qaytardi."
            else:
                title, visible, scripts = extract_html_data(response.text)
                # HTML ko'rinishi faqat sarlavha/bo'limlarni berishi mumkin; nested bloklar uchun API'ni ham tekshiramiz.

                extracted = []
                script_errors = 0
                for script in scripts:
                    script_text = script["text"]
                    # Notion va Next.js odatda recordMap'ni JSON script ichida beradi.
                    if not (
                        script["type"] == "application/json"
                        or script["id"] in {"__NEXT_DATA__", "__next_data"}
                        or "recordMap" in script_text
                    ):
                        continue
                    candidates = [script_text]
                    # __NEXT_DATA__ va ayrim wrapper'lar JSON obyektni qo'shimcha matn bilan o'rashi mumkin.
                    first = script_text.find("{")
                    last = script_text.rfind("}")
                    if first >= 0 and last > first:
                        candidates.append(script_text[first:last + 1])
                    parsed_json = None
                    for candidate in candidates:
                        try:
                            parsed_json = json.loads(candidate)
                            break
                        except (json.JSONDecodeError, TypeError):
                            continue
                    if parsed_json is not None:
                        extracted.extend(record_map_text(parsed_json))
                    else:
                        script_errors += 1

                # Ba'zi Notion build'larida JSON scriptdan tashqari HTML ichida escaped recordMap bo'ladi.
                if not extracted and "recordMap" in response.text:
                    match = re.search(r'"recordMap"\s*:\s*(\{.*?\})\s*[,}]', response.text, re.S)
                    if match:
                        try:
                            record_map = json.loads(match.group(1))
                            blocks = record_map.get("block", {})
                            for block_entry in blocks.values() if isinstance(blocks, dict) else []:
                                block_value = block_entry.get("value", {}) if isinstance(block_entry, dict) else {}
                                props = block_value.get("properties", {}) if isinstance(block_value, dict) else {}
                                for prop_value in props.values() if isinstance(props, dict) else []:
                                    # Fallback extractor handles Notion's nested rich-text arrays.
                                    def walk_rich(item):
                                        if isinstance(item, str):
                                            extracted.append(item)
                                        elif isinstance(item, list):
                                            if item and isinstance(item[0], str):
                                                extracted.append(item[0])
                                            else:
                                                for sub in item:
                                                    walk_rich(sub)
                                        elif isinstance(item, dict):
                                            if isinstance(item.get("plain_text"), str):
                                                extracted.append(item["plain_text"])
                                            if isinstance(item.get("text"), dict):
                                                walk_rich(item["text"].get("content"))
                                    walk_rich(prop_value)
                        except (json.JSONDecodeError, AttributeError, TypeError):
                            pass

                # Dublikat va bo'sh satrlarni olib tashlab, bloklar ko'rinishida chiqaramiz.
                clean_lines = []
                seen_lines = set()
                for item in extracted:
                    line = re.sub(r"\s+", " ", str(item)).strip()
                    if line and line not in seen_lines:
                        seen_lines.add(line)
                        clean_lines.append(line)
                json_content = "\n".join(clean_lines).strip()

                if len(json_content) >= 20:
                    content = json_content[:max_chars]
                    return json.dumps({
                        "success": True,
                        "method": "notion_record_map_json",
                        "url": current_url,
                        "title": title,
                        "content": content,
                        "truncated": len(json_content) > max_chars,
                        "contentLength": len(json_content),
                        "htmlVisibleLength": len(visible),
                    }, ensure_ascii=False, indent=2)

                http_error = (
                    "HTTP 200 olindi, ammo sahifa matni HTML yoki Notion JSON ichidan topilmadi. "
                    f"HTML={len(response.content)} bayt, ko'rinadigan matn={len(visible)} belgi, "
                    f"JSON scriptlar={len(scripts)}, JSON parse xatolari={script_errors}."
                )

                # Public Notion sahifalarida kontent ba'zan HTML'ga emas,
                # loadCachedPageChunk endpoint javobiga joylanadi.
                page_match = re.search(
                    r"([0-9a-fA-F]{32})(?:[?#/]|$)",
                    urlparse(current_url).path.rstrip("/").split("/")[-1],
                )
                page_id = None
                if page_match:
                    raw_page_id = page_match.group(1).lower()
                    # Notion API pageId qiymatini UUID formatida kutadi.
                    page_id = (
                        f"{raw_page_id[:8]}-{raw_page_id[8:12]}-{raw_page_id[12:16]}-"
                        f"{raw_page_id[16:20]}-{raw_page_id[20:]}"
                    )
                if page_id:
                    try:
                        api_response = await client.post(
                            "https://www.notion.so/api/v3/loadCachedPageChunk",
                            json={
                                "pageId": page_id,
                                "limit": 100,
                                "chunkNumber": 0,
                                "cursor": {"stack": []},
                                "verticalColumns": False,
                            },
                            headers={
                                "Referer": current_url,
                                "Origin": "https://www.notion.so",
                                "Content-Type": "application/json",
                            },
                        )
                        if api_response.status_code == 200:
                            try:
                                api_data = api_response.json()
                            except ValueError:
                                api_data = None
                            if api_data is not None:
                                # loadCachedPageChunk ayrim sahifalarda faqat root bloklarni qaytaradi.
                                # Toggle/accordion ichidagi child block ID'larni public getRecordValues orqali yuklaymiz.
                                def block_entries(payload):
                                    if not isinstance(payload, dict):
                                        return {}
                                    record_map = payload.get("recordMap", {})
                                    blocks = record_map.get("block", {}) if isinstance(record_map, dict) else {}
                                    return blocks if isinstance(blocks, dict) else {}

                                def block_value(entry):
                                    current = entry
                                    for _ in range(5):
                                        if not isinstance(current, dict):
                                            return {}
                                        nested = current.get("value")
                                        if isinstance(nested, dict) and not any(
                                            key in current for key in ("properties", "content", "type")
                                        ):
                                            current = nested
                                        else:
                                            return current
                                    return current if isinstance(current, dict) else {}

                                known_blocks = block_entries(api_data)
                                pending_ids = []
                                for entry in list(known_blocks.values()):
                                    block = block_value(entry)
                                    children = block.get("content", []) if isinstance(block, dict) else []
                                    if isinstance(children, list):
                                        pending_ids.extend(
                                            child_id for child_id in children
                                            if isinstance(child_id, str) and child_id not in known_blocks
                                        )

                                hydrated = set()
                                for _ in range(8):
                                    batch = [item for item in dict.fromkeys(pending_ids)
                                             if item not in hydrated and item not in known_blocks][:100]
                                    if not batch:
                                        break
                                    hydrated.update(batch)
                                    try:
                                        # Notion deprecated getRecordValues for block hydration.
                                        # syncRecordValues is the current endpoint used by notion-client;
                                        # each block request must include version=-1 to fetch its latest value.
                                        child_response = await client.post(
                                            "https://www.notion.so/api/v3/syncRecordValues",
                                            json={"requests": [
                                                {"id": child_id, "table": "block", "version": -1}
                                                for child_id in batch
                                            ]},
                                            headers={
                                                "Referer": current_url,
                                                "Origin": "https://www.notion.so",
                                                "Content-Type": "application/json",
                                            },
                                        )
                                        if child_response.status_code != 200:
                                            logger.warning(
                                                "Notion syncRecordValues failed: status=%s body=%s",
                                                child_response.status_code,
                                                child_response.text[:1000],
                                            )
                                            break
                                        child_data = child_response.json()
                                    except (httpx.HTTPError, ValueError) as exc:
                                        logger.warning("Notion child block hydration failed: %s", exc)
                                        break

                                    child_records = block_entries(child_data)
                                    if not child_records and isinstance(child_data, dict):
                                        results = child_data.get("results", [])
                                        if isinstance(results, list):
                                            for index, result in enumerate(results):
                                                if not isinstance(result, dict):
                                                    continue
                                                child_id = result.get("id")
                                                # getRecordValues ko'pincha ID'ni qaytarmaydi; natija so'rov tartibida keladi.
                                                if not isinstance(child_id, str) and index < len(batch):
                                                    child_id = batch[index]
                                                if isinstance(child_id, str):
                                                    child_records[child_id] = result

                                    newly_added = {}
                                    for child_id, record in child_records.items():
                                        if child_id not in known_blocks:
                                            newly_added[child_id] = record
                                    if not newly_added:
                                        break
                                    known_blocks.update(newly_added)
                                    for record in newly_added.values():
                                        block = block_value(record)
                                        children = block.get("content", []) if isinstance(block, dict) else []
                                        if isinstance(children, list):
                                            pending_ids.extend(
                                                child_id for child_id in children
                                                if isinstance(child_id, str) and child_id not in known_blocks
                                            )

                                    # getRecordValues javobi recordMap wrapper'ida kelmasa ham, yagona map'ga birlashtiramiz.
                                    if isinstance(api_data, dict):
                                        api_data.setdefault("recordMap", {}).setdefault("block", {}).update(newly_added)

                                api_lines = record_map_text(api_data)
                                # Diagnostika: API qaytargan obyektning blok tuzilishini aniqlash.
                                if not api_lines:
                                    def inspect_shape(node, depth=0):
                                        if depth > 5 or not isinstance(node, (dict, list)):
                                            return []
                                        found_shapes = []
                                        if isinstance(node, dict):
                                            if "block" in node:
                                                block_node = node.get("block")
                                                block_count = len(block_node) if isinstance(block_node, (dict, list)) else -1
                                                sample = next(iter(block_node.values()), {}) if isinstance(block_node, dict) and block_node else {}
                                                sample_value = sample.get("value", {}) if isinstance(sample, dict) else {}
                                                sample_props = sample_value.get("properties", {}) if isinstance(sample_value, dict) else {}
                                                found_shapes.append({
                                                    "pathDepth": depth,
                                                    "blockCount": block_count,
                                                    "sampleKeys": list(sample.keys())[:12] if isinstance(sample, dict) else [],
                                                    "valueKeys": list(sample_value.keys())[:12] if isinstance(sample_value, dict) else [],
                                                    "propertyKeys": list(sample_props.keys())[:12] if isinstance(sample_props, dict) else [],
                                                })
                                            for child in node.values():
                                                found_shapes.extend(inspect_shape(child, depth + 1))
                                        else:
                                            for child in node[:10]:
                                                found_shapes.extend(inspect_shape(child, depth + 1))
                                        return found_shapes[:8]
                                    http_error += (
                                        " API JSON top-level keys="
                                        + str(list(api_data.keys())[:20] if isinstance(api_data, dict) else type(api_data).__name__)
                                        + "; shape=" + json.dumps(inspect_shape(api_data), ensure_ascii=False)[:1800]
                                    )
                                api_clean = []
                                api_seen = set()
                                for item in api_lines:
                                    line = re.sub(r"\s+", " ", str(item)).strip()
                                    if line and line not in api_seen:
                                        api_seen.add(line)
                                        api_clean.append(line)
                                api_content = "\n".join(api_clean).strip()
                                if len(api_content) >= 20:
                                    return json.dumps({
                                        "success": True,
                                        "method": "notion_public_api",
                                        "url": current_url,
                                        "title": title,
                                        "content": api_content[:max_chars],
                                        "truncated": len(api_content) > max_chars,
                                        "contentLength": len(api_content),
                                    }, ensure_ascii=False, indent=2)

                                if len(visible) >= 20:
                                    return json.dumps({
                                        "success": True,
                                        "method": "http_html",
                                        "url": current_url,
                                        "title": title,
                                        "content": visible[:max_chars],
                                        "truncated": len(visible) > max_chars,
                                        "contentLength": len(visible),
                                    }, ensure_ascii=False, indent=2)
                                http_error += (
                                    f" Public API HTTP 200, lekin blok matni topilmadi "
                                    f"(javob={len(api_response.content)} bayt)."
                                )
                        else:
                            # HTTP xatosining qisqa javob tanasini diagnostika uchun ko'rsatamiz.
                            api_error_body = " ".join((api_response.text or "").split())[:600]
                            http_error += (
                                f" Public API HTTP {api_response.status_code}; "
                                f"javob: {api_error_body or '[empty body]'}."
                            )
                    except Exception as api_exc:
                        http_error += f" Public API: {type(api_exc).__name__}: {api_exc}."
    except Exception as exc:
        http_error = f"{type(exc).__name__}: {exc}"

    # Render free instance xotirasini himoya qilish uchun Chromium ishga tushirilmaydi.
    return json.dumps({
        "success": False,
        "url": current_url,
        "error": "Notion sahifasi HTTP orqali olindi, lekin matn ajratib bo'lmadi.",
        "details": http_error,
        "hint": (
            "Notion public page HTML formatini tekshirish kerak. "
            "Server Chromium fallback'iga o'tmadi, shuning uchun instansiya qayta ishga tushmaydi."
        ),
    }, ensure_ascii=False, indent=2)


# ---------------------------------------------------------------------------
# HTTP (server) rejimi: admin sahifa, himoya qatlami, ishga tushirish
# ---------------------------------------------------------------------------
_FAILS: dict[str, list[float]] = {}


def _locked(ip: str) -> bool:
    now = time.time()
    recent = [t for t in _FAILS.get(ip, []) if now - t < 900]
    _FAILS[ip] = recent
    return len(recent) >= 5  # 15 daqiqada 5 ta noto'g'ri urinishdan keyin qulf


def _jwt_exp(tok: str) -> int | None:
    try:
        payload = tok.split(".")[1]
        payload += "=" * (-len(payload) % 4)
        return int(json.loads(base64.urlsafe_b64decode(payload))["exp"])
    except Exception:  # noqa: BLE001
        return None


_FORM = """<!doctype html><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Najot MCP admin</title>
<body style="font-family:system-ui;max-width:640px;margin:40px auto;padding:0 16px">
<h2>ERP tokenini yangilash</h2>
<p>Token ~24 soatda eskiradi. ERP ga kiring, F12 &rarr; Network &rarr; so'rov &rarr; <code>authorization</code> dagi
<b>Bearer</b>dan keyingi matnni joylang.</p>
<form method="post">
<p><label>Admin kaliti<br><input type="password" name="admin_key" style="width:100%" required></label></p>
<p><label>ERP access token<br><textarea name="token" rows="6" style="width:100%" required></textarea></label></p>
<button type="submit">Saqlash va tekshirish</button></form>
<p>@@MSG@@</p></body>"""


def _page(msg: str = "") -> str:
    return _FORM.replace("@@MSG@@", msg)


if TRANSPORT == "http":
    from starlette.requests import Request
    from starlette.responses import HTMLResponse, PlainTextResponse

    @mcp.custom_route("/healthz", methods=["GET"])
    async def healthz(request: Request):
        return PlainTextResponse("ok")

    @mcp.custom_route(f"/{SECRET}/admin", methods=["GET", "POST"])
    async def admin(request: Request):
        if request.method == "GET":
            return HTMLResponse(_page(), headers={"Cache-Control": "no-store"})
        ip = request.client.host if request.client else "?"
        if _locked(ip):
            return HTMLResponse(_page("Juda ko'p urinish. 15 daqiqadan keyin qayta urinib ko'ring."), 429)
        form = parse_qs((await request.body()).decode("utf-8", "replace"))
        key = (form.get("admin_key") or [""])[0]
        if not hmac.compare_digest(key.encode(), ADMIN_KEY.encode()):
            _FAILS.setdefault(ip, []).append(time.time())
            return HTMLResponse(_page("Admin kaliti noto'g'ri."), 403)
        token = (form.get("token") or [""])[0].strip()
        if token.lower().startswith("bearer "):
            token = token[7:].strip()
        if token.count(".") != 2 or len(token) < 100:
            return HTMLResponse(_page("Bu JWT token ko'rinishida emas."), 400)
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        TOKEN_FILE.write_text(token, encoding="utf-8")
        try:
            os.chmod(TOKEN_FILE, 0o600)
        except OSError:
            pass
        exp = _jwt_exp(token)
        exp_txt = datetime.fromtimestamp(exp, timezone.utc).strftime("%Y-%m-%d %H:%M UTC") if exp else "noma'lum"
        try:
            r = await _get(f"{API_PREFIX}/profile")
            check = "ERP tekshiruvi: OK" if r.status_code == 200 else f"ERP tekshiruvi: HTTP {r.status_code}"
        except Exception as e:  # noqa: BLE001
            check = f"ERP ga ulanib bo'lmadi: {type(e).__name__}"
        return HTMLResponse(_page(html.escape(f"Saqlandi. Token muddati: {exp_txt}. {check}")),
                            headers={"Cache-Control": "no-store"})


class Guard:
    """Maxfiy yo'l (/<MCP_SECRET>/...) va /healthz dan boshqa hamma narsaga 404 beradi."""

    def __init__(self, app):
        self.app = app

    async def _reply(self, send, status: int, body: bytes):
        await send({"type": "http.response.start", "status": status,
                    "headers": [(b"content-type", b"text/plain; charset=utf-8")]})
        await send({"type": "http.response.body", "body": body})

    async def __call__(self, scope, receive, send):
        if scope["type"] == "lifespan":
            return await self.app(scope, receive, send)
        if scope["type"] != "http":
            return
        path = scope["path"]
        seg = path.split("/")[1] if path.startswith("/") and len(path.split("/")) > 1 else ""
        if path == "/healthz":
            return await self.app(scope, receive, send)
        if not hmac.compare_digest(seg.encode(), SECRET.encode()):
            return await self._reply(send, 404, b"Not found")
        if API_KEY and path.startswith(f"/{SECRET}/mcp"):
            auth = dict(scope["headers"]).get(b"authorization", b"").decode()
            if not hmac.compare_digest(auth.encode(), f"Bearer {API_KEY}".encode()):
                return await self._reply(send, 401, b"Unauthorized")
        return await self.app(scope, receive, send)


if __name__ == "__main__":
    if TRANSPORT == "http":
        import uvicorn
        # access_log o'chirilgan: maxfiy yo'l loglarga tushmasin
        uvicorn.run(Guard(mcp.streamable_http_app()), host="0.0.0.0",
                    port=int(os.environ.get("PORT", "8000")),
                    proxy_headers=True, forwarded_allow_ips="*", access_log=False)
    else:
        mcp.run()