import os
import json
import ssl
import time
import uuid
import logging
import threading
import urllib.parse

logger = logging.getLogger(__name__)

DATA_DIR = "app/data"
os.makedirs(DATA_DIR, exist_ok=True)

_DB_LOCK = threading.Lock()
_TABLE_READY = False
_DB_HYDRATION_OK = False
_DB_HYDRATED_URL = ""
_STORE_LOCKS = {}
_STORE_LOCKS_GUARD = threading.Lock()


def get_store_lock(filename: str) -> threading.RLock:
    """Returns a per-store re-entrant lock to serialize read-modify-write on each JSON file."""
    key = os.path.basename(filename or "")
    with _STORE_LOCKS_GUARD:
        lock = _STORE_LOCKS.get(key)
        if lock is None:
            lock = threading.RLock()
            _STORE_LOCKS[key] = lock
        return lock


def is_hydration_ok() -> bool:
    """Returns True when DB hydration completed (or when DB is disabled)."""
    if not is_db_enabled():
        return True
    return _DB_HYDRATION_OK and _DB_HYDRATED_URL == _get_db_url()


def _get_db_url() -> str:
    raw = (os.environ.get("DATABASE_URL") or "").strip()
    if raw.lower().startswith("psql "):
        raw = raw[5:].strip()
    if (raw.startswith("'") and raw.endswith("'")) or (raw.startswith('"') and raw.endswith('"')):
        raw = raw[1:-1].strip()
    return raw


def is_db_enabled() -> bool:
    url = _get_db_url()
    return url.startswith("postgres://") or url.startswith("postgresql://")


def _connect(timeout: int = 20):
    import pg8000.native
    raw_url = _get_db_url()
    if raw_url.startswith("postgres://"):
        raw_url = "postgresql://" + raw_url[len("postgres://"):]
    parsed = urllib.parse.urlparse(raw_url)
    qs = urllib.parse.parse_qs(parsed.query)

    host = parsed.hostname or "localhost"
    port = int(parsed.port or 5432)
    database = (parsed.path or "/").lstrip("/") or "neondb"
    user = urllib.parse.unquote(parsed.username or "")
    password = urllib.parse.unquote(parsed.password or "")

    sslmode = (qs.get("sslmode") or ["require"])[0].lower()
    ssl_ctx = None
    if sslmode != "disable":
        ssl_ctx = ssl.create_default_context()

    return pg8000.native.Connection(
        user=user,
        password=password,
        host=host,
        port=port,
        database=database,
        ssl_context=ssl_ctx,
        timeout=timeout,
    )


def _ensure_table(conn):
    global _TABLE_READY
    if _TABLE_READY:
        return
    conn.run(
        """
        CREATE TABLE IF NOT EXISTS app_json_store (
            store_key TEXT PRIMARY KEY,
            payload TEXT NOT NULL,
            updated_at TIMESTAMPTZ DEFAULT NOW()
        )
        """
    )
    _TABLE_READY = True


def _write_disk_atomic(filename: str, data):
    safe_name = os.path.basename(filename)
    if not safe_name or safe_name != filename or ".." in safe_name:
        raise ValueError(f"Invalid store filename: {filename!r}")
    os.makedirs(DATA_DIR, exist_ok=True)
    path = os.path.join(DATA_DIR, safe_name)
    tmp = f"{path}.{os.getpid()}.{threading.get_ident()}.{uuid.uuid4().hex[:6]}.tmp"
    with get_store_lock(safe_name):
        try:
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, indent=2)
            os.replace(tmp, path)
        finally:
            if os.path.exists(tmp):
                try:
                    os.remove(tmp)
                except OSError:
                    pass


def load_json_store(filename: str, default=None, raise_on_corrupt: bool = False):
    """Safely loads a JSON store under its per-store lock.
    Returns `default` ONLY when the file does not exist (or when corrupt and raise_on_corrupt=False).
    When raise_on_corrupt=True, raises ValueError on malformed JSON so callers NEVER overwrite real data with {}."""
    safe_name = os.path.basename(filename)
    path = os.path.join(DATA_DIR, safe_name)
    with get_store_lock(safe_name):
        if not os.path.exists(path):
            return default() if callable(default) else (default if default is not None else {})
        try:
            with open(path, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception as e:
            logger.error("[storage_service] Failed reading %s: %s", safe_name, e)
            print(f"[storage_service] Failed reading {safe_name}: {e}")
            if raise_on_corrupt:
                raise ValueError(f"Corrupted JSON store {safe_name}: {e}") from e
            return default() if callable(default) else (default if default is not None else {})


def save_json_store(filename: str, data) -> bool:
    """Write-through persistence: writes atomically to local app/data/<filename> AND upserts into Neon PostgreSQL if DATABASE_URL is configured."""
    safe_name = os.path.basename(filename)
    if not safe_name or safe_name != filename or ".." in safe_name:
        raise ValueError(f"Invalid store filename: {filename!r}")

    _write_disk_atomic(safe_name, data)
    if not is_db_enabled():
        return True

    # Safety guard (Iron Rule #1): NEVER overwrite production Neon if initial startup hydration failed!
    if not is_hydration_ok():
        msg = (
            f"[storage_service] REFUSED Neon overwrite for {safe_name} because startup DB hydration has not succeeded. "
            "Data saved locally only to protect real shop records on Neon."
        )
        logger.critical(msg)
        print(msg)
        return False

    payload_str = json.dumps(data, ensure_ascii=False)
    with _DB_LOCK:
        for attempt in range(2):
            conn = None
            try:
                conn = _connect()
                _ensure_table(conn)
                conn.run(
                    """
                    INSERT INTO app_json_store (store_key, payload, updated_at)
                    VALUES (:k, :p, NOW())
                    ON CONFLICT (store_key)
                    DO UPDATE SET payload = EXCLUDED.payload, updated_at = NOW()
                    """,
                    k=safe_name,
                    p=payload_str,
                )
                return True
            except Exception as e:
                print(f"[storage_service] DB save error for {safe_name} (attempt {attempt+1}): {e}")
                if attempt == 1:
                    return False
                time.sleep(0.5)
            finally:
                if conn:
                    try:
                        conn.close()
                    except Exception:
                        pass
    return False


def sync_all_from_db_to_disk() -> dict:
    """Hydrate all permanent JSON stores from Neon PostgreSQL onto local app/data/ on server startup."""
    global _DB_HYDRATION_OK, _DB_HYDRATED_URL
    if not is_db_enabled():
        _DB_HYDRATION_OK = True
        _DB_HYDRATED_URL = ""
        return {"enabled": False, "hydrated": []}

    current_url = _get_db_url()
    hydrated = []
    with _DB_LOCK:
        for attempt in range(3):
            conn = None
            try:
                conn = _connect(timeout=20)
                _ensure_table(conn)
                rows = conn.run("SELECT store_key, payload FROM app_json_store")
                hydrated = []
                for store_key, payload in rows:
                    if not store_key or "/" in store_key or "\\" in store_key or ".." in store_key:
                        continue
                    try:
                        parsed = json.loads(payload)
                        _write_disk_atomic(store_key, parsed)
                        hydrated.append(store_key)
                    except Exception as pe:
                        print(f"[storage_service] Skip malformed row {store_key}: {pe}")
                _DB_HYDRATION_OK = True
                _DB_HYDRATED_URL = current_url
                print(f"[storage_service] Hydrated {len(hydrated)} stores from Neon PostgreSQL: {hydrated}")
                return {"enabled": True, "hydrated": hydrated}
            except Exception as e:
                print(f"[storage_service] Startup DB hydration error (attempt {attempt+1}/3): {e}")
                if attempt < 2:
                    time.sleep(1.0 * (attempt + 1))
                else:
                    _DB_HYDRATION_OK = False
                    return {"enabled": True, "error": str(e), "hydrated": hydrated}
            finally:
                if conn:
                    try:
                        conn.close()
                    except Exception:
                        pass
    return {"enabled": True, "hydrated": hydrated}


def get_db_status() -> dict:
    if not is_db_enabled():
        return {"connected": False, "mode": "local_disk_only", "hydration_ok": True, "stores": []}
    conn = None
    try:
        conn = _connect()
        _ensure_table(conn)
        rows = conn.run("SELECT store_key, LENGTH(payload), updated_at::text FROM app_json_store ORDER BY store_key")
        return {
            "connected": True,
            "mode": "neon_postgresql",
            "hydration_ok": is_hydration_ok(),
            "stores": [{"key": r[0], "bytes": r[1], "updated_at": r[2]} for r in rows],
        }
    except Exception as e:
        return {"connected": False, "mode": "neon_postgresql", "hydration_ok": is_hydration_ok(), "error": str(e)}
    finally:
        if conn:
            try:
                conn.close()
            except Exception:
                pass
