import json
import logging
import os
import sqlite3
import threading
import time
from typing import Any, Dict, List, Optional, Tuple

import requests

logger = logging.getLogger("skywatch.netclient")

DEFAULT_CONNECT_TIMEOUT = 10
DEFAULT_READ_TIMEOUT = 30
DEFAULT_IMAGE_READ_TIMEOUT = 45
MAX_METEO_QUEUE_ROWS = 5000
MAX_IMAGE_QUEUE_ROWS = 100
DEFAULT_BATCH_SIZE = 50


def load_api_token(config: Optional[Dict[str, Any]] = None) -> Optional[str]:
    env_token = os.environ.get("SKYWATCH_API_TOKEN", "").strip()
    if env_token:
        return env_token

    token_file = None
    if isinstance(config, dict):
        auth_cfg = config.get("auth")
        if isinstance(auth_cfg, dict):
            token_file = auth_cfg.get("tokenFile")
        if not token_file:
            token_file = config.get("tokenFile")

    candidates = [p for p in [token_file, "/etc/skywatch/token"] if p]
    for path in candidates:
        try:
            if os.path.isfile(path):
                with open(path, "rt", encoding="utf-8") as fh:
                    val = fh.read().strip()
                if val:
                    return val
        except OSError as exc:
            logger.warning("Unable to read token file %s: %s", path, exc)
    return None


class OfflineQueue:
    """Crash-safe SQLite WAL offline queue for meteo batches and pending image uploads."""

    def __init__(self, db_path: str):
        self.db_path = db_path
        self._lock = threading.Lock()
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=15)
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        return conn

    def _init_db(self) -> None:
        parent = os.path.dirname(os.path.abspath(self.db_path))
        if parent:
            os.makedirs(parent, exist_ok=True)
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS meteo_queue (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    created_at REAL NOT NULL,
                    payload TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS image_queue (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    created_at REAL NOT NULL,
                    web_filename TEXT NOT NULL,
                    upload_url TEXT NOT NULL,
                    meta_url TEXT NOT NULL,
                    meta_payload TEXT NOT NULL,
                    image_uploaded INTEGER NOT NULL DEFAULT 0
                )
                """
            )

    def enqueue_meteo(self, row: Dict[str, Any]) -> None:
        serialized = json.dumps(row)
        now = time.time()
        with self._lock, self._connect() as conn:
            conn.execute(
                "INSERT INTO meteo_queue (created_at, payload) VALUES (?, ?)",
                (now, serialized),
            )
            # Enforce hard cap so extended outages never exhaust SD card space
            conn.execute(
                """
                DELETE FROM meteo_queue
                WHERE id NOT IN (
                    SELECT id FROM meteo_queue ORDER BY id DESC LIMIT ?
                )
                """,
                (MAX_METEO_QUEUE_ROWS,),
            )

    def migrate_legacy_ndjson(self, legacy_path: str) -> int:
        if not legacy_path or not os.path.isfile(legacy_path):
            return 0
        migrated = 0
        try:
            with open(legacy_path, "rt", encoding="utf-8", errors="replace") as fh:
                for line in fh:
                    stripped = line.strip()
                    if not stripped:
                        continue
                    try:
                        parsed = json.loads(stripped)
                        if isinstance(parsed, dict):
                            self.enqueue_meteo(parsed)
                            migrated += 1
                    except json.JSONDecodeError:
                        logger.warning("Skipping corrupted legacy queue line in %s", legacy_path)
            os.remove(legacy_path)
            logger.info("Migrated %d legacy queued readings from %s", migrated, legacy_path)
        except OSError as exc:
            logger.warning("Failed to migrate legacy queue %s: %s", legacy_path, exc)
        return migrated

    def peek_meteo_batch(self, limit: int = DEFAULT_BATCH_SIZE) -> List[Tuple[int, Dict[str, Any]]]:
        with self._lock, self._connect() as conn:
            cursor = conn.execute(
                "SELECT id, payload FROM meteo_queue ORDER BY id ASC LIMIT ?",
                (limit,),
            )
            rows = cursor.fetchall()
        results: List[Tuple[int, Dict[str, Any]]] = []
        bad_ids: List[int] = []
        for row_id, payload in rows:
            try:
                results.append((row_id, json.loads(payload)))
            except json.JSONDecodeError:
                bad_ids.append(row_id)
        if bad_ids:
            self.delete_meteo_ids(bad_ids)
        return results

    def delete_meteo_ids(self, ids: List[int]) -> None:
        if not ids:
            return
        placeholders = ",".join("?" for _ in ids)
        with self._lock, self._connect() as conn:
            conn.execute(f"DELETE FROM meteo_queue WHERE id IN ({placeholders})", ids)

    def meteo_count(self) -> int:
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT COUNT(*) FROM meteo_queue").fetchone()
            return int(row[0]) if row else 0

    def enqueue_image(
        self,
        web_filename: str,
        upload_url: str,
        meta_url: str,
        meta_payload: Dict[str, Any],
        image_uploaded: bool = False,
    ) -> None:
        now = time.time()
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO image_queue (created_at, web_filename, upload_url, meta_url, meta_payload, image_uploaded)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (now, web_filename, upload_url, meta_url, json.dumps(meta_payload), 1 if image_uploaded else 0),
            )
            conn.execute(
                """
                DELETE FROM image_queue
                WHERE id NOT IN (
                    SELECT id FROM image_queue ORDER BY id DESC LIMIT ?
                )
                """,
                (MAX_IMAGE_QUEUE_ROWS,),
            )

    def peek_images(self, limit: int = 5) -> List[Dict[str, Any]]:
        with self._lock, self._connect() as conn:
            cursor = conn.execute(
                """
                SELECT id, created_at, web_filename, upload_url, meta_url, meta_payload, image_uploaded
                FROM image_queue
                ORDER BY id ASC
                LIMIT ?
                """,
                (limit,),
            )
            rows = cursor.fetchall()
        items = []
        for r in rows:
            try:
                meta = json.loads(r[5])
            except json.JSONDecodeError:
                meta = {}
            items.append(
                {
                    "id": r[0],
                    "created_at": r[1],
                    "web_filename": r[2],
                    "upload_url": r[3],
                    "meta_url": r[4],
                    "meta_payload": meta,
                    "image_uploaded": bool(r[6]),
                }
            )
        return items

    def mark_image_uploaded(self, row_id: int) -> None:
        with self._lock, self._connect() as conn:
            conn.execute("UPDATE image_queue SET image_uploaded = 1 WHERE id = ?", (row_id,))

    def delete_image_id(self, row_id: int) -> None:
        with self._lock, self._connect() as conn:
            conn.execute("DELETE FROM image_queue WHERE id = ?", (row_id,))


class NetClient:
    """Reusable HTTP session with timeouts, optional Bearer token auth, and backoff."""

    def __init__(
        self,
        token: Optional[str] = None,
        connect_timeout: float = DEFAULT_CONNECT_TIMEOUT,
        read_timeout: float = DEFAULT_READ_TIMEOUT,
        image_read_timeout: float = DEFAULT_IMAGE_READ_TIMEOUT,
        session: Optional[requests.Session] = None,
    ):
        self.token = token
        self.connect_timeout = connect_timeout
        self.read_timeout = read_timeout
        self.image_read_timeout = image_read_timeout
        self.session = session if session is not None else requests.Session()
        self._lock = threading.Lock()
        self.session.headers.update({"User-Agent": "skyWATCH-client/2.0"})
        if self.token:
            self.session.headers.update({"Authorization": f"Bearer {self.token}"})

    def close(self) -> None:
        try:
            self.session.close()
        except Exception:
            pass

    def post_json(self, url: str, payload: Any, retries: int = 2) -> bool:
        delay = 1.0
        for attempt in range(retries + 1):
            try:
                with self._lock:
                    resp = self.session.post(
                        url,
                        json=payload,
                        timeout=(self.connect_timeout, self.read_timeout),
                    )
                try:
                    if resp.status_code == 200:
                        try:
                            body = resp.json()
                            if body.get("status") == "OK":
                                return True
                            logger.warning("Server returned non-OK JSON from %s: %s", url, body)
                        except ValueError:
                            return True
                    else:
                        logger.warning("POST %s failed with HTTP %d: %s", url, resp.status_code, resp.text[:200])
                        if 400 <= resp.status_code < 500 and resp.status_code != 429:
                            return False
                finally:
                    resp.close()
            except requests.RequestException as exc:
                logger.warning("POST %s attempt %d error: %s", url, attempt + 1, exc)

            if attempt < retries:
                time.sleep(delay)
                delay = min(delay * 2.0, 8.0)
        return False

    def post_form(self, url: str, data: Dict[str, Any], retries: int = 2) -> bool:
        delay = 1.0
        for attempt in range(retries + 1):
            try:
                with self._lock:
                    resp = self.session.post(
                        url,
                        data=data,
                        timeout=(self.connect_timeout, self.read_timeout),
                    )
                try:
                    if resp.status_code == 200:
                        text = resp.text.strip()
                        if text == "SUCCESS":
                            return True
                        try:
                            if resp.json().get("status") == "OK":
                                return True
                        except ValueError:
                            pass
                    logger.warning("POST form %s returned HTTP %d: %s", url, resp.status_code, resp.text[:200])
                    if 400 <= resp.status_code < 500 and resp.status_code != 429:
                        return False
                finally:
                    resp.close()
            except requests.RequestException as exc:
                logger.warning("POST form %s attempt %d error: %s", url, attempt + 1, exc)

            if attempt < retries:
                time.sleep(delay)
                delay = min(delay * 2.0, 8.0)
        return False

    def upload_image(self, image_path: str, url: str, retries: int = 2) -> bool:
        if not os.path.isfile(image_path):
            logger.error("Image file does not exist for upload: %s", image_path)
            return False

        ext = os.path.splitext(image_path)[1].lower()
        mime = "image/png" if ext == ".png" else "image/jpeg"
        filename = os.path.basename(image_path)

        delay = 1.0
        for attempt in range(retries + 1):
            try:
                with open(image_path, "rb") as fh:
                    files = {"camera": (filename, fh, mime)}
                    with self._lock:
                        resp = self.session.post(
                            url,
                            files=files,
                            timeout=(self.connect_timeout, self.image_read_timeout),
                        )
                try:
                    if resp.status_code == 200:
                        logger.info("Uploaded image %s -> %s", filename, url)
                        return True
                    logger.warning(
                        "Image upload %s -> %s failed HTTP %d: %s",
                        filename,
                        url,
                        resp.status_code,
                        resp.text[:200],
                    )
                    if 400 <= resp.status_code < 500 and resp.status_code != 429:
                        return False
                finally:
                    resp.close()
            except (requests.RequestException, OSError) as exc:
                logger.warning("Image upload %s attempt %d error: %s", filename, attempt + 1, exc)

            if attempt < retries:
                time.sleep(delay)
                delay = min(delay * 2.0, 8.0)
        return False


def default_queue_db_path(config: Optional[Dict[str, Any]] = None) -> str:
    if isinstance(config, dict):
        qpath = config.get("queueDbPath")
        if qpath:
            return qpath
    preferred_dir = "/var/lib/skywatch"
    if os.path.isdir(preferred_dir) and os.access(preferred_dir, os.W_OK):
        return os.path.join(preferred_dir, "queue.db")
    fallback_dir = "/var/log/skywatch"
    if os.path.isdir(fallback_dir) and os.access(fallback_dir, os.W_OK):
        return os.path.join(fallback_dir, "queue.db")
    return "/tmp/skywatch_queue.db"
