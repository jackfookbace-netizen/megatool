import os
import json
import ssl
import threading
import urllib.parse

DATA_DIR = "app/data"
os.makedirs(DATA_DIR, exist_ok=True)

_DB_LOCK = threading.Lock()
_TABLE_READY = False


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


def _connect():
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
        timeout=15,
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
    os.makedirs(DATA_DIR, exist_ok=True)
    path = os.path.join(DATA_DIR, filename)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


def save_json_store(filename: str, data) -> bool:
    """Write-through persistence: writes atomically to local app/data/<filename> AND upserts into Neon PostgreSQL if DATABASE_URL is configured."""
    _write_disk_atomic(filename, data)
    if not is_db_enabled():
        return True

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
                    k=filename,
                    p=payload_str,
                )
                return True
            except Exception as e:
                print(f"[storage_service] DB save error for {filename} (attempt {attempt+1}): {e}")
                if attempt == 1:
                    return False
            finally:
                if conn:
                    try:
                        conn.close()
                    except Exception:
                        pass
    return False


def sync_all_from_db_to_disk() -> dict:
    """Hydrate all permanent JSON stores from Neon PostgreSQL onto local app/data/ on server startup."""
    if not is_db_enabled():
        return {"enabled": False, "hydrated": []}

    hydrated = []
    with _DB_LOCK:
        for attempt in range(2):
            conn = None
            try:
                conn = _connect()
                _ensure_table(conn)
                rows = conn.run("SELECT store_key, payload FROM app_json_store")
                for store_key, payload in rows:
                    if not store_key or "/" in store_key or "\\" in store_key:
                        continue
                    try:
                        parsed = json.loads(payload)
                        _write_disk_atomic(store_key, parsed)
                        hydrated.append(store_key)
                    except Exception as pe:
                        print(f"[storage_service] Skip malformed row {store_key}: {pe}")
                print(f"[storage_service] Hydrated {len(hydrated)} stores from Neon PostgreSQL: {hydrated}")
                return {"enabled": True, "hydrated": hydrated}
            except Exception as e:
                print(f"[storage_service] Startup DB hydration error (attempt {attempt+1}): {e}")
                if attempt == 1:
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
        return {"connected": False, "mode": "local_disk_only", "stores": []}
    conn = None
    try:
        conn = _connect()
        _ensure_table(conn)
        rows = conn.run("SELECT store_key, LENGTH(payload), updated_at::text FROM app_json_store ORDER BY store_key")
        return {
            "connected": True,
            "mode": "neon_postgresql",
            "stores": [{"key": r[0], "bytes": r[1], "updated_at": r[2]} for r in rows],
        }
    except Exception as e:
        return {"connected": False, "mode": "neon_postgresql", "error": str(e)}
    finally:
        if conn:
            try:
                conn.close()
            except Exception:
                pass
