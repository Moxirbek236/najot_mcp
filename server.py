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
TEXT_EXT = {".py", ".txt", ".md", ".json", ".js", ".ts", ".html", ".css", ".c", ".c++", ".cc", ".h", ".hpp", ".cpp", ".fprg",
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
    """ZIP/7z/RAR/TAR arxivlarini xavfsiz ochadi; buzilgan ZIP uchun 7z fallback."""
    out = pathlib.Path(tempfile.mkdtemp(dir=WORKDIR))
    lower_name = (name or "").lower()
    def validate_and_copy(entries):
        count = 0
        for member_name, raw, is_dir in entries:
            target = _safe_archive_target(out, member_name)
            if target is None:
                raise ValueError("Arxiv ichida xavfli fayl yo'li aniqlandi.")
            count += 1
            if count > 2000:
                raise ValueError("Arxivda fayllar juda ko'p.")
            if is_dir:
                target.mkdir(parents=True, exist_ok=True)
            else:
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(raw)
    try:
        if lower_name.endswith((".tar.gz", ".tgz")):
            import tarfile
            with tarfile.open(fileobj=io.BytesIO(content), mode="r:gz") as archive:
                members = archive.getmembers()
                if len(members) > 2000 or sum(max(0, m.size) for m in members) > MAX_UNZIPPED_BYTES:
                    raise ValueError("Arxiv juda katta yoki fayllari juda ko'p.")
                entries = []
                for member in members:
                    if member.issym() or member.islnk():
                        raise ValueError("Arxiv ichidagi linklar qabul qilinmaydi.")
                    if member.isdir():
                        entries.append((member.name, b"", True))
                    elif member.isfile():
                        stream = archive.extractfile(member)
                        entries.append((member.name, stream.read() if stream else b"", False))
                validate_and_copy(entries)
        elif lower_name.endswith(".7z"):
            try:
                with py7zr.SevenZipFile(io.BytesIO(content), mode="r") as archive:
                    infos = archive.list()
                    if len(infos) > 2000 or sum(int(getattr(x, "uncompressed", 0) or 0) for x in infos) > MAX_UNZIPPED_BYTES:
                        raise ValueError("Arxiv juda katta yoki fayllari juda ko'p.")
                    for info in infos:
                        if getattr(info, "is_symlink", False) or _safe_archive_target(out, info.filename) is None:
                            raise ValueError("Arxiv ichida xavfli fayl yo'li yoki symlink aniqlandi.")
                    archive.extractall(path=out)
            except Exception as first_error:
                try:
                    import patoolib
                    with tempfile.NamedTemporaryFile(suffix=".7z", delete=False) as tmp:
                        tmp.write(content)
                        archive_path = pathlib.Path(tmp.name)
                    try:
                        patoolib.extract_archive(str(archive_path), outdir=str(out), verbosity=-1)
                    finally:
                        archive_path.unlink(missing_ok=True)
                except Exception:
                    raise ValueError(f"7z ochilmadi: {first_error}")
        elif lower_name.endswith(".rar") or content.startswith(b"Rar!"):
            with tempfile.NamedTemporaryFile(suffix=".rar", delete=False) as tmp:
                tmp.write(content)
                archive_path = pathlib.Path(tmp.name)
            try:
                try:
                    with rarfile.RarFile(str(archive_path)) as archive:
                        infos = archive.infolist()
                        if len(infos) > 2000 or sum(int(i.file_size or 0) for i in infos) > MAX_UNZIPPED_BYTES:
                            raise ValueError("Arxiv juda katta yoki fayllari juda ko'p.")
                        for info in infos:
                            target = _safe_archive_target(out, info.filename)
                            if target is None or info.is_symlink():
                                raise ValueError("Arxiv ichida xavfli yo'l yoki symlink aniqlandi.")
                            if info.is_dir():
                                target.mkdir(parents=True, exist_ok=True)
                            else:
                                target.parent.mkdir(parents=True, exist_ok=True)
                                target.write_bytes(archive.read(info))
                except Exception as first_error:
                    try:
                        import patoolib
                        patoolib.extract_archive(str(archive_path), outdir=str(out), verbosity=-1)
                    except Exception:
                        raise ValueError(f"RAR ochilmadi (unrar/bsdtar/patool talab qilinishi mumkin): {first_error}")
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
                            raise ValueError("Arxiv ichida xavfli fayl yo'li aniqlandi.")
                        if info.is_dir():
                            target.mkdir(parents=True, exist_ok=True)
                        else:
                            try:
                                raw = archive.read(info)
                            except Exception:
                                # CRC/truncated ZIP recovery through py7zr.
                                with py7zr.SevenZipFile(io.BytesIO(content), mode="r") as fallback:
                                    fallback.extractall(path=out)
                                break
                            target.parent.mkdir(parents=True, exist_ok=True)
                            target.write_bytes(raw)
            except zipfile.BadZipFile as first_error:
                try:
                    with py7zr.SevenZipFile(io.BytesIO(content), mode="r") as fallback:
                        fallback.extractall(path=out)
                except Exception:
                    raise ValueError(f"ZIP ochilmadi: {first_error}")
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
    parts = pathlib.PurePosixPath(name.replace("\\", "/")).parts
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
    files, _, ignored = _read_texts(out, names, max_chars)
    return _trim(json.dumps({"folder": str(out), "files": files, "ignored": ignored}, ensure_ascii=False, indent=2))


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
                try:
                    status_number = int(status_value)
                except (TypeError, ValueError):
                    status_number = meta["status"]
                already_reviewed = status_number in (2, 3) or (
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


def _notion_page_id(notion_url: str) -> str:
    slug = urlparse(notion_url).path.rstrip("/").split("/")[-1]
    match = re.search(r"([0-9a-fA-F]{32})$", slug)
    if not match:
        raise ValueError("Notion URL oxirida 32 belgili page ID topilmadi.")
    raw = match.group(1).lower()
    return f"{raw[:8]}-{raw[8:12]}-{raw[12:16]}-{raw[16:20]}-{raw[20:]}"


def _notion_unwrap(entry):
    current = entry
    for _ in range(8):
        if isinstance(current, dict) and isinstance(current.get("value"), dict) and not any(k in current for k in ("properties", "content", "type")):
            current = current["value"]
        else:
            break
    return current if isinstance(current, dict) else {}


def _notion_rich_text(value) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        if value and isinstance(value[0], str):
            return value[0]
        return "".join(_notion_rich_text(x) for x in value)
    if isinstance(value, dict):
        text_value = value.get("plain_text") or (value.get("text") or {}).get("content") or value.get("content") or ""
        annotations = value.get("annotations") or {}
        if annotations.get("bold"):
            text_value = f"**{text_value}**"
        if annotations.get("italic"):
            text_value = f"*{text_value}*"
        if annotations.get("code"):
            text_value = f"<code>{text_value}</code>"
        href = value.get("href") or (value.get("text") or {}).get("link", {}).get("url")
        if href:
            text_value = f"[{text_value}]({href})"
        return str(text_value)
    return ""


def _notion_block_text(block: dict) -> str:
    props = block.get("properties") or {}
    kind = block.get("type") or "block"
    value = _notion_rich_text(props.get("title") or props.get("rich_text") or props.get("caption"))
    if not value:
        typed = block.get(kind) or {}
        value = _notion_rich_text(typed.get("rich_text") or typed.get("title") or typed.get("caption"))
    return re.sub(r"\s+", " ", value).strip()


@mcp.tool(annotations=_RO)
async def fetch_notion_page(notion_url: str, max_chars: int = 30000, format: str = "markdown_tree", offset: int = 0) -> str:
    """Public Notion sahifasini chunk pagination va recursive child hydration bilan o'qiydi."""
    parsed = urlparse(notion_url)
    host = (parsed.hostname or "").lower()
    allowed = host == "app.notion.com" or host == "notion.so" or host.endswith(".notion.so") or host == "notion.site" or host.endswith(".notion.site")
    if parsed.scheme != "https" or not allowed or parsed.username or parsed.password or parsed.port not in (None, 443):
        raise ValueError("Faqat HTTPS Notion public URL'lari qabul qilinadi.")
    if format not in ("markdown_tree", "json"):
        raise ValueError("format faqat markdown_tree yoki json bo'lishi mumkin.")
    max_chars, offset = max(1000, min(int(max_chars), 500000)), max(0, int(offset))
    page_id = _notion_page_id(notion_url)
    headers = {"User-Agent": "Mozilla/5.0 Chrome/131.0.0.0 Safari/537.36", "Referer": notion_url,
               "Origin": "https://www.notion.so", "Content-Type": "application/json"}
    blocks = {}
    async with httpx.AsyncClient(timeout=httpx.Timeout(35, connect=10), headers=headers) as client:
        cursor, chunk_number, seen = {"stack": []}, 0, set()
        while True:
            payload = {"pageId": page_id, "limit": 100, "chunkNumber": chunk_number, "cursor": cursor, "verticalColumns": False}
            response = None
            for endpoint in ("loadPageChunk", "loadCachedPageChunkV2", "loadCachedPageChunk"):
                try:
                    candidate = await client.post(f"https://www.notion.so/api/v3/{endpoint}", json=payload)
                    if candidate.status_code == 200:
                        response = candidate
                        break
                except httpx.HTTPError:
                    pass
            if response is None:
                raise RuntimeError("Notion public API chunk yuklashda xato.")
            data = response.json()
            for block_id, entry in ((data.get("recordMap") or {}).get("block") or {}).items():
                blocks[block_id] = _notion_unwrap(entry)
            more = bool(data.get("hasMore") or data.get("has_more"))
            next_cursor = data.get("cursor") or data.get("nextCursor") or {}
            if not more and not (isinstance(next_cursor, dict) and next_cursor.get("stack")):
                break
            marker = json.dumps(next_cursor, sort_keys=True)
            if marker in seen:
                break
            seen.add(marker)
            cursor, chunk_number = next_cursor, chunk_number + 1
            if chunk_number > 500:
                raise RuntimeError("Notion pagination xavfsizlik limiti tugadi.")

        pending = []
        for block in blocks.values():
            pending.extend((child_id, 1) for child_id in (block.get("content") or []) if isinstance(child_id, str))
        visited = set()
        while pending:
            batch_depth = {}
            for child_id, depth in pending:
                if depth <= 12 and child_id not in visited and child_id not in blocks:
                    batch_depth.setdefault(child_id, depth)
                if len(batch_depth) >= 100:
                    break
            pending = []
            batch = list(batch_depth)
            if not batch:
                break
            visited.update(batch)
            child_response = await client.post("https://www.notion.so/api/v3/syncRecordValues",
                json={"requests": [{"id": x, "table": "block", "version": -1} for x in batch]})
            if child_response.status_code != 200:
                child_response = await client.post("https://www.notion.so/api/v3/getRecordValues",
                    json={"requests": [{"id": x, "table": "block"} for x in batch]})
            if child_response.status_code != 200:
                continue
            child_data = child_response.json()
            child_map = (child_data.get("recordMap") or {}).get("block") or {}
            if not child_map:
                for index, entry in enumerate(child_data.get("results") or []):
                    if index < len(batch):
                        child_map[batch[index]] = entry
            for child_id, entry in child_map.items():
                block = _notion_unwrap(entry)
                blocks[child_id] = block
                pending.extend((nested_id, batch_depth.get(child_id, 12) + 1)
                               for nested_id in (block.get("content") or [])
                               if isinstance(nested_id, str) and nested_id not in visited and nested_id not in blocks)

    root = blocks.get(page_id) or {}
    root_ids = root.get("content") or [x for x in blocks if x != page_id]
    rendered = set()
    def build(block_id, depth=0):
        if depth > 12 or block_id in rendered:
            return {"id": block_id, "type": "cycle_or_depth_limit", "text": "", "children": []}
        rendered.add(block_id)
        block = blocks.get(block_id) or {}
        children = block.get("content") or []
        return {"id": block_id, "type": block.get("type") or "block", "text": _notion_block_text(block),
                "children": [build(x, depth + 1) for x in children if isinstance(x, str)] if isinstance(children, list) else []}
    tree = [build(x) for x in root_ids if isinstance(x, str)]
    lines = []
    def emit(nodes, depth=0):
        for node in nodes:
            kind, value = node["type"], node["text"]
            indent = "  " * depth
            if "toggle" in kind:
                line = f"{indent}▸ {value}"
            elif kind in ("bulleted_list", "bulleted_list_item"):
                line = f"{indent}- {value}"
            elif kind in ("numbered_list", "numbered_list_item"):
                line = f"{indent}1. {value}"
            elif kind == "code":
                language_value = (blocks.get(node["id"], {}).get("properties") or {}).get("language", "text")
                language = _notion_rich_text(language_value) or "text"
                line = indent + "```" + language + "\n" + indent + value + "\n" + indent + "```"
            else:
                line = f"{indent}{value}" if value else ""
            if line:
                lines.append(line)
            emit(node["children"], depth + 1)
    emit(tree)
    content = "\n".join(lines).strip()
    total = len(content)
    returned = content[offset:offset + max_chars]
    next_offset = offset + len(returned) if offset + len(returned) < total else None
    result = {"success": True, "method": "notion_public_api_recursive", "url": notion_url,
              "format": format, "content": returned, "total_chars": total, "returned_chars": len(returned),
              "next_offset": next_offset, "truncated": next_offset is not None}
    if format == "json":
        result["tree"] = tree
    return json.dumps(result, ensure_ascii=False, indent=2)


@mcp.tool(annotations=_RO)
async def find_in_notion_page(notion_url: str, query: str, context_chars: int = 800) -> str:
    """Notion sahifasini to'liq yuklab, mos bo'limlarni qidiradi."""
    payload = json.loads(await fetch_notion_page(notion_url, max_chars=500000, format="markdown_tree"))
    content = payload.get("content") or ""
    context_chars = max(100, min(int(context_chars), 5000))
    matches = []
    for match in re.finditer(re.escape(query), content, flags=re.IGNORECASE):
        a, b = max(0, match.start() - context_chars), min(len(content), match.end() + context_chars)
        matches.append({"offset": match.start(), "context": content[a:b]})
    return json.dumps({"success": True, "query": query, "matches": matches}, ensure_ascii=False, indent=2)
