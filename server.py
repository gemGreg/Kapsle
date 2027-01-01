from __future__ import annotations

import argparse
import base64
import hashlib
import hmac
import io
import json
import math
import os
import secrets
import sqlite3
import sys
import threading
import time
import urllib.error
import urllib.request
import uuid
import zipfile
import zlib
from collections.abc import Iterator
from contextlib import asynccontextmanager, contextmanager
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from fastapi import Depends, FastAPI, File, Form, HTTPException, Query, Request, Response, UploadFile
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from google.auth.transport import Request as GoogleAuthRequest
from google.auth.transport import Response as GoogleAuthResponse
from google.oauth2 import id_token as google_id_token
from pydantic import BaseModel

BASE_DIR = Path(__file__).resolve().parent


def _load_dotenv(env_path: Path) -> None:
    if not env_path.is_file():
        return
    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = value


_load_dotenv(BASE_DIR / ".env")

DATA_DIR = Path(os.environ.get("KAPSLE_DATA_DIR", BASE_DIR / "data")).resolve()
MEDIA_DIR = (DATA_DIR / "media").resolve()
BACKUP_DIR = Path(os.environ.get("KAPSLE_BACKUP_DIR", DATA_DIR / "backups")).resolve()
DB_PATH = (DATA_DIR / "kapsle.db").resolve()
SESSION_SECRET_PATH = (DATA_DIR / ".session_secret").resolve()
INDEX_HTML_PATH = (BASE_DIR / "kapsle.html").resolve()


def _parse_email_access_config(allowed_raw: str, admins_raw: str) -> dict[str, str]:
    """Parsuje konfigurację emaili z rolami (`email:admin` / `email:user` + opcjonalne ADMIN_EMAILS)."""
    roles: dict[str, str] = {}
    for raw_item in allowed_raw.split(","):
        entry = raw_item.strip()
        if not entry:
            continue
        if ":" in entry:
            email_part, role_part = entry.split(":", 1)
            email = email_part.strip().lower()
            role = role_part.strip().lower()
            if role not in ("admin", "user"):
                print(
                    f"[kapsle] Ostrzeżenie: nieznana rola '{role}' dla '{email}', ustawiono 'user'.",
                    file=sys.stderr,
                )
                role = "user"
        else:
            email = entry.lower()
            role = "user"
        if email and roles.get(email) != "admin":
            roles[email] = role

    for raw_admin in admins_raw.split(","):
        admin_email = raw_admin.strip().lower()
        if admin_email:
            roles[admin_email] = "admin"

    return roles


GOOGLE_CLIENT_ID = os.environ.get("GOOGLE_CLIENT_ID", "").strip()
USER_ROLES: dict[str, str] = _parse_email_access_config(
    os.environ.get("ALLOWED_EMAILS", ""),
    os.environ.get("ADMIN_EMAILS", ""),
)
ALLOWED_EMAILS: set[str] = set(USER_ROLES.keys())
ADMIN_EMAILS: set[str] = {email for email, role in USER_ROLES.items() if role == "admin"}
SESSION_COOKIE_NAME = "kapsle_session"
SESSION_TTL_SECONDS = int(os.environ.get("SESSION_TTL_SECONDS", str(30 * 24 * 3600)))

def _parse_backup_keep(raw: str, default: int = 5) -> int:
    try:
        value = int((raw or "").strip() or str(default))
        return max(1, value)
    except ValueError:
        return default


def _parse_backup_time(raw: str) -> tuple[int, int]:
    text = (raw or "").strip() or "03:00"
    if ":" in text:
        parts = text.split(":", 1)
        try:
            hour = int(parts[0])
            minute = int(parts[1])
            if 0 <= hour <= 23 and 0 <= minute <= 59:
                return hour, minute
        except ValueError:
            pass
    print(f"[kapsle] Ostrzeżenie: nieprawidłowy BACKUP_TIME '{raw}', ustawiono 03:00.", file=sys.stderr)
    return 3, 0


BACKUP_ENABLED = os.environ.get("BACKUP_ENABLED", "1").strip().lower() not in ("0", "false", "no", "off")
BACKUP_HOUR, BACKUP_MINUTE = _parse_backup_time(os.environ.get("BACKUP_TIME", "03:00"))
BACKUP_KEEP = _parse_backup_keep(os.environ.get("BACKUP_KEEP", "5"), default=5)

_db_lock = threading.RLock()
_backup_run_lock = threading.Lock()
_backup_stop_event = threading.Event()
_backup_thread: threading.Thread | None = None


def _ensure_dirs_and_secret() -> bytes:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    MEDIA_DIR.mkdir(parents=True, exist_ok=True)

    env_secret = os.environ.get("SESSION_SECRET", "").strip()
    if env_secret:
        return env_secret.encode("utf-8")

    if SESSION_SECRET_PATH.is_file():
        stored = SESSION_SECRET_PATH.read_text(encoding="utf-8").strip()
        if stored:
            return stored.encode("utf-8")

    generated = secrets.token_hex(32)
    SESSION_SECRET_PATH.write_text(generated, encoding="utf-8")
    try:
        os.chmod(SESSION_SECRET_PATH, 0o600)
    except OSError:
        pass
    return generated.encode("utf-8")


SESSION_SECRET = _ensure_dirs_and_secret()


class _UrllibGoogleResponse(GoogleAuthResponse):
    def __init__(self, status: int, headers: dict[str, str], data: bytes) -> None:
        self._status = status
        self._headers = {k.lower(): v for k, v in headers.items()}
        self._data = data

    @property
    def status(self) -> int:
        return self._status

    @property
    def headers(self) -> dict[str, str]:
        return self._headers

    @property
    def data(self) -> bytes:
        return self._data


class _UrllibGoogleRequest(GoogleAuthRequest):
    """Transport kompatybilny z google-auth bez wymagania opcjonalnego pakietu requests."""

    def __call__(
        self,
        url: str,
        method: str = "GET",
        body: bytes | None = None,
        headers: dict[str, str] | None = None,
        timeout: float | None = None,
        **kwargs: Any,
    ) -> _UrllibGoogleResponse:
        req = urllib.request.Request(url, data=body, headers=headers or {}, method=method)
        effective_timeout = timeout if timeout is not None else 15
        try:
            with urllib.request.urlopen(req, timeout=effective_timeout) as resp:
                return _UrllibGoogleResponse(resp.status, dict(resp.headers.items()), resp.read())
        except urllib.error.HTTPError as err:
            return _UrllibGoogleResponse(err.code, dict(err.headers.items()), err.read())


def _get_google_request() -> GoogleAuthRequest:
    try:
        from google.auth.transport import requests as google_requests  # type: ignore

        return google_requests.Request()
    except Exception:
        return _UrllibGoogleRequest()


@contextmanager
def get_db():
    conn = sqlite3.connect(DB_PATH, timeout=30.0, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_db() -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    MEDIA_DIR.mkdir(parents=True, exist_ok=True)
    with _db_lock, get_db() as conn:
        conn.execute("PRAGMA journal_mode = WAL")
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS users (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                email TEXT NOT NULL UNIQUE,
                name TEXT NOT NULL DEFAULT '',
                picture TEXT NOT NULL DEFAULT '',
                created_at INTEGER NOT NULL,
                last_login_at INTEGER NOT NULL
            );

            CREATE TABLE IF NOT EXISTS boxes (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                name TEXT NOT NULL,
                created_at INTEGER NOT NULL,
                updated_at INTEGER NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_boxes_user_name ON boxes(user_id, name);

            CREATE TABLE IF NOT EXISTS source_images (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                name TEXT NOT NULL,
                mime_type TEXT NOT NULL,
                size INTEGER NOT NULL,
                file_path TEXT NOT NULL,
                created_at INTEGER NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_source_images_user ON source_images(user_id);

            CREATE TABLE IF NOT EXISTS caps (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                image_path TEXT,
                image_mime TEXT,
                adjusted_image_path TEXT,
                adjusted_image_mime TEXT,
                brightness INTEGER NOT NULL DEFAULT 0,
                contrast INTEGER NOT NULL DEFAULT 0,
                saturation INTEGER NOT NULL DEFAULT 0,
                temperature INTEGER NOT NULL DEFAULT 0,
                shadows INTEGER NOT NULL DEFAULT 0,
                highlights INTEGER NOT NULL DEFAULT 0,
                colors_json TEXT NOT NULL DEFAULT '[]',
                tags_json TEXT NOT NULL DEFAULT '[]',
                ocr_text TEXT NOT NULL DEFAULT '',
                notes TEXT NOT NULL DEFAULT '',
                source_image_path TEXT NOT NULL DEFAULT '',
                source_image_id INTEGER REFERENCES source_images(id) ON DELETE SET NULL,
                box_id INTEGER REFERENCES boxes(id) ON DELETE SET NULL,
                box_tab TEXT NOT NULL DEFAULT '1',
                created_at INTEGER NOT NULL,
                updated_at INTEGER NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_caps_user ON caps(user_id);
            CREATE INDEX IF NOT EXISTS idx_caps_user_box ON caps(user_id, box_id);

            CREATE TABLE IF NOT EXISTS user_preferences (
                user_id INTEGER PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
                prefs_json TEXT NOT NULL DEFAULT '{}',
                updated_at INTEGER NOT NULL
            );

            CREATE TABLE IF NOT EXISTS queue_items (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                name TEXT NOT NULL,
                mime_type TEXT NOT NULL,
                size INTEGER NOT NULL,
                file_path TEXT NOT NULL,
                thumb_path TEXT,
                thumb_mime TEXT,
                status TEXT NOT NULL DEFAULT 'pending',
                circles_json TEXT,
                processed_circles_json TEXT NOT NULL DEFAULT '[]',
                saved_cap_ids_json TEXT NOT NULL DEFAULT '[]',
                source_image_id INTEGER REFERENCES source_images(id) ON DELETE SET NULL,
                created_at INTEGER NOT NULL,
                updated_at INTEGER NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_queue_items_user ON queue_items(user_id, id);
            """
        )
        queue_cols = {
            r["name"]
            for r in conn.execute("PRAGMA table_info(queue_items)").fetchall()
        }
        if "thumb_path" not in queue_cols:
            conn.execute("ALTER TABLE queue_items ADD COLUMN thumb_path TEXT")
        if "thumb_mime" not in queue_cols:
            conn.execute("ALTER TABLE queue_items ADD COLUMN thumb_mime TEXT")

        cap_cols = {
            r["name"]
            for r in conn.execute("PRAGMA table_info(caps)").fetchall()
        }
        if "box_tab" not in cap_cols:
            conn.execute("ALTER TABLE caps ADD COLUMN box_tab TEXT NOT NULL DEFAULT '1'")
        if "adjusted_image_path" not in cap_cols:
            conn.execute("ALTER TABLE caps ADD COLUMN adjusted_image_path TEXT")
        if "adjusted_image_mime" not in cap_cols:
            conn.execute("ALTER TABLE caps ADD COLUMN adjusted_image_mime TEXT")
        if "brightness" not in cap_cols:
            conn.execute("ALTER TABLE caps ADD COLUMN brightness INTEGER NOT NULL DEFAULT 0")
        if "contrast" not in cap_cols:
            conn.execute("ALTER TABLE caps ADD COLUMN contrast INTEGER NOT NULL DEFAULT 0")
        if "saturation" not in cap_cols:
            conn.execute("ALTER TABLE caps ADD COLUMN saturation INTEGER NOT NULL DEFAULT 0")
        if "temperature" not in cap_cols:
            conn.execute("ALTER TABLE caps ADD COLUMN temperature INTEGER NOT NULL DEFAULT 0")
        if "shadows" not in cap_cols:
            conn.execute("ALTER TABLE caps ADD COLUMN shadows INTEGER NOT NULL DEFAULT 0")
        if "highlights" not in cap_cols:
            conn.execute("ALTER TABLE caps ADD COLUMN highlights INTEGER NOT NULL DEFAULT 0")
        conn.execute("UPDATE caps SET box_tab = '1' WHERE box_tab IS NULL OR TRIM(box_tab) = ''")


def _now_ms() -> int:
    return int(time.time() * 1000)


def _b64url_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _b64url_decode(val: str) -> bytes:
    padding = "=" * (-len(val) % 4)
    return base64.urlsafe_b64decode(val + padding)


def _create_session_token(user_id: int) -> str:
    payload = {"uid": user_id, "exp": int(time.time()) + SESSION_TTL_SECONDS}
    payload_b64 = _b64url_encode(json.dumps(payload, separators=(",", ":")).encode("utf-8"))
    sig = hmac.new(SESSION_SECRET, payload_b64.encode("ascii"), hashlib.sha256).digest()
    return f"{payload_b64}.{_b64url_encode(sig)}"


def _verify_session_token(token: str) -> int | None:
    if not token or "." not in token:
        return None
    try:
        payload_b64, sig_b64 = token.split(".", 1)
        expected_sig = hmac.new(SESSION_SECRET, payload_b64.encode("ascii"), hashlib.sha256).digest()
        provided_sig = _b64url_decode(sig_b64)
        if not hmac.compare_digest(expected_sig, provided_sig):
            return None
        payload = json.loads(_b64url_decode(payload_b64).decode("utf-8"))
        if int(payload.get("exp", 0)) < int(time.time()):
            return None
        uid = payload.get("uid")
        return int(uid) if uid is not None else None
    except Exception:
        return None


def _is_https_request(request: Request) -> bool:
    proto = request.headers.get("x-forwarded-proto", "").split(",")[0].strip().lower()
    return request.url.scheme == "https" or proto == "https"


IMAGE_EXTENSIONS = {
    "image/jpeg": ".jpg",
    "image/png": ".png",
    "image/webp": ".webp",
    "image/gif": ".gif",
    "image/bmp": ".bmp",
    "image/avif": ".avif",
    "image/heic": ".heic",
    "image/heif": ".heif",
}
# Typ dla plików, których nie rozpoznano jako obraz: przeglądarka je pobiera, zamiast otwierać jako stronę.
UNKNOWN_MIME = "application/octet-stream"


def _detect_image_mime(raw: bytes) -> str:
    """Rozpoznaje obraz po jego pierwszych bajtach; typ i nazwa podane przez nadawcę nic nie znaczą."""
    if raw[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if raw[:4] == b"\x89PNG":
        return "image/png"
    if raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
        return "image/webp"
    if raw[:4] == b"GIF8":
        return "image/gif"
    if raw[:2] == b"BM":
        return "image/bmp"
    if raw[4:8] == b"ftyp":
        brands = raw[8:40]
        if b"avif" in brands or b"avis" in brands:
            return "image/avif"
        if brands[:3] in (b"hei", b"hev"):
            return "image/heic"
        if brands[:4] in (b"mif1", b"msf1"):
            return "image/heif"
    return UNKNOWN_MIME


def _ext_from_mime(mime: str) -> str:
    return IMAGE_EXTENSIONS.get(mime, ".bin")


def _safe_media_path(rel_path: str) -> Path | None:
    if not rel_path:
        return None
    candidate = (MEDIA_DIR / rel_path).resolve()
    try:
        candidate.relative_to(MEDIA_DIR)
    except ValueError:
        return None
    return candidate


def remove_files_on_error() -> Iterator[list[str]]:
    """Zależność FastAPI: gdy żądanie się nie powiedzie, pliki wpisane na tę listę są usuwane.

    Po zapisie w bazie trzeba listę wyczyścić: błąd może przyjść jeszcze przy wysyłaniu odpowiedzi.
    """
    saved: list[str] = []
    try:
        yield saved
    except BaseException:
        for rel_path in saved:
            _delete_media_file(rel_path)
        raise


def _int_or_400(value: Any, field: str) -> int:
    try:
        return int(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise HTTPException(status_code=400, detail=f"Pole {field} nie jest liczbą: {str(value)[:40]!r}") from exc


def _read_zip_member(zf: zipfile.ZipFile, name: str) -> bytes:
    try:
        return zf.read(name)
    except (zipfile.BadZipFile, zlib.error, EOFError, NotImplementedError, RuntimeError) as exc:
        raise HTTPException(status_code=400, detail=f"Nie można odczytać pliku {name[:80]!r} z archiwum ZIP.") from exc


def _save_media_bytes(user_id: int, subdir: str, raw: bytes, saved: list[str]) -> tuple[str, str]:
    detected_mime = _detect_image_mime(raw)
    ext = _ext_from_mime(detected_mime)
    rel_path = f"{user_id}/{subdir}/{uuid.uuid4().hex}{ext}"
    abs_path = (MEDIA_DIR / rel_path).resolve()
    abs_path.relative_to(MEDIA_DIR)
    abs_path.parent.mkdir(parents=True, exist_ok=True)
    saved.append(rel_path)
    abs_path.write_bytes(raw)
    return rel_path, detected_mime


def _save_uploaded_image(user_id: int, subdir: str, raw: bytes, saved: list[str]) -> tuple[str, str]:
    if _detect_image_mime(raw) == UNKNOWN_MIME:
        raise HTTPException(
            status_code=400,
            detail="Plik nie jest obrazem w znanym formacie (JPEG, PNG, WebP, GIF, BMP, AVIF, HEIC).",
        )
    return _save_media_bytes(user_id, subdir, raw, saved)


def _delete_media_file(rel_path: str | None) -> None:
    if not rel_path:
        return
    abs_path = _safe_media_path(rel_path)
    if abs_path and abs_path.is_file():
        try:
            abs_path.unlink()
        except OSError:
            pass


def _normalize_str_list(raw: Any) -> list[str]:
    if isinstance(raw, str):
        items = raw.replace("/", ",").split(",")
    elif isinstance(raw, list):
        items = [str(x) for x in raw]
    else:
        return []
    seen: list[str] = []
    seen_set: set[str] = set()
    for item in items:
        clean = item.strip().lower()
        if clean and clean not in seen_set:
            seen_set.add(clean)
            seen.append(clean)
    return seen


def _normalize_box_tab(raw: Any) -> str:
    clean = str(raw or "").strip()
    return clean if clean else "1"


def _clamp_adjustment(value: int | float | None) -> int:
    try:
        numeric = int(round(float(value or 0)))
    except (TypeError, ValueError):
        return 0
    return max(-100, min(100, numeric))


def _serialize_cap(row: sqlite3.Row, image_url_prefix: str = "/api/media/caps") -> dict[str, Any]:
    row_keys = row.keys()
    brightness = _clamp_adjustment(row["brightness"] if "brightness" in row_keys else 0)
    contrast = _clamp_adjustment(row["contrast"] if "contrast" in row_keys else 0)
    saturation = _clamp_adjustment(row["saturation"] if "saturation" in row_keys else 0)
    temperature = _clamp_adjustment(row["temperature"] if "temperature" in row_keys else 0)
    shadows = _clamp_adjustment(row["shadows"] if "shadows" in row_keys else 0)
    highlights = _clamp_adjustment(row["highlights"] if "highlights" in row_keys else 0)
    has_adjusted = bool("adjusted_image_path" in row_keys and row["adjusted_image_path"])
    updated_at = row["updated_at"]
    return {
        "id": row["id"],
        "colors": json.loads(row["colors_json"] or "[]"),
        "tags": json.loads(row["tags_json"] or "[]"),
        "ocrText": row["ocr_text"] or "",
        "notes": row["notes"] or "",
        "sourceImagePath": row["source_image_path"] or "",
        "sourceImageId": row["source_image_id"],
        "boxId": row["box_id"],
        "boxTab": _normalize_box_tab(row["box_tab"] if "box_tab" in row_keys else "1"),
        "brightness": brightness,
        "contrast": contrast,
        "saturation": saturation,
        "temperature": temperature,
        "shadows": shadows,
        "highlights": highlights,
        "hasAdjustedImage": has_adjusted,
        "createdAt": row["created_at"],
        "updatedAt": updated_at,
        "imageUrl": f"{image_url_prefix}/{row['id']}?v={updated_at}" if row["image_path"] else None,
        "originalImageUrl": f"{image_url_prefix}/{row['id']}?original=1" if row["image_path"] else None,
    }


def _serialize_box(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": row["id"],
        "name": row["name"],
        "createdAt": row["created_at"],
        "updatedAt": row["updated_at"],
    }


def _serialize_source_image(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": row["id"],
        "name": row["name"],
        "mimeType": row["mime_type"],
        "size": row["size"],
        "createdAt": row["created_at"],
        "url": f"/api/media/sources/{row['id']}",
    }


def _serialize_queue_item(row: sqlite3.Row, image_url_prefix: str = "/api/media/queue") -> dict[str, Any]:
    circles = json.loads(row["circles_json"]) if row["circles_json"] is not None else None
    processed_circles = json.loads(row["processed_circles_json"] or "[]")
    saved_cap_ids = json.loads(row["saved_cap_ids_json"] or "[]")
    has_thumb = "thumb_path" in row.keys() and bool(row["thumb_path"])
    return {
        "id": int(row["id"]),
        "name": row["name"] or "",
        "mimeType": row["mime_type"] or "image/jpeg",
        "size": int(row["size"] or 0),
        "status": "processed" if row["status"] == "processed" else "pending",
        "circles": circles,
        "processedCircles": processed_circles if isinstance(processed_circles, list) else [],
        "savedCapIds": saved_cap_ids if isinstance(saved_cap_ids, list) else [],
        "sourceImageId": row["source_image_id"],
        "createdAt": row["created_at"],
        "updatedAt": row["updated_at"],
        "url": f"{image_url_prefix}/{row['id']}",
        "thumbUrl": f"{image_url_prefix}/{row['id']}/thumb" if has_thumb else None,
    }


def _build_user_payload(user_id: int, email: str, name: str | None, picture: str | None) -> dict[str, Any]:
    clean_email = email.strip().lower()
    role = USER_ROLES.get(clean_email, "user")
    return {
        "id": int(user_id),
        "email": clean_email,
        "name": (name or clean_email).strip(),
        "picture": (picture or "").strip(),
        "role": role,
        "isAdmin": role == "admin",
    }


def _resolve_session_user(request: Request) -> dict[str, Any] | None:
    token = request.cookies.get(SESSION_COOKIE_NAME)
    if not token:
        return None
    user_id = _verify_session_token(token)
    if user_id is None:
        return None
    with get_db() as conn:
        row = conn.execute(
            "SELECT id, email, name, picture FROM users WHERE id = ?",
            (user_id,),
        ).fetchone()
    if not row:
        return None
    email = str(row["email"]).strip().lower()
    if not ALLOWED_EMAILS or email not in ALLOWED_EMAILS:
        return None
    return _build_user_payload(row["id"], email, row["name"], row["picture"])


def require_user(request: Request) -> dict[str, Any]:
    user = _resolve_session_user(request)
    if not user:
        raise HTTPException(status_code=401, detail="Wymagane logowanie kontem Google.")
    return user


def require_admin(user: dict[str, Any] = Depends(require_user)) -> dict[str, Any]:
    if not user.get("isAdmin"):
        raise HTTPException(status_code=403, detail="Brak uprawnień administratora.")
    return user


def _next_backup_datetime(now: datetime, hour: int, minute: int) -> datetime:
    target = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if target <= now:
        target += timedelta(days=1)
    return target


def _list_backup_files(backup_dir: Path) -> list[Path]:
    if not backup_dir.is_dir():
        return []
    files = [
        p
        for p in backup_dir.glob("kapsle-backup-*.zip")
        if p.is_file() and not p.name.startswith(".")
    ]
    files.sort(key=lambda p: (p.name, p.stat().st_mtime), reverse=True)
    return files


def _prune_old_backups(backup_dir: Path, keep_count: int) -> list[Path]:
    keep = max(1, keep_count)
    files = _list_backup_files(backup_dir)
    for stale in files[keep:]:
        try:
            stale.unlink()
        except OSError as exc:
            print(f"[kapsle] Nie udało się usunąć starej kopii {stale}: {exc}", file=sys.stderr)
    return files[:keep]


def create_backup_zip(now_dt: datetime | None = None) -> Path:
    """Tworzy spójną kopię zapasową SQLite (kapsle.db) i plików media/ w archiwum ZIP z rotacją."""
    dt = now_dt or datetime.now()
    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    MEDIA_DIR.mkdir(parents=True, exist_ok=True)

    stamp = dt.strftime("%Y-%m-%d_%H-%M-%S")
    final_zip_path = BACKUP_DIR / f"kapsle-backup-{stamp}.zip"
    if final_zip_path.exists():
        final_zip_path = BACKUP_DIR / f"kapsle-backup-{stamp}_{uuid.uuid4().hex[:6]}.zip"

    tmp_db_path = BACKUP_DIR / f".tmp-{uuid.uuid4().hex}.db"
    tmp_zip_path = BACKUP_DIR / f".tmp-{uuid.uuid4().hex}.zip"

    with _backup_run_lock:
        try:
            with _db_lock, get_db() as src_conn:
                dst_conn = sqlite3.connect(tmp_db_path)
                try:
                    src_conn.backup(dst_conn)
                finally:
                    dst_conn.close()

                stats = {
                    "usersCount": int(src_conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]),
                    "capsCount": int(src_conn.execute("SELECT COUNT(*) FROM caps").fetchone()[0]),
                    "boxesCount": int(src_conn.execute("SELECT COUNT(*) FROM boxes").fetchone()[0]),
                    "sourceImagesCount": int(src_conn.execute("SELECT COUNT(*) FROM source_images").fetchone()[0]),
                    "queueItemsCount": int(src_conn.execute("SELECT COUNT(*) FROM queue_items").fetchone()[0]),
                    "queueThumbsCount": int(
                        src_conn.execute(
                            "SELECT COUNT(*) FROM queue_items WHERE thumb_path IS NOT NULL AND thumb_path != ''"
                        ).fetchone()[0]
                    ),
                    "userPreferencesCount": int(src_conn.execute("SELECT COUNT(*) FROM user_preferences").fetchone()[0]),
                }

            media_files = sorted(
                (
                    p
                    for p in MEDIA_DIR.rglob("*")
                    if p.is_file() and not p.is_symlink() and not p.resolve().is_relative_to(BACKUP_DIR)
                ),
                key=lambda p: p.relative_to(MEDIA_DIR).as_posix(),
            )

            media_count = 0
            with zipfile.ZipFile(tmp_zip_path, mode="w", compression=zipfile.ZIP_DEFLATED) as zf:
                zf.write(tmp_db_path, arcname="kapsle.db")
                for media_path in media_files:
                    arcname = f"media/{media_path.relative_to(MEDIA_DIR).as_posix()}"
                    try:
                        zf.write(media_path, arcname=arcname, compress_type=zipfile.ZIP_STORED)
                        media_count += 1
                    except FileNotFoundError:
                        continue

                manifest = {
                    "version": 1,
                    "createdAt": dt.isoformat(timespec="seconds"),
                    "backupDir": str(BACKUP_DIR),
                    "mediaFilesCount": media_count,
                    **stats,
                }
                zf.writestr("backup-info.json", json.dumps(manifest, ensure_ascii=False, indent=2))

            tmp_zip_path.replace(final_zip_path)
        finally:
            for temp_file in (tmp_db_path, tmp_zip_path):
                try:
                    if temp_file.exists():
                        temp_file.unlink()
                except OSError:
                    pass

        _prune_old_backups(BACKUP_DIR, BACKUP_KEEP)
        return final_zip_path


def _backup_scheduler_loop() -> None:
    next_run = _next_backup_datetime(datetime.now(), BACKUP_HOUR, BACKUP_MINUTE)
    print(
        f"[kapsle] Harmonogram kopii zapasowych włączony: codziennie o "
        f"{BACKUP_HOUR:02d}:{BACKUP_MINUTE:02d}, maks. {BACKUP_KEEP} kopii w {BACKUP_DIR}",
        file=sys.stderr,
    )
    while not _backup_stop_event.is_set():
        now = datetime.now()
        remaining = (next_run - now).total_seconds()
        if remaining <= 0:
            try:
                backup_path = create_backup_zip(now)
                print(f"[kapsle] Utworzono nocną kopię zapasową: {backup_path}", file=sys.stderr)
            except Exception as exc:
                print(f"[kapsle] Błąd podczas tworzenia kopii zapasowej: {exc}", file=sys.stderr)
            next_run = _next_backup_datetime(datetime.now(), BACKUP_HOUR, BACKUP_MINUTE)
            continue
        _backup_stop_event.wait(timeout=min(remaining, 60.0))


def _start_backup_scheduler() -> None:
    global _backup_thread
    if not BACKUP_ENABLED:
        return
    if _backup_thread and _backup_thread.is_alive():
        return
    _backup_stop_event.clear()
    _backup_thread = threading.Thread(
        target=_backup_scheduler_loop,
        name="kapsle-nightly-backup",
        daemon=True,
    )
    _backup_thread.start()


def _stop_backup_scheduler() -> None:
    _backup_stop_event.set()
    if _backup_thread and _backup_thread.is_alive():
        _backup_thread.join(timeout=3.0)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    init_db()
    _start_backup_scheduler()
    try:
        yield
    finally:
        _stop_backup_scheduler()


app = FastAPI(
    title="Katalog i Analizator Kapsli",
    lifespan=lifespan,
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
)


class GoogleLoginPayload(BaseModel):
    credential: str


class BoxPayload(BaseModel):
    name: str


class CapUpdatePayload(BaseModel):
    colors: list[str] | None = None
    tags: list[str] | None = None
    ocrText: str | None = None
    notes: str | None = None
    sourceImagePath: str | None = None
    sourceImageId: int | None = None
    boxId: int | None = None
    boxTab: str | None = None


class BulkUpdateCapsPayload(BaseModel):
    ids: list[int]
    op: str
    values: list[str] | None = None
    boxId: int | None = None
    boxTab: str | None = None


class BulkDeleteCapsPayload(BaseModel):
    ids: list[int]


class BulkPutCapItem(BaseModel):
    id: int
    colors: list[str] = []
    tags: list[str] = []
    ocrText: str = ""
    notes: str = ""
    sourceImagePath: str = ""
    sourceImageId: int | None = None
    boxId: int | None = None
    boxTab: str | None = None


class BulkPutCapsPayload(BaseModel):
    caps: list[BulkPutCapItem]


ALLOWED_UI_HEIGHT_KEYS = {
    "mainTagCloudHeight",
    "boxesAssignedTagCloudHeight",
    "boxesUnassignedTagCloudHeight",
    "adminPreviewTagCloudHeight",
}
UI_HEIGHT_MIN_PX = 52
UI_HEIGHT_MAX_PX = 900


def _sanitize_ui_heights(raw: Any) -> dict[str, int]:
    if not isinstance(raw, dict):
        return {}
    cleaned: dict[str, int] = {}
    for key, val in raw.items():
        if key not in ALLOWED_UI_HEIGHT_KEYS or val is None or isinstance(val, bool):
            continue
        try:
            num = int(round(float(val)))
        except (TypeError, ValueError):
            continue
        cleaned[key] = max(UI_HEIGHT_MIN_PX, min(UI_HEIGHT_MAX_PX, num))
    return cleaned


def _load_user_preferences(conn: sqlite3.Connection, user_id: int) -> dict[str, Any]:
    row = conn.execute(
        "SELECT prefs_json FROM user_preferences WHERE user_id = ?",
        (user_id,),
    ).fetchone()
    if not row:
        return {"uiHeights": {}}
    try:
        parsed = json.loads(row["prefs_json"] or "{}")
    except Exception:
        parsed = {}
    if not isinstance(parsed, dict):
        parsed = {}
    return {"uiHeights": _sanitize_ui_heights(parsed.get("uiHeights"))}


class UserPreferencesPayload(BaseModel):
    uiHeights: dict[str, int | float | None] = {}


def _sanitize_queue_circles(raw: Any) -> list[dict[str, float]] | None:
    if raw is None:
        return None
    if not isinstance(raw, list):
        return []
    cleaned: list[dict[str, float]] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        try:
            x = float(item["x"])
            y = float(item["y"])
            r = float(item["r"])
            base_r = float(item.get("baseR", r))
        except (KeyError, TypeError, ValueError):
            continue
        if not all(math.isfinite(v) for v in (x, y, r, base_r)) or r <= 0:
            continue
        entry: dict[str, Any] = {
            "x": round(x, 2),
            "y": round(y, 2),
            "r": round(max(4.0, r), 2),
            "baseR": round(max(4.0, base_r), 2),
        }
        if item.get("capId") is not None:
            try:
                entry["capId"] = int(item["capId"])
            except (TypeError, ValueError):
                pass
        cleaned.append(entry)
    return cleaned


class QueueItemUpdatePayload(BaseModel):
    status: str | None = None
    circles: list[dict[str, Any]] | None = None
    processedCircles: list[dict[str, Any]] | None = None
    savedCapIds: list[int] | None = None
    sourceImageId: int | None = None


@app.get("/")
def serve_index() -> FileResponse:
    if not INDEX_HTML_PATH.is_file():
        raise HTTPException(status_code=404, detail="Brak pliku kapsle.html")
    return FileResponse(
        INDEX_HTML_PATH,
        media_type="text/html; charset=utf-8",
        headers={"Cache-Control": "no-cache"},
    )


@app.get("/api/auth/me")
def get_auth_status(request: Request) -> dict[str, Any]:
    user = _resolve_session_user(request)
    return {
        "authenticated": user is not None,
        "user": user,
        "googleClientId": GOOGLE_CLIENT_ID,
        "allowlistConfigured": len(ALLOWED_EMAILS) > 0,
    }


@app.post("/api/auth/google")
def login_with_google(payload: GoogleLoginPayload, request: Request, response: Response) -> dict[str, Any]:
    if not GOOGLE_CLIENT_ID:
        raise HTTPException(status_code=503, detail="Serwer nie ma skonfigurowanego GOOGLE_CLIENT_ID.")
    if not ALLOWED_EMAILS:
        raise HTTPException(status_code=403, detail="Lista dozwolonych adresów email (ALLOWED_EMAILS) jest pusta.")

    try:
        idinfo = google_id_token.verify_oauth2_token(
            payload.credential,
            _get_google_request(),
            GOOGLE_CLIENT_ID,
        )
    except Exception as exc:
        raise HTTPException(status_code=401, detail=f"Nieprawidłowy token Google: {exc}") from exc

    if idinfo.get("iss") not in ("accounts.google.com", "https://accounts.google.com"):
        raise HTTPException(status_code=401, detail="Nieprawidłowy wystawca tokenu Google.")
    if not idinfo.get("email_verified"):
        raise HTTPException(status_code=403, detail="Adres email konta Google nie jest zweryfikowany.")

    email = str(idinfo.get("email") or "").strip().lower()
    if not email or email not in ALLOWED_EMAILS:
        raise HTTPException(status_code=403, detail=f"Konto {email or '(brak email)'} nie ma dostępu do tej aplikacji.")

    name = str(idinfo.get("name") or email).strip()
    picture = str(idinfo.get("picture") or "").strip()
    now = _now_ms()

    with _db_lock, get_db() as conn:
        existing = conn.execute("SELECT id FROM users WHERE email = ?", (email,)).fetchone()
        if existing:
            user_id = int(existing["id"])
            conn.execute(
                "UPDATE users SET name = ?, picture = ?, last_login_at = ? WHERE id = ?",
                (name, picture, now, user_id),
            )
        else:
            cur = conn.execute(
                "INSERT INTO users (email, name, picture, created_at, last_login_at) VALUES (?, ?, ?, ?, ?)",
                (email, name, picture, now, now),
            )
            user_id = int(cur.lastrowid)

    session_token = _create_session_token(user_id)
    response.set_cookie(
        key=SESSION_COOKIE_NAME,
        value=session_token,
        max_age=SESSION_TTL_SECONDS,
        httponly=True,
        samesite="lax",
        secure=_is_https_request(request),
        path="/",
    )
    return {
        "authenticated": True,
        "user": _build_user_payload(user_id, email, name, picture),
    }


@app.post("/api/auth/logout")
def logout(response: Response) -> dict[str, Any]:
    response.delete_cookie(key=SESSION_COOKIE_NAME, path="/")
    return {"ok": True}


@app.get("/api/state")
def get_user_state(user: dict[str, Any] = Depends(require_user)) -> dict[str, Any]:
    uid = user["id"]
    with get_db() as conn:
        cap_rows = conn.execute("SELECT * FROM caps WHERE user_id = ? ORDER BY id ASC", (uid,)).fetchall()
        box_rows = conn.execute("SELECT * FROM boxes WHERE user_id = ? ORDER BY id ASC", (uid,)).fetchall()
        src_rows = conn.execute("SELECT * FROM source_images WHERE user_id = ? ORDER BY id ASC", (uid,)).fetchall()
        queue_rows = conn.execute("SELECT * FROM queue_items WHERE user_id = ? ORDER BY id ASC", (uid,)).fetchall()
        prefs = _load_user_preferences(conn, uid)

    return {
        "caps": [_serialize_cap(r) for r in cap_rows],
        "boxes": [_serialize_box(r) for r in box_rows],
        "sourceImages": [_serialize_source_image(r) for r in src_rows],
        "queueItems": [_serialize_queue_item(r) for r in queue_rows],
        "preferences": prefs,
    }


@app.get("/api/preferences")
def get_user_preferences(user: dict[str, Any] = Depends(require_user)) -> dict[str, Any]:
    with get_db() as conn:
        return _load_user_preferences(conn, user["id"])


@app.put("/api/preferences")
def update_user_preferences(
    payload: UserPreferencesPayload,
    user: dict[str, Any] = Depends(require_user),
) -> dict[str, Any]:
    uid = user["id"]
    now = _now_ms()
    with _db_lock, get_db() as conn:
        current = _load_user_preferences(conn, uid)
        heights = dict(current.get("uiHeights") or {})
        for key, raw_val in payload.uiHeights.items():
            if key not in ALLOWED_UI_HEIGHT_KEYS:
                continue
            if raw_val is None:
                heights.pop(key, None)
            else:
                heights[key] = max(UI_HEIGHT_MIN_PX, min(UI_HEIGHT_MAX_PX, int(round(raw_val))))
        updated_prefs = {"uiHeights": heights}
        conn.execute(
            """
            INSERT INTO user_preferences (user_id, prefs_json, updated_at)
            VALUES (?, ?, ?)
            ON CONFLICT(user_id) DO UPDATE SET
                prefs_json = excluded.prefs_json,
                updated_at = excluded.updated_at
            """,
            (uid, json.dumps(updated_prefs), now),
        )
    return updated_prefs


def _media_file_response(
    rel_path: str | None,
    mime_type: str | None,
    fallback_mime: str,
    not_found_detail: str,
    missing_file_detail: str,
) -> FileResponse:
    if not rel_path:
        raise HTTPException(status_code=404, detail=not_found_detail)
    abs_path = _safe_media_path(rel_path)
    if not abs_path or not abs_path.is_file():
        raise HTTPException(status_code=404, detail=missing_file_detail)
    media_type = mime_type or fallback_mime
    headers = {"Cache-Control": "private, max-age=86400", "X-Content-Type-Options": "nosniff"}
    if media_type not in IMAGE_EXTENSIONS:
        media_type = UNKNOWN_MIME
        headers["Content-Disposition"] = "attachment"
    return FileResponse(abs_path, media_type=media_type, headers=headers)


def _cap_image_file_response(row: sqlite3.Row | None, original: bool = False) -> FileResponse:
    if row and not original:
        row_keys = row.keys()
        adjusted_path = row["adjusted_image_path"] if "adjusted_image_path" in row_keys else None
        if adjusted_path:
            abs_adjusted = _safe_media_path(adjusted_path)
            if abs_adjusted and abs_adjusted.is_file():
                adjusted_mime = row["adjusted_image_mime"] if "adjusted_image_mime" in row_keys else None
                return _media_file_response(
                    adjusted_path,
                    adjusted_mime,
                    "image/webp",
                    "Nie znaleziono obrazu kapsla.",
                    "Plik obrazu kapsla nie istnieje.",
                )
    return _media_file_response(
        row["image_path"] if row else None,
        row["image_mime"] if row else None,
        "image/webp",
        "Nie znaleziono obrazu kapsla.",
        "Plik obrazu kapsla nie istnieje.",
    )


@app.get("/api/admin/users")
def list_users_for_admin_preview(admin: dict[str, Any] = Depends(require_admin)) -> dict[str, Any]:
    with get_db() as conn:
        rows = conn.execute(
            """
            SELECT u.id, u.email, u.name, u.last_login_at, COUNT(c.id) AS caps_count
            FROM users u
            LEFT JOIN caps c ON c.user_id = u.id
            GROUP BY u.id
            ORDER BY u.email ASC
            """
        ).fetchall()

    users_by_email: dict[str, dict[str, Any]] = {}
    for row in rows:
        email = str(row["email"]).strip().lower()
        role = USER_ROLES.get(email, "user")
        users_by_email[email] = {
            "id": int(row["id"]),
            "email": email,
            "name": row["name"] or email,
            "role": role,
            "isAdmin": role == "admin",
            "inAllowlist": email in ALLOWED_EMAILS,
            "hasLoggedIn": True,
            "capsCount": int(row["caps_count"] or 0),
            "lastLoginAt": row["last_login_at"],
        }

    for email in sorted(ALLOWED_EMAILS):
        if email not in users_by_email:
            role = USER_ROLES.get(email, "user")
            users_by_email[email] = {
                "id": None,
                "email": email,
                "name": email,
                "role": role,
                "isAdmin": role == "admin",
                "inAllowlist": True,
                "hasLoggedIn": False,
                "capsCount": 0,
                "lastLoginAt": None,
            }

    users_list = sorted(users_by_email.values(), key=lambda item: item["email"])
    return {"users": users_list}


@app.get("/api/admin/preview/state")
def get_admin_preview_state(
    email: str = Query(...),
    admin: dict[str, Any] = Depends(require_admin),
) -> dict[str, Any]:
    target_email = email.strip().lower()
    if not target_email:
        raise HTTPException(status_code=400, detail="Podaj adres email użytkownika.")

    with get_db() as conn:
        user_row = conn.execute(
            "SELECT id, email, name FROM users WHERE email = ?",
            (target_email,),
        ).fetchone()
        if not user_row:
            if target_email not in ALLOWED_EMAILS:
                raise HTTPException(status_code=404, detail="Nie znaleziono użytkownika.")
            role = USER_ROLES.get(target_email, "user")
            return {
                "user": {
                    "id": None,
                    "email": target_email,
                    "name": target_email,
                    "role": role,
                    "isAdmin": role == "admin",
                    "hasLoggedIn": False,
                },
                "caps": [],
                "boxes": [],
                "queueItems": [],
            }

        target_uid = int(user_row["id"])
        cap_rows = conn.execute(
            "SELECT * FROM caps WHERE user_id = ? ORDER BY id ASC",
            (target_uid,),
        ).fetchall()
        box_rows = conn.execute(
            "SELECT * FROM boxes WHERE user_id = ? ORDER BY id ASC",
            (target_uid,),
        ).fetchall()
        queue_rows = conn.execute(
            "SELECT * FROM queue_items WHERE user_id = ? ORDER BY created_at ASC, id ASC",
            (target_uid,),
        ).fetchall()

    role = USER_ROLES.get(target_email, "user")
    return {
        "user": {
            "id": target_uid,
            "email": target_email,
            "name": user_row["name"] or target_email,
            "role": role,
            "isAdmin": role == "admin",
            "hasLoggedIn": True,
        },
        "caps": [_serialize_cap(r, image_url_prefix="/api/admin/media/caps") for r in cap_rows],
        "boxes": [_serialize_box(r) for r in box_rows],
        "queueItems": [_serialize_queue_item(r, image_url_prefix="/api/admin/media/queue") for r in queue_rows],
    }


@app.get("/api/admin/media/caps/{cap_id}")
def get_admin_cap_image(
    cap_id: int,
    original: bool = Query(False),
    admin: dict[str, Any] = Depends(require_admin),
) -> FileResponse:
    with get_db() as conn:
        row = conn.execute(
            "SELECT image_path, image_mime, adjusted_image_path, adjusted_image_mime FROM caps WHERE id = ?",
            (cap_id,),
        ).fetchone()
    return _cap_image_file_response(row, original=original)


@app.get("/api/admin/media/queue/{item_id}/thumb")
def get_admin_queue_thumb(item_id: int, admin: dict[str, Any] = Depends(require_admin)) -> FileResponse:
    with get_db() as conn:
        row = conn.execute(
            "SELECT thumb_path, thumb_mime, file_path, mime_type FROM queue_items WHERE id = ?",
            (item_id,),
        ).fetchone()
    if not row:
        return _media_file_response(None, None, "image/webp", "Nie znaleziono miniatury.", "Plik miniatury nie istnieje.")
    if row["thumb_path"]:
        return _media_file_response(
            row["thumb_path"],
            row["thumb_mime"],
            "image/webp",
            "Nie znaleziono miniatury.",
            "Plik miniatury nie istnieje.",
        )
    return _media_file_response(
        row["file_path"],
        row["mime_type"],
        "image/jpeg",
        "Nie znaleziono obrazu w kolejce.",
        "Plik obrazu w kolejce nie istnieje.",
    )


@app.get("/api/admin/media/queue/{item_id}")
def get_admin_queue_image(item_id: int, admin: dict[str, Any] = Depends(require_admin)) -> FileResponse:
    with get_db() as conn:
        row = conn.execute(
            "SELECT file_path, mime_type FROM queue_items WHERE id = ?",
            (item_id,),
        ).fetchone()
    return _media_file_response(
        row["file_path"] if row else None,
        row["mime_type"] if row else None,
        "image/jpeg",
        "Nie znaleziono obrazu w kolejce.",
        "Plik obrazu w kolejce nie istnieje.",
    )


@app.get("/api/media/caps/{cap_id}")
def get_cap_image(
    cap_id: int,
    original: bool = Query(False),
    user: dict[str, Any] = Depends(require_user),
) -> FileResponse:
    with get_db() as conn:
        row = conn.execute(
            "SELECT image_path, image_mime, adjusted_image_path, adjusted_image_mime FROM caps WHERE id = ? AND user_id = ?",
            (cap_id, user["id"]),
        ).fetchone()
    return _cap_image_file_response(row, original=original)


@app.get("/api/media/sources/{source_id}")
def get_source_image(source_id: int, user: dict[str, Any] = Depends(require_user)) -> FileResponse:
    with get_db() as conn:
        row = conn.execute(
            "SELECT file_path, mime_type FROM source_images WHERE id = ? AND user_id = ?",
            (source_id, user["id"]),
        ).fetchone()
    return _media_file_response(
        row["file_path"] if row else None,
        row["mime_type"] if row else None,
        "image/jpeg",
        "Nie znaleziono kopii obrazu.",
        "Plik kopii obrazu nie istnieje.",
    )


@app.get("/api/media/queue/{item_id}/thumb")
def get_queue_thumb(item_id: int, user: dict[str, Any] = Depends(require_user)) -> FileResponse:
    with get_db() as conn:
        row = conn.execute(
            "SELECT thumb_path, thumb_mime, file_path, mime_type FROM queue_items WHERE id = ? AND user_id = ?",
            (item_id, user["id"]),
        ).fetchone()
    if not row:
        return _media_file_response(None, None, "image/webp", "Nie znaleziono miniatury.", "Plik miniatury nie istnieje.")
    if row["thumb_path"]:
        return _media_file_response(
            row["thumb_path"],
            row["thumb_mime"],
            "image/webp",
            "Nie znaleziono miniatury.",
            "Plik miniatury nie istnieje.",
        )
    return _media_file_response(
        row["file_path"],
        row["mime_type"],
        "image/jpeg",
        "Nie znaleziono obrazu w kolejce.",
        "Plik obrazu w kolejce nie istnieje.",
    )


@app.get("/api/media/queue/{item_id}")
def get_queue_image(item_id: int, user: dict[str, Any] = Depends(require_user)) -> FileResponse:
    with get_db() as conn:
        row = conn.execute(
            "SELECT file_path, mime_type FROM queue_items WHERE id = ? AND user_id = ?",
            (item_id, user["id"]),
        ).fetchone()
    return _media_file_response(
        row["file_path"] if row else None,
        row["mime_type"] if row else None,
        "image/jpeg",
        "Nie znaleziono obrazu w kolejce.",
        "Plik obrazu w kolejce nie istnieje.",
    )


@app.post("/api/queue/items")
async def create_queue_items(
    images: list[UploadFile] = File(...),
    thumbnails: list[UploadFile] | None = File(default=None),
    metadata: str = Form("[]"),
    user: dict[str, Any] = Depends(require_user),
    saved: list[str] = Depends(remove_files_on_error),
) -> dict[str, Any]:
    try:
        meta_list = json.loads(metadata or "[]")
    except json.JSONDecodeError as exc:
        raise HTTPException(status_code=400, detail=f"Nieprawidłowy JSON metadanych kolejki: {exc}") from exc
    if not isinstance(meta_list, list):
        meta_list = []

    thumb_bytes_list: list[bytes] = []
    if thumbnails:
        for t_upload in thumbnails:
            thumb_bytes_list.append(await t_upload.read())

    uid = user["id"]
    now = _now_ms()
    staged_files: list[dict[str, Any]] = []

    for idx, upload in enumerate(images):
        raw = await upload.read()
        if not raw:
            continue
        meta = meta_list[idx] if idx < len(meta_list) and isinstance(meta_list[idx], dict) else {}
        display_name = str(meta.get("name") or upload.filename or f"zdjecie-{idx + 1}").strip()
        circles = _sanitize_queue_circles(meta.get("circles"))
        rel_path, detected_mime = _save_uploaded_image(uid, "queue", raw, saved)

        thumb_rel_path: str | None = None
        thumb_mime: str | None = None
        thumb_idx = meta.get("thumbIndex")
        if thumb_idx is None and idx < len(thumb_bytes_list):
            thumb_idx = idx
        if isinstance(thumb_idx, int) and 0 <= thumb_idx < len(thumb_bytes_list):
            t_raw = thumb_bytes_list[thumb_idx]
            if t_raw:
                thumb_rel_path, thumb_mime = _save_uploaded_image(uid, "queue_thumbs", t_raw, saved)

        staged_files.append(
            {
                "name": display_name,
                "mime_type": detected_mime,
                "size": len(raw),
                "file_path": rel_path,
                "thumb_path": thumb_rel_path,
                "thumb_mime": thumb_mime,
                "circles_json": json.dumps(circles) if circles is not None else None,
            }
        )

    if not staged_files:
        raise HTTPException(status_code=400, detail="Nie przesłano żadnych prawidłowych plików obrazów.")

    created_items: list[dict[str, Any]] = []
    with _db_lock, get_db() as conn:
        for entry in staged_files:
            cur = conn.execute(
                """
                INSERT INTO queue_items (
                    user_id, name, mime_type, size, file_path, thumb_path, thumb_mime, status,
                    circles_json, processed_circles_json, saved_cap_ids_json,
                    source_image_id, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 'pending', ?, '[]', '[]', NULL, ?, ?)
                """,
                (
                    uid,
                    entry["name"],
                    entry["mime_type"],
                    entry["size"],
                    entry["file_path"],
                    entry["thumb_path"],
                    entry["thumb_mime"],
                    entry["circles_json"],
                    now,
                    now,
                ),
            )
            row = conn.execute("SELECT * FROM queue_items WHERE id = ?", (int(cur.lastrowid),)).fetchone()
            created_items.append(_serialize_queue_item(row))

    saved.clear()
    return {"items": created_items}


def _save_queue_item_thumbnail(
    item_id: int,
    t_raw: bytes,
    saved: list[str],
    required_owner_id: int | None = None,
    image_url_prefix: str = "/api/media/queue",
) -> dict[str, Any]:
    if not t_raw:
        raise HTTPException(status_code=400, detail="Pusty plik miniatury.")

    with _db_lock, get_db() as conn:
        if required_owner_id is not None:
            row = conn.execute(
                "SELECT id, user_id, thumb_path FROM queue_items WHERE id = ? AND user_id = ?",
                (item_id, required_owner_id),
            ).fetchone()
        else:
            row = conn.execute(
                "SELECT id, user_id, thumb_path FROM queue_items WHERE id = ?",
                (item_id,),
            ).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Nie znaleziono elementu kolejki.")

        owner_uid = int(row["user_id"])
        old_thumb_path = row["thumb_path"]
        new_thumb_path, new_thumb_mime = _save_uploaded_image(owner_uid, "queue_thumbs", t_raw, saved)
        now = _now_ms()
        conn.execute(
            "UPDATE queue_items SET thumb_path = ?, thumb_mime = ?, updated_at = ? WHERE id = ?",
            (new_thumb_path, new_thumb_mime, now, item_id),
        )
        updated = conn.execute("SELECT * FROM queue_items WHERE id = ?", (item_id,)).fetchone()
    saved.clear()
    if old_thumb_path and old_thumb_path != new_thumb_path:
        _delete_media_file(old_thumb_path)
    return _serialize_queue_item(updated, image_url_prefix=image_url_prefix)


@app.post("/api/queue/items/{item_id}/thumbnail")
async def upload_queue_item_thumbnail(
    item_id: int,
    thumbnail: UploadFile = File(...),
    user: dict[str, Any] = Depends(require_user),
    saved: list[str] = Depends(remove_files_on_error),
) -> dict[str, Any]:
    t_raw = await thumbnail.read()
    return _save_queue_item_thumbnail(
        item_id,
        t_raw,
        saved,
        required_owner_id=user["id"],
        image_url_prefix="/api/media/queue",
    )


@app.post("/api/admin/queue/items/{item_id}/thumbnail")
async def admin_upload_queue_item_thumbnail(
    item_id: int,
    thumbnail: UploadFile = File(...),
    admin: dict[str, Any] = Depends(require_admin),
    saved: list[str] = Depends(remove_files_on_error),
) -> dict[str, Any]:
    t_raw = await thumbnail.read()
    return _save_queue_item_thumbnail(
        item_id,
        t_raw,
        saved,
        required_owner_id=None,
        image_url_prefix="/api/admin/media/queue",
    )


@app.put("/api/queue/items/{item_id}")
def update_queue_item(
    item_id: int,
    payload: QueueItemUpdatePayload,
    user: dict[str, Any] = Depends(require_user),
) -> dict[str, Any]:
    uid = user["id"]
    now = _now_ms()
    with _db_lock, get_db() as conn:
        row = conn.execute("SELECT * FROM queue_items WHERE id = ? AND user_id = ?", (item_id, uid)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Nie znaleziono elementu kolejki.")

        fields_set = payload.model_fields_set
        status = row["status"]
        if "status" in fields_set and payload.status in ("pending", "processed"):
            status = payload.status

        circles_json = row["circles_json"]
        if "circles" in fields_set:
            sanitized = _sanitize_queue_circles(payload.circles)
            circles_json = json.dumps(sanitized) if sanitized is not None else None

        processed_circles_json = row["processed_circles_json"]
        if "processedCircles" in fields_set:
            sanitized_proc = _sanitize_queue_circles(payload.processedCircles) or []
            processed_circles_json = json.dumps(sanitized_proc)

        saved_cap_ids_json = row["saved_cap_ids_json"]
        if "savedCapIds" in fields_set and isinstance(payload.savedCapIds, list):
            clean_ids = list(dict.fromkeys(int(x) for x in payload.savedCapIds if x is not None))
            saved_cap_ids_json = json.dumps(clean_ids)

        source_image_id = row["source_image_id"]
        if "sourceImageId" in fields_set:
            source_image_id = _validate_user_fk(conn, "source_images", payload.sourceImageId, uid)

        conn.execute(
            """
            UPDATE queue_items
            SET status = ?, circles_json = ?, processed_circles_json = ?,
                saved_cap_ids_json = ?, source_image_id = ?, updated_at = ?
            WHERE id = ? AND user_id = ?
            """,
            (status, circles_json, processed_circles_json, saved_cap_ids_json, source_image_id, now, item_id, uid),
        )
        updated = conn.execute("SELECT * FROM queue_items WHERE id = ?", (item_id,)).fetchone()
    return _serialize_queue_item(updated)


@app.post("/api/queue/items/{item_id}/ensure-source")
def ensure_queue_item_source_image(
    item_id: int,
    user: dict[str, Any] = Depends(require_user),
    saved: list[str] = Depends(remove_files_on_error),
) -> dict[str, Any]:
    uid = user["id"]
    now = _now_ms()
    with _db_lock, get_db() as conn:
        q_row = conn.execute("SELECT * FROM queue_items WHERE id = ? AND user_id = ?", (item_id, uid)).fetchone()
        if not q_row:
            raise HTTPException(status_code=404, detail="Nie znaleziono elementu kolejki.")

        if q_row["source_image_id"] is not None:
            existing_src = conn.execute(
                "SELECT * FROM source_images WHERE id = ? AND user_id = ?",
                (q_row["source_image_id"], uid),
            ).fetchone()
            if existing_src:
                return {"sourceImage": _serialize_source_image(existing_src)}

        abs_path = _safe_media_path(q_row["file_path"])
        if not abs_path or not abs_path.is_file():
            raise HTTPException(status_code=404, detail="Plik obrazu kolejki nie istnieje.")
        raw = abs_path.read_bytes()
        rel_path, detected_mime = _save_media_bytes(uid, "sources", raw, saved)
        cur = conn.execute(
            "INSERT INTO source_images (user_id, name, mime_type, size, file_path, created_at) VALUES (?, ?, ?, ?, ?, ?)",
            (uid, q_row["name"] or "obraz-zrodlowy", detected_mime, len(raw), rel_path, now),
        )
        src_id = int(cur.lastrowid)
        conn.execute(
            "UPDATE queue_items SET source_image_id = ?, updated_at = ? WHERE id = ? AND user_id = ?",
            (src_id, now, item_id, uid),
        )
        src_row = conn.execute("SELECT * FROM source_images WHERE id = ?", (src_id,)).fetchone()
    saved.clear()
    return {"sourceImage": _serialize_source_image(src_row)}


def _queue_item_has_linked_caps(conn: sqlite3.Connection, uid: str, row: sqlite3.Row) -> bool:
    try:
        saved_ids = [int(x) for x in json.loads(row["saved_cap_ids_json"] or "[]")]
    except Exception:
        saved_ids = []
    if saved_ids:
        placeholders = ",".join("?" for _ in saved_ids)
        found = conn.execute(
            f"SELECT 1 FROM caps WHERE user_id = ? AND id IN ({placeholders}) LIMIT 1",
            (uid, *saved_ids),
        ).fetchone()
        if found:
            return True
    src_id = row["source_image_id"]
    if src_id is not None:
        found_src = conn.execute(
            "SELECT 1 FROM caps WHERE user_id = ? AND source_image_id = ? LIMIT 1",
            (uid, int(src_id)),
        ).fetchone()
        if found_src:
            return True
    return False


@app.delete("/api/queue/items/{item_id}")
def delete_queue_item(item_id: int, user: dict[str, Any] = Depends(require_user)) -> dict[str, Any]:
    uid = user["id"]
    with _db_lock, get_db() as conn:
        row = conn.execute(
            "SELECT id, file_path, thumb_path, saved_cap_ids_json, source_image_id FROM queue_items WHERE id = ? AND user_id = ?",
            (item_id, uid),
        ).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Nie znaleziono elementu kolejki.")
        if _queue_item_has_linked_caps(conn, uid, row):
            raise HTTPException(
                status_code=409,
                detail="Nie można usunąć zdjęcia z kolejki, ponieważ ma już wycięte kapsle.",
            )
        conn.execute("DELETE FROM queue_items WHERE id = ? AND user_id = ?", (item_id, uid))
        file_path = row["file_path"]
        thumb_path = row["thumb_path"]
    _delete_media_file(file_path)
    if thumb_path:
        _delete_media_file(thumb_path)
    return {"ok": True}


@app.delete("/api/queue/items")
def clear_queue_items(user: dict[str, Any] = Depends(require_user)) -> dict[str, Any]:
    uid = user["id"]
    paths: list[str] = []
    kept_ids: list[int] = []
    with _db_lock, get_db() as conn:
        rows = conn.execute(
            "SELECT id, file_path, thumb_path, saved_cap_ids_json, source_image_id FROM queue_items WHERE user_id = ?",
            (uid,),
        ).fetchall()
        delete_ids: list[int] = []
        for r in rows:
            if _queue_item_has_linked_caps(conn, uid, r):
                kept_ids.append(int(r["id"]))
            else:
                delete_ids.append(int(r["id"]))
                if r["file_path"]:
                    paths.append(r["file_path"])
                if r["thumb_path"]:
                    paths.append(r["thumb_path"])
        if delete_ids:
            placeholders = ",".join("?" for _ in delete_ids)
            conn.execute(
                f"DELETE FROM queue_items WHERE user_id = ? AND id IN ({placeholders})",
                (uid, *delete_ids),
            )
    for rel_path in paths:
        _delete_media_file(rel_path)
    return {"deletedCount": len(delete_ids), "keptIds": kept_ids}


@app.post("/api/source-images")
async def create_source_image(
    file: UploadFile = File(...),
    name: str = Form(""),
    createdAt: int | None = Form(None),
    user: dict[str, Any] = Depends(require_user),
    saved: list[str] = Depends(remove_files_on_error),
) -> dict[str, Any]:
    raw = await file.read()
    if not raw:
        raise HTTPException(status_code=400, detail="Pusty plik obrazu.")

    uid = user["id"]
    display_name = (name or file.filename or "source-image").strip()
    rel_path, detected_mime = _save_uploaded_image(uid, "sources", raw, saved)
    created_ms = createdAt if createdAt is not None else _now_ms()

    with _db_lock, get_db() as conn:
        cur = conn.execute(
            "INSERT INTO source_images (user_id, name, mime_type, size, file_path, created_at) VALUES (?, ?, ?, ?, ?, ?)",
            (uid, display_name, detected_mime, len(raw), rel_path, created_ms),
        )
        new_id = int(cur.lastrowid)
        row = conn.execute("SELECT * FROM source_images WHERE id = ?", (new_id,)).fetchone()
    saved.clear()
    return _serialize_source_image(row)


@app.delete("/api/source-images/{source_id}")
def delete_source_image(source_id: int, user: dict[str, Any] = Depends(require_user)) -> dict[str, Any]:
    uid = user["id"]
    with _db_lock, get_db() as conn:
        row = conn.execute(
            "SELECT id, file_path FROM source_images WHERE id = ? AND user_id = ?",
            (source_id, uid),
        ).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Nie znaleziono kopii obrazu.")
        linked = conn.execute(
            "SELECT 1 FROM caps WHERE user_id = ? AND source_image_id = ? LIMIT 1",
            (uid, source_id),
        ).fetchone()
        if linked:
            raise HTTPException(
                status_code=409,
                detail="Nie można usunąć kopii obrazu, ponieważ ma przypisane kapsle.",
            )
        conn.execute("UPDATE queue_items SET source_image_id = NULL WHERE user_id = ? AND source_image_id = ?", (uid, source_id))
        conn.execute("DELETE FROM source_images WHERE id = ? AND user_id = ?", (source_id, uid))
        file_path = row["file_path"]
    _delete_media_file(file_path)
    return {"ok": True}


def _validate_user_fk(conn: sqlite3.Connection, table: str, row_id: int | None, user_id: int) -> int | None:
    if row_id is None:
        return None
    row_id = _int_or_400(row_id, "id")
    row = conn.execute(f"SELECT id FROM {table} WHERE id = ? AND user_id = ?", (row_id, user_id)).fetchone()
    return int(row["id"]) if row else None


@app.post("/api/caps/batch")
async def create_caps_batch(
    metadata: str = Form(...),
    images: list[UploadFile] = File(default=[]),
    user: dict[str, Any] = Depends(require_user),
    saved: list[str] = Depends(remove_files_on_error),
) -> dict[str, Any]:
    try:
        items = json.loads(metadata)
    except json.JSONDecodeError as exc:
        raise HTTPException(status_code=400, detail=f"Nieprawidłowy JSON metadanych: {exc}") from exc
    if not isinstance(items, list) or not all(isinstance(item, dict) for item in items):
        raise HTTPException(status_code=400, detail="Metadane muszą być listą obiektów.")

    uid = user["id"]
    now = _now_ms()
    saved_files: list[tuple[str, str] | None] = []

    for idx, item in enumerate(items):
        file_idx = item.get("fileIndex")
        if file_idx is not None:
            file_idx = _int_or_400(file_idx, "fileIndex")
        if file_idx is not None and 0 <= file_idx < len(images):
            upload = images[file_idx]
            raw = await upload.read()
            if raw:
                saved_files.append(_save_uploaded_image(uid, "caps", raw, saved))
            else:
                saved_files.append(None)
        elif idx < len(images) and item.get("hasImage", True):
            raw = await images[idx].read()
            if raw:
                saved_files.append(_save_uploaded_image(uid, "caps", raw, saved))
            else:
                saved_files.append(None)
        else:
            saved_files.append(None)

    created_caps: list[dict[str, Any]] = []
    with _db_lock, get_db() as conn:
        for idx, item in enumerate(items):
            img_info = saved_files[idx]
            img_path = img_info[0] if img_info else None
            img_mime = img_info[1] if img_info else None
            src_id = _validate_user_fk(conn, "source_images", item.get("sourceImageId"), uid)
            box_id = _validate_user_fk(conn, "boxes", item.get("boxId"), uid)
            box_tab = _normalize_box_tab(item.get("boxTab"))
            created_ms = _int_or_400(item.get("createdAt") or now, "createdAt")
            updated_ms = _int_or_400(item.get("updatedAt") or created_ms, "updatedAt")

            cur = conn.execute(
                """
                INSERT INTO caps (
                    user_id, image_path, image_mime, colors_json, tags_json,
                    ocr_text, notes, source_image_path, source_image_id, box_id, box_tab,
                    created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    uid,
                    img_path,
                    img_mime,
                    json.dumps(_normalize_str_list(item.get("colors", []))),
                    json.dumps(_normalize_str_list(item.get("tags", []))),
                    str(item.get("ocrText") or ""),
                    str(item.get("notes") or ""),
                    str(item.get("sourceImagePath") or ""),
                    src_id,
                    box_id,
                    box_tab,
                    created_ms,
                    updated_ms,
                ),
            )
            row = conn.execute("SELECT * FROM caps WHERE id = ?", (int(cur.lastrowid),)).fetchone()
            created_caps.append(_serialize_cap(row))

    saved.clear()
    return {"caps": created_caps}


@app.put("/api/caps/{cap_id}")
def update_cap(cap_id: int, payload: CapUpdatePayload, user: dict[str, Any] = Depends(require_user)) -> dict[str, Any]:
    uid = user["id"]
    now = _now_ms()
    with _db_lock, get_db() as conn:
        row = conn.execute("SELECT * FROM caps WHERE id = ? AND user_id = ?", (cap_id, uid)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Nie znaleziono kapsla.")

        fields_set = payload.model_fields_set
        colors = _normalize_str_list(payload.colors) if "colors" in fields_set else json.loads(row["colors_json"] or "[]")
        tags = _normalize_str_list(payload.tags) if "tags" in fields_set else json.loads(row["tags_json"] or "[]")
        ocr_text = (payload.ocrText or "") if "ocrText" in fields_set else (row["ocr_text"] or "")
        notes = (payload.notes or "") if "notes" in fields_set else (row["notes"] or "")
        source_path = (payload.sourceImagePath or "") if "sourceImagePath" in fields_set else (row["source_image_path"] or "")
        source_id = _validate_user_fk(conn, "source_images", payload.sourceImageId, uid) if "sourceImageId" in fields_set else row["source_image_id"]
        box_id = _validate_user_fk(conn, "boxes", payload.boxId, uid) if "boxId" in fields_set else row["box_id"]
        box_tab = _normalize_box_tab(payload.boxTab) if "boxTab" in fields_set else _normalize_box_tab(row["box_tab"])

        conn.execute(
            """
            UPDATE caps
            SET colors_json = ?, tags_json = ?, ocr_text = ?, notes = ?,
                source_image_path = ?, source_image_id = ?, box_id = ?, box_tab = ?, updated_at = ?
            WHERE id = ? AND user_id = ?
            """,
            (
                json.dumps(colors),
                json.dumps(tags),
                ocr_text,
                notes,
                source_path,
                source_id,
                box_id,
                box_tab,
                now,
                cap_id,
                uid,
            ),
        )
        updated = conn.execute("SELECT * FROM caps WHERE id = ?", (cap_id,)).fetchone()
    return _serialize_cap(updated)


@app.post("/api/caps/bulk-update")
def bulk_update_caps(payload: BulkUpdateCapsPayload, user: dict[str, Any] = Depends(require_user)) -> dict[str, Any]:
    uid = user["id"]
    ids = [int(i) for i in payload.ids]
    if not ids:
        return {"updatedCount": 0, "extraCount": 0, "caps": []}

    now = _now_ms()
    updated_caps: list[dict[str, Any]] = []
    extra_count = 0

    with _db_lock, get_db() as conn:
        target_box_id = None
        if payload.op in ("set_box", "set_box_tab"):
            if payload.boxId is not None:
                target_box_id = _validate_user_fk(conn, "boxes", payload.boxId, uid)
                if target_box_id is None:
                    raise HTTPException(status_code=404, detail="Docelowe pudełko nie istnieje.")
        has_target_tab = "boxTab" in payload.model_fields_set and payload.boxTab is not None
        target_box_tab = _normalize_box_tab(payload.boxTab) if has_target_tab else None

        placeholders = ",".join("?" for _ in ids)
        rows = conn.execute(
            f"SELECT * FROM caps WHERE user_id = ? AND id IN ({placeholders})",
            (uid, *ids),
        ).fetchall()

        incoming_vals = _normalize_str_list(payload.values or [])

        for row in rows:
            changed = False
            colors = json.loads(row["colors_json"] or "[]")
            tags = json.loads(row["tags_json"] or "[]")
            box_id = row["box_id"]
            box_tab = _normalize_box_tab(row["box_tab"])

            if payload.op == "add_tags" and incoming_vals:
                merged = list(dict.fromkeys([*tags, *incoming_vals]))
                if len(merged) != len(tags) or merged != tags:
                    tags = merged
                    changed = True
            elif payload.op == "add_colors" and incoming_vals:
                merged = list(dict.fromkeys([*colors, *incoming_vals]))
                if len(merged) != len(colors) or merged != colors:
                    colors = merged
                    changed = True
            elif payload.op in ("set_box", "set_box_tab"):
                if payload.op == "set_box" or payload.boxId is not None:
                    if box_id != target_box_id:
                        if box_id is not None and target_box_id is not None:
                            extra_count += 1
                        box_id = target_box_id
                        changed = True
                if target_box_tab is not None and box_tab != target_box_tab:
                    box_tab = target_box_tab
                    changed = True
                elif box_id is None and box_tab != "1":
                    box_tab = "1"
                    changed = True

            if changed:
                conn.execute(
                    "UPDATE caps SET colors_json = ?, tags_json = ?, box_id = ?, box_tab = ?, updated_at = ? WHERE id = ? AND user_id = ?",
                    (json.dumps(colors), json.dumps(tags), box_id, box_tab, now, row["id"], uid),
                )
                refreshed = conn.execute("SELECT * FROM caps WHERE id = ?", (row["id"],)).fetchone()
                updated_caps.append(_serialize_cap(refreshed))

    return {"updatedCount": len(updated_caps), "extraCount": extra_count, "caps": updated_caps}


@app.post("/api/caps/bulk-put")
def bulk_put_caps(payload: BulkPutCapsPayload, user: dict[str, Any] = Depends(require_user)) -> dict[str, Any]:
    uid = user["id"]
    if not payload.caps:
        return {"caps": []}
    now = _now_ms()
    updated_caps: list[dict[str, Any]] = []
    with _db_lock, get_db() as conn:
        for item in payload.caps:
            existing = conn.execute("SELECT id FROM caps WHERE id = ? AND user_id = ?", (item.id, uid)).fetchone()
            if not existing:
                continue
            source_id = _validate_user_fk(conn, "source_images", item.sourceImageId, uid)
            box_id = _validate_user_fk(conn, "boxes", item.boxId, uid)
            box_tab = _normalize_box_tab(item.boxTab)
            conn.execute(
                """
                UPDATE caps
                SET colors_json = ?, tags_json = ?, ocr_text = ?, notes = ?,
                    source_image_path = ?, source_image_id = ?, box_id = ?, box_tab = ?, updated_at = ?
                WHERE id = ? AND user_id = ?
                """,
                (
                    json.dumps(_normalize_str_list(item.colors)),
                    json.dumps(_normalize_str_list(item.tags)),
                    item.ocrText or "",
                    item.notes or "",
                    item.sourceImagePath or "",
                    source_id,
                    box_id,
                    box_tab,
                    now,
                    item.id,
                    uid,
                ),
            )
            row = conn.execute("SELECT * FROM caps WHERE id = ?", (item.id,)).fetchone()
            updated_caps.append(_serialize_cap(row))
    return {"caps": updated_caps}


@app.post("/api/caps/{cap_id}/adjust-image")
async def adjust_cap_image(
    cap_id: int,
    brightness: int = Form(0),
    contrast: int = Form(0),
    saturation: int = Form(0),
    temperature: int = Form(0),
    shadows: int = Form(0),
    highlights: int = Form(0),
    image: UploadFile | None = File(None),
    user: dict[str, Any] = Depends(require_user),
) -> dict[str, Any]:
    uid = user["id"]
    clamped_brightness = _clamp_adjustment(brightness)
    clamped_contrast = _clamp_adjustment(contrast)
    clamped_saturation = _clamp_adjustment(saturation)
    clamped_temperature = _clamp_adjustment(temperature)
    clamped_shadows = _clamp_adjustment(shadows)
    clamped_highlights = _clamp_adjustment(highlights)
    now = _now_ms()

    new_adjusted_path: str | None = None
    new_adjusted_mime: str | None = None
    saved_paths: list[str] = []
    if (
        clamped_brightness != 0
        or clamped_contrast != 0
        or clamped_saturation != 0
        or clamped_temperature != 0
        or clamped_shadows != 0
        or clamped_highlights != 0
    ):
        if image is None:
            raise HTTPException(status_code=400, detail="Brak przetworzonego pliku obrazu.")
        raw = await image.read()
        if not raw:
            raise HTTPException(status_code=400, detail="Przesłany plik obrazu jest pusty.")
        new_adjusted_path, new_adjusted_mime = _save_uploaded_image(
            uid,
            "caps_adjusted",
            raw,
            saved_paths,
        )

    old_adjusted_path: str | None = None
    try:
        with _db_lock, get_db() as conn:
            row = conn.execute("SELECT * FROM caps WHERE id = ? AND user_id = ?", (cap_id, uid)).fetchone()
            if not row:
                raise HTTPException(status_code=404, detail="Nie znaleziono kapsla.")
            old_adjusted_path = row["adjusted_image_path"]
            conn.execute(
                """
                UPDATE caps
                SET brightness = ?, contrast = ?, saturation = ?, temperature = ?,
                    shadows = ?, highlights = ?,
                    adjusted_image_path = ?, adjusted_image_mime = ?, updated_at = ?
                WHERE id = ? AND user_id = ?
                """,
                (
                    clamped_brightness,
                    clamped_contrast,
                    clamped_saturation,
                    clamped_temperature,
                    clamped_shadows,
                    clamped_highlights,
                    new_adjusted_path,
                    new_adjusted_mime,
                    now,
                    cap_id,
                    uid,
                ),
            )
            updated = conn.execute("SELECT * FROM caps WHERE id = ?", (cap_id,)).fetchone()
    except Exception:
        if new_adjusted_path:
            _delete_media_file(new_adjusted_path)
        raise

    if old_adjusted_path and old_adjusted_path != new_adjusted_path:
        _delete_media_file(old_adjusted_path)

    return _serialize_cap(updated)


@app.post("/api/caps/reset-adjustments")
def reset_cap_adjustments(payload: BulkDeleteCapsPayload, user: dict[str, Any] = Depends(require_user)) -> dict[str, Any]:
    uid = user["id"]
    ids = [int(i) for i in payload.ids]
    if not ids:
        return {"caps": []}

    now = _now_ms()
    paths_to_delete: list[str] = []
    updated_caps: list[dict[str, Any]] = []
    with _db_lock, get_db() as conn:
        placeholders = ",".join("?" for _ in ids)
        rows = conn.execute(
            f"SELECT id, adjusted_image_path FROM caps WHERE user_id = ? AND id IN ({placeholders})",
            (uid, *ids),
        ).fetchall()
        paths_to_delete = [r["adjusted_image_path"] for r in rows if r["adjusted_image_path"]]
        conn.execute(
            f"""
            UPDATE caps
            SET brightness = 0, contrast = 0, saturation = 0, temperature = 0,
                shadows = 0, highlights = 0,
                adjusted_image_path = NULL, adjusted_image_mime = NULL, updated_at = ?
            WHERE user_id = ? AND id IN ({placeholders})
            """,
            (now, uid, *ids),
        )
        updated_rows = conn.execute(
            f"SELECT * FROM caps WHERE user_id = ? AND id IN ({placeholders})",
            (uid, *ids),
        ).fetchall()
        updated_caps = [_serialize_cap(r) for r in updated_rows]

    for rel_path in paths_to_delete:
        _delete_media_file(rel_path)

    return {"caps": updated_caps}


@app.post("/api/caps/bulk-delete")
def bulk_delete_caps(payload: BulkDeleteCapsPayload, user: dict[str, Any] = Depends(require_user)) -> dict[str, Any]:
    uid = user["id"]
    ids = [int(i) for i in payload.ids]
    if not ids:
        return {"deletedCount": 0}

    paths_to_delete: list[str] = []
    with _db_lock, get_db() as conn:
        placeholders = ",".join("?" for _ in ids)
        rows = conn.execute(
            f"SELECT id, image_path, adjusted_image_path FROM caps WHERE user_id = ? AND id IN ({placeholders})",
            (uid, *ids),
        ).fetchall()
        for r in rows:
            if r["image_path"]:
                paths_to_delete.append(r["image_path"])
            if r["adjusted_image_path"]:
                paths_to_delete.append(r["adjusted_image_path"])
        conn.execute(
            f"DELETE FROM caps WHERE user_id = ? AND id IN ({placeholders})",
            (uid, *ids),
        )

    for rel_path in paths_to_delete:
        _delete_media_file(rel_path)

    return {"deletedCount": len(rows)}


@app.post("/api/boxes")
def create_box(payload: BoxPayload, user: dict[str, Any] = Depends(require_user)) -> dict[str, Any]:
    name = payload.name.strip()
    if not name:
        raise HTTPException(status_code=400, detail="Nazwa pudełka nie może być pusta.")
    uid = user["id"]
    now = _now_ms()
    with _db_lock, get_db() as conn:
        existing = conn.execute("SELECT id, name FROM boxes WHERE user_id = ?", (uid,)).fetchall()
        if any(str(b["name"]).strip().lower() == name.lower() for b in existing):
            raise HTTPException(status_code=409, detail=f"Pudełko o nazwie „{name}” już istnieje.")
        cur = conn.execute(
            "INSERT INTO boxes (user_id, name, created_at, updated_at) VALUES (?, ?, ?, ?)",
            (uid, name, now, now),
        )
        row = conn.execute("SELECT * FROM boxes WHERE id = ?", (int(cur.lastrowid),)).fetchone()
    return _serialize_box(row)


@app.put("/api/boxes/{box_id}")
def rename_box(box_id: int, payload: BoxPayload, user: dict[str, Any] = Depends(require_user)) -> dict[str, Any]:
    name = payload.name.strip()
    if not name:
        raise HTTPException(status_code=400, detail="Nazwa pudełka nie może być pusta.")
    uid = user["id"]
    now = _now_ms()
    with _db_lock, get_db() as conn:
        row = conn.execute("SELECT * FROM boxes WHERE id = ? AND user_id = ?", (box_id, uid)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Nie znaleziono pudełka.")
        existing = conn.execute("SELECT id, name FROM boxes WHERE user_id = ? AND id != ?", (uid, box_id)).fetchall()
        if any(str(b["name"]).strip().lower() == name.lower() for b in existing):
            raise HTTPException(status_code=409, detail=f"Pudełko o nazwie „{name}” już istnieje.")
        conn.execute(
            "UPDATE boxes SET name = ?, updated_at = ? WHERE id = ? AND user_id = ?",
            (name, now, box_id, uid),
        )
        updated = conn.execute("SELECT * FROM boxes WHERE id = ?", (box_id,)).fetchone()
    return _serialize_box(updated)


@app.delete("/api/boxes/{box_id}")
def delete_box(box_id: int, user: dict[str, Any] = Depends(require_user)) -> dict[str, Any]:
    uid = user["id"]
    now = _now_ms()
    with _db_lock, get_db() as conn:
        row = conn.execute("SELECT id FROM boxes WHERE id = ? AND user_id = ?", (box_id, uid)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Nie znaleziono pudełka.")
        conn.execute(
            "UPDATE caps SET box_id = NULL, box_tab = '1', updated_at = ? WHERE user_id = ? AND box_id = ?",
            (now, uid, box_id),
        )
        conn.execute("DELETE FROM boxes WHERE id = ? AND user_id = ?", (box_id, uid))
    return {"ok": True}


def _decode_data_url(data_url: str) -> tuple[bytes, str] | None:
    if not isinstance(data_url, str) or not data_url.startswith("data:") or "," not in data_url:
        return None
    header, body = data_url.split(",", 1)
    mime = header[5:].split(";", 1)[0] or "image/webp"
    try:
        if ";base64" in header:
            raw = base64.b64decode(body)
        else:
            raw = urllib.request.unquote(body).encode("utf-8")
        return raw, mime
    except Exception:
        return None


def _clear_user_collection(conn: sqlite3.Connection, user_id: int) -> list[str]:
    cap_paths: list[str] = []
    for r in conn.execute("SELECT image_path, adjusted_image_path FROM caps WHERE user_id = ?", (user_id,)).fetchall():
        if r["image_path"]:
            cap_paths.append(r["image_path"])
        if r["adjusted_image_path"]:
            cap_paths.append(r["adjusted_image_path"])
    src_paths = [
        r["file_path"]
        for r in conn.execute("SELECT file_path FROM source_images WHERE user_id = ?", (user_id,)).fetchall()
        if r["file_path"]
    ]
    conn.execute("DELETE FROM caps WHERE user_id = ?", (user_id,))
    conn.execute("DELETE FROM source_images WHERE user_id = ?", (user_id,))
    conn.execute("DELETE FROM boxes WHERE user_id = ?", (user_id,))
    return [*cap_paths, *src_paths]


@app.get("/api/export-zip")
def export_zip(user: dict[str, Any] = Depends(require_user)) -> StreamingResponse:
    uid = user["id"]
    with get_db() as conn:
        cap_rows = conn.execute("SELECT * FROM caps WHERE user_id = ? ORDER BY id ASC", (uid,)).fetchall()
        box_rows = conn.execute("SELECT * FROM boxes WHERE user_id = ? ORDER BY id ASC", (uid,)).fetchall()
        src_rows = conn.execute("SELECT * FROM source_images WHERE user_id = ? ORDER BY id ASC", (uid,)).fetchall()

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        valid_box_ids = {int(b["id"]) for b in box_rows}
        boxes_meta = [
            {
                "id": b["id"],
                "name": b["name"],
                "createdAt": b["created_at"],
                "updatedAt": b["updated_at"],
            }
            for b in box_rows
        ]

        source_id_to_zip: dict[int, str] = {}
        source_meta: list[dict[str, Any]] = []
        for idx, s in enumerate(src_rows, start=1):
            abs_path = _safe_media_path(s["file_path"])
            if not abs_path or not abs_path.is_file():
                continue
            raw = abs_path.read_bytes()
            mime = _detect_image_mime(raw)
            ext = _ext_from_mime(mime).lstrip(".")
            rel_zip = f"source-images/src-{idx:04d}.{ext}"
            zf.writestr(rel_zip, raw)
            source_id_to_zip[int(s["id"])] = rel_zip
            source_meta.append(
                {
                    "id": s["id"],
                    "name": s["name"],
                    "size": len(raw),
                    "mimeType": mime,
                    "createdAt": s["created_at"],
                    "file": rel_zip,
                }
            )

        caps_meta: list[dict[str, Any]] = []
        for idx, c in enumerate(cap_rows, start=1):
            image_file = None
            if c["image_path"]:
                abs_cap = _safe_media_path(c["image_path"])
                if abs_cap and abs_cap.is_file():
                    raw = abs_cap.read_bytes()
                    mime = _detect_image_mime(raw)
                    ext = _ext_from_mime(mime).lstrip(".")
                    image_file = f"caps/cap-{idx:04d}.{ext}"
                    zf.writestr(image_file, raw)

            adjusted_image_file = None
            if c["adjusted_image_path"]:
                abs_adj = _safe_media_path(c["adjusted_image_path"])
                if abs_adj and abs_adj.is_file():
                    raw_adj = abs_adj.read_bytes()
                    mime_adj = _detect_image_mime(raw_adj, fallback_mime=c["adjusted_image_mime"] or "image/webp")
                    ext_adj = _ext_from_mime(mime_adj).lstrip(".")
                    adjusted_image_file = f"caps-adjusted/cap-{idx:04d}.{ext_adj}"
                    zf.writestr(adjusted_image_file, raw_adj)

            caps_meta.append(
                {
                    "colors": json.loads(c["colors_json"] or "[]"),
                    "ocrText": c["ocr_text"] or "",
                    "notes": c["notes"] or "",
                    "tags": json.loads(c["tags_json"] or "[]"),
                    "sourceImagePath": c["source_image_path"] or "",
                    "sourceImageFile": source_id_to_zip.get(int(c["source_image_id"])) if c["source_image_id"] is not None else None,
                    "boxId": int(c["box_id"]) if c["box_id"] is not None and int(c["box_id"]) in valid_box_ids else None,
                    "boxTab": _normalize_box_tab(c["box_tab"] if "box_tab" in c.keys() else "1"),
                    "brightness": _clamp_adjustment(c["brightness"] if "brightness" in c.keys() else 0),
                    "contrast": _clamp_adjustment(c["contrast"] if "contrast" in c.keys() else 0),
                    "saturation": _clamp_adjustment(c["saturation"] if "saturation" in c.keys() else 0),
                    "temperature": _clamp_adjustment(c["temperature"] if "temperature" in c.keys() else 0),
                    "shadows": _clamp_adjustment(c["shadows"] if "shadows" in c.keys() else 0),
                    "highlights": _clamp_adjustment(c["highlights"] if "highlights" in c.keys() else 0),
                    "createdAt": c["created_at"],
                    "updatedAt": c["updated_at"],
                    "imageFile": image_file,
                    "adjustedImageFile": adjusted_image_file,
                }
            )

        zf.writestr(
            "metadata.json",
            json.dumps(
                {
                    "version": 4,
                    "caps": caps_meta,
                    "sourceImages": source_meta,
                    "boxes": boxes_meta,
                },
                ensure_ascii=False,
                indent=2,
            ),
        )

    buf.seek(0)
    filename = f"katalog-kapsli-{time.strftime('%Y-%m-%d')}.zip"
    return StreamingResponse(
        buf,
        media_type="application/zip",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@app.post("/api/import-zip")
async def import_zip(
    file: UploadFile = File(...),
    mode: str = Query("replace", pattern="^(replace|merge)$"),
    user: dict[str, Any] = Depends(require_user),
    saved: list[str] = Depends(remove_files_on_error),
) -> dict[str, Any]:
    raw_zip = await file.read()
    try:
        zf = zipfile.ZipFile(io.BytesIO(raw_zip))
    except zipfile.BadZipFile as exc:
        raise HTTPException(status_code=400, detail="Nieprawidłowy plik archiwum ZIP.") from exc

    with zf:
        if "metadata.json" not in zf.namelist():
            raise HTTPException(status_code=400, detail="W archiwum ZIP brakuje pliku metadata.json.")
        try:
            parsed = json.loads(zf.read("metadata.json").decode("utf-8"))
        except Exception as exc:
            raise HTTPException(status_code=400, detail=f"Nieprawidłowy plik metadata.json: {exc}") from exc

        cap_records = parsed if isinstance(parsed, list) else parsed.get("caps")
        if not isinstance(cap_records, list):
            raise HTTPException(status_code=400, detail="Nieprawidłowa struktura pliku metadata.json.")

        src_records = [] if isinstance(parsed, list) else (parsed.get("sourceImages") or [])
        box_records = [] if isinstance(parsed, list) else (parsed.get("boxes") or [])
        uid = user["id"]
        now = _now_ms()

        zip_members = {name.replace("\\", "/").lstrip("/"): name for name in zf.namelist()}

        prepared_sources: list[dict[str, Any]] = []
        zip_path_to_src_idx: dict[str, int] = {}
        for s_item in src_records:
            if not isinstance(s_item, dict) or not s_item.get("file"):
                continue
            norm_path = str(s_item["file"]).replace("\\", "/").lstrip("/")
            member_name = zip_members.get(norm_path) or zip_members.get(f"source-images/{norm_path}")
            if not member_name:
                continue
            raw = _read_zip_member(zf, member_name)
            rel_path, detected_mime = _save_media_bytes(uid, "sources", raw, saved)
            idx = len(prepared_sources)
            prepared_sources.append(
                {
                    "name": s_item.get("name") or norm_path,
                    "mime_type": detected_mime,
                    "size": len(raw),
                    "file_path": rel_path,
                    "created_at": _int_or_400(s_item.get("createdAt") or now, "createdAt"),
                }
            )
            zip_path_to_src_idx[norm_path] = idx

        prepared_boxes: list[dict[str, Any]] = []
        old_box_id_to_idx: dict[str, int] = {}
        for b_item in box_records:
            if not isinstance(b_item, dict):
                continue
            name = str(b_item.get("name") or "").strip()
            if not name:
                continue
            idx = len(prepared_boxes)
            created_ms = _int_or_400(b_item.get("createdAt") or now, "createdAt")
            prepared_boxes.append(
                {
                    "name": name,
                    "created_at": created_ms,
                    "updated_at": _int_or_400(b_item.get("updatedAt") or created_ms, "updatedAt"),
                }
            )
            if b_item.get("id") is not None:
                old_box_id_to_idx[str(b_item["id"])] = idx

        prepared_caps: list[dict[str, Any]] = []
        for c_item in cap_records:
            if not isinstance(c_item, dict):
                continue
            img_path = None
            img_mime = None
            if c_item.get("imageFile"):
                norm_cap_path = str(c_item["imageFile"]).replace("\\", "/").lstrip("/")
                member_name = zip_members.get(norm_cap_path) or zip_members.get(f"caps/{norm_cap_path}")
                if member_name:
                    raw_cap = _read_zip_member(zf, member_name)
                    if raw_cap:
                        img_path, img_mime = _save_media_bytes(uid, "caps", raw_cap, saved)
            elif isinstance(c_item.get("image"), str) and c_item["image"].startswith("data:"):
                decoded = _decode_data_url(c_item["image"])
                if decoded:
                    img_path, img_mime = _save_media_bytes(uid, "caps", decoded[0], saved)

            src_idx = None
            if c_item.get("sourceImageFile"):
                norm_src = str(c_item["sourceImageFile"]).replace("\\", "/").lstrip("/")
                if norm_src in zip_path_to_src_idx:
                    src_idx = zip_path_to_src_idx[norm_src]
                elif f"source-images/{norm_src}" in zip_path_to_src_idx:
                    src_idx = zip_path_to_src_idx[f"source-images/{norm_src}"]

            box_idx = old_box_id_to_idx.get(str(c_item["boxId"])) if c_item.get("boxId") is not None else None
            raw_colors = c_item.get("colors") if isinstance(c_item.get("colors"), list) else c_item.get("color", [])
            created_ms = _int_or_400(c_item.get("createdAt") or now, "createdAt")

            adjusted_img_path = None
            adjusted_img_mime = None
            if c_item.get("adjustedImageFile"):
                norm_adj_path = str(c_item["adjustedImageFile"]).replace("\\", "/").lstrip("/")
                adj_member = zip_members.get(norm_adj_path) or zip_members.get(f"caps-adjusted/{norm_adj_path}")
                if adj_member:
                    raw_adj = _read_zip_member(zf, adj_member)
                    if raw_adj:
                        adjusted_img_path, adjusted_img_mime = _save_media_bytes(uid, "caps_adjusted", raw_adj, saved)

            prepared_caps.append(
                {
                    "image_path": img_path,
                    "image_mime": img_mime,
                    "adjusted_image_path": adjusted_img_path,
                    "adjusted_image_mime": adjusted_img_mime,
                    "brightness": _clamp_adjustment(c_item.get("brightness", 0)),
                    "contrast": _clamp_adjustment(c_item.get("contrast", 0)),
                    "saturation": _clamp_adjustment(c_item.get("saturation", 0)),
                    "temperature": _clamp_adjustment(c_item.get("temperature", 0)),
                    "shadows": _clamp_adjustment(c_item.get("shadows", 0)),
                    "highlights": _clamp_adjustment(c_item.get("highlights", 0)),
                    "colors_json": json.dumps(_normalize_str_list(raw_colors)),
                    "tags_json": json.dumps(_normalize_str_list(c_item.get("tags", []))),
                    "ocr_text": str(c_item.get("ocrText") or ""),
                    "notes": str(c_item.get("notes") or ""),
                    "source_image_path": str(c_item.get("sourceImagePath") or ""),
                    "src_idx": src_idx,
                    "box_idx": box_idx,
                    "box_tab": _normalize_box_tab(c_item.get("boxTab")),
                    "created_at": created_ms,
                    "updated_at": _int_or_400(c_item.get("updatedAt") or created_ms, "updatedAt"),
                }
            )

    old_files_to_remove: list[str] = []
    with _db_lock, get_db() as conn:
        if mode == "replace":
            old_files_to_remove = _clear_user_collection(conn, uid)

        existing_box_by_lower: dict[str, int] = {
            str(r["name"]).strip().lower(): int(r["id"])
            for r in conn.execute("SELECT id, name FROM boxes WHERE user_id = ?", (uid,)).fetchall()
        }

        added_src_ids: list[int] = []
        for s in prepared_sources:
            cur = conn.execute(
                "INSERT INTO source_images (user_id, name, mime_type, size, file_path, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                (uid, s["name"], s["mime_type"], s["size"], s["file_path"], s["created_at"]),
            )
            added_src_ids.append(int(cur.lastrowid))

        added_box_ids: list[int] = []
        for b in prepared_boxes:
            key = b["name"].strip().lower()
            if key in existing_box_by_lower:
                added_box_ids.append(existing_box_by_lower[key])
            else:
                cur = conn.execute(
                    "INSERT INTO boxes (user_id, name, created_at, updated_at) VALUES (?, ?, ?, ?)",
                    (uid, b["name"], b["created_at"], b["updated_at"]),
                )
                new_box_id = int(cur.lastrowid)
                existing_box_by_lower[key] = new_box_id
                added_box_ids.append(new_box_id)

        for c in prepared_caps:
            src_id = added_src_ids[c["src_idx"]] if c["src_idx"] is not None else None
            box_id = added_box_ids[c["box_idx"]] if c["box_idx"] is not None else None
            conn.execute(
                """
                INSERT INTO caps (
                    user_id, image_path, image_mime, adjusted_image_path, adjusted_image_mime,
                    brightness, contrast, saturation, temperature, shadows, highlights, colors_json, tags_json,
                    ocr_text, notes, source_image_path, source_image_id, box_id, box_tab,
                    created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    uid,
                    c["image_path"],
                    c["image_mime"],
                    c["adjusted_image_path"],
                    c["adjusted_image_mime"],
                    c["brightness"],
                    c["contrast"],
                    c["saturation"],
                    c["temperature"],
                    c["shadows"],
                    c["highlights"],
                    c["colors_json"],
                    c["tags_json"],
                    c["ocr_text"],
                    c["notes"],
                    c["source_image_path"],
                    src_id,
                    box_id,
                    c["box_tab"],
                    c["created_at"],
                    c["updated_at"],
                ),
            )

    saved.clear()
    for rel_path in old_files_to_remove:
        _delete_media_file(rel_path)

    return {
        "capsCount": len(prepared_caps),
        "boxesCount": len(prepared_boxes),
        "sourceImagesCount": len(prepared_sources),
        "mode": mode,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="Serwer Kapsle i narzędzie kopii zapasowych")
    parser.add_argument(
        "--backup-now",
        action="store_true",
        help="Utwórz od razu archiwum ZIP z bazą i zdjęciami oraz przytnij stare kopie",
    )
    args = parser.parse_args()
    if args.backup_now:
        init_db()
        path = create_backup_zip()
        kept = len(_list_backup_files(BACKUP_DIR))
        size_mb = path.stat().st_size / (1024 * 1024)
        print(f"Kopia zapasowa zapisana: {path} ({size_mb:.2f} MB), liczba kopii w katalogu: {kept}")


if __name__ == "__main__":
    main()
