"""SQLite (WAL) with simple schema migrations keyed by meta.user_version."""
import sqlite3
import threading
from pathlib import Path

from . import config
from .timeutil import now_iso

_LOCAL = threading.local()
_LOCK = threading.Lock()
SCHEMA = (Path(__file__).parent.parent / "schema.sql").read_text(encoding="utf-8")


def connect() -> sqlite3.Connection:
    conn = getattr(_LOCAL, "conn", None)
    if conn is None:
        config.DB_PATH.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(config.DB_PATH), timeout=30, isolation_level=None,
                               check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA busy_timeout=15000")
        conn.execute("PRAGMA foreign_keys=ON")
        _LOCAL.conn = conn
        migrate(conn)
    return conn


def migrate(conn: sqlite3.Connection) -> None:
    with _LOCK:
        v = conn.execute("PRAGMA user_version").fetchone()[0]
        if v < 1:
            # executescript manages its own transactions; script is idempotent
            conn.executescript(SCHEMA)
            conn.execute("PRAGMA user_version = 1")
        if v < 2:
            cols = {r[1] for r in conn.execute("PRAGMA table_info(agent_sessions)")}
            if "project_label" not in cols:
                conn.execute("ALTER TABLE agent_sessions ADD COLUMN project_label TEXT")
            conn.execute("PRAGMA user_version = 2")
        if v < 3:
            # semantic labels for window titles that carry no keyword/path evidence
            conn.execute("""CREATE TABLE IF NOT EXISTS llm_title_labels (
                key TEXT PRIMARY KEY,          -- sha1(app \\n cleaned title)
                app TEXT, title TEXT,
                project TEXT,                  -- NULL = model found no project
                confidence REAL, why TEXT, model TEXT,
                projects_sig TEXT NOT NULL,    -- project set the answer was given against
                created_at TEXT NOT NULL)""")
            conn.execute("PRAGMA user_version = 3")
        if v < 4:
            # "问 AI" conversations; messages keep the full OpenAI turn (incl. tool calls)
            conn.execute("""CREATE TABLE IF NOT EXISTS chat_threads (
                id INTEGER PRIMARY KEY AUTOINCREMENT, title TEXT,
                created_at TEXT NOT NULL, updated_at TEXT NOT NULL)""")
            conn.execute("""CREATE TABLE IF NOT EXISTS chat_messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                thread_id INTEGER NOT NULL REFERENCES chat_threads(id) ON DELETE CASCADE,
                turn INTEGER NOT NULL,         -- one user question + everything it caused
                role TEXT NOT NULL, body TEXT NOT NULL, created_at TEXT NOT NULL)""")
            conn.execute("CREATE INDEX IF NOT EXISTS chat_messages_thread ON chat_messages(thread_id, id)")
            conn.execute("PRAGMA user_version = 4")
        if v < 5:
            # built-in screen sampler (app/capture.py): one row per monitor screenshot
            conn.execute("""CREATE TABLE IF NOT EXISTS screen_captures (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                captured_at TEXT NOT NULL,     -- UTC iso
                monitor INTEGER NOT NULL, app TEXT, window TEXT,
                image TEXT,                    -- path relative to config.CAPTURE_DIR
                text TEXT, engine TEXT, ocr_ms INTEGER, error TEXT)""")
            conn.execute("CREATE INDEX IF NOT EXISTS screen_captures_at ON screen_captures(captured_at)")
            # API OCR of screenpipe frames (reocr_screenpipe), keyed by the frame file
            conn.execute("""CREATE TABLE IF NOT EXISTS ocr_cache (
                key TEXT PRIMARY KEY, engine TEXT, text TEXT, created_at TEXT NOT NULL)""")
            conn.execute("PRAGMA user_version = 5")

        if v < 6:
            conn.execute("CREATE INDEX IF NOT EXISTS idx_links_event ON session_event_links(event_id)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_events_source_file ON source_events(source_key, json_extract(payload,'$.file'), occurred_at)")
            conn.execute("PRAGMA user_version = 6")
        if v < 7:
            conn.execute("CREATE INDEX IF NOT EXISTS idx_events_native_part ON source_events(source_key, json_extract(payload,'$.native_event_id'))")
            conn.execute("PRAGMA user_version = 7")
        if v < 8:
            _migrate_v8(conn)
            conn.execute("PRAGMA user_version = 8")


def _col_names(conn: sqlite3.Connection, table: str) -> set[str]:
    return {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}


def _migrate_v8(conn: sqlite3.Connection) -> None:
    """Multi-device incremental sync schema: device_id, durable revisions,
    transactional sender outbox triggers, and receiver checkpoints."""
    ev_cols = _col_names(conn, "source_events")
    if "device_id" not in ev_cols:
        conn.execute("ALTER TABLE source_events ADD COLUMN device_id TEXT NOT NULL DEFAULT 'local'")
    if "origin_seq" not in ev_cols:
        conn.execute("ALTER TABLE source_events ADD COLUMN origin_seq INTEGER")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_events_device_source ON source_events(device_id, source_key, day_key)")

    sess_cols = _col_names(conn, "agent_sessions")
    if "device_id" not in sess_cols:
        conn.execute("ALTER TABLE agent_sessions ADD COLUMN device_id TEXT NOT NULL DEFAULT 'local'")
    if "last_seen_at" not in sess_cols:
        conn.execute("ALTER TABLE agent_sessions ADD COLUMN last_seen_at TEXT")
    if "rev" not in sess_cols:
        conn.execute("ALTER TABLE agent_sessions ADD COLUMN rev INTEGER NOT NULL DEFAULT 1")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_sessions_device ON agent_sessions(device_id, source, status)")

    cap_cols = _col_names(conn, "screen_captures")
    if "device_id" not in cap_cols:
        conn.execute("ALTER TABLE screen_captures ADD COLUMN device_id TEXT NOT NULL DEFAULT 'local'")
    if "capture_id" not in cap_cols:
        conn.execute("ALTER TABLE screen_captures ADD COLUMN capture_id TEXT")
    conn.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_captures_device_cid "
        "ON screen_captures(device_id, capture_id) WHERE capture_id IS NOT NULL"
    )

    conn.execute("""CREATE TABLE IF NOT EXISTS day_revisions (
        day_key TEXT PRIMARY KEY,
        rev INTEGER NOT NULL DEFAULT 1,
        updated_at TEXT NOT NULL)""")

    conn.execute("""CREATE TABLE IF NOT EXISTS sync_outbox (
        seq INTEGER PRIMARY KEY AUTOINCREMENT,
        op TEXT NOT NULL,
        entity TEXT NOT NULL,
        source_key TEXT NOT NULL,
        event_key TEXT NOT NULL,
        payload_json TEXT,
        created_at TEXT NOT NULL)""")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_outbox_entity ON sync_outbox(entity, seq)")

    conn.execute("""CREATE TABLE IF NOT EXISTS sync_receivers (
        device_id TEXT PRIMARY KEY,
        generation TEXT NOT NULL,
        last_seq INTEGER NOT NULL DEFAULT 0,
        last_push_at TEXT NOT NULL,
        stats_json TEXT)""")

    # Transactional sender change log triggers: capture every local insert/update/delete.
    # Remote imports write device_id != 'local', so they never echo back into sync_outbox.
    conn.executescript("""
        CREATE TRIGGER IF NOT EXISTS trg_events_outbox_ins
        AFTER INSERT ON source_events
        WHEN NEW.device_id = 'local'
        BEGIN
            INSERT INTO sync_outbox(op, entity, source_key, event_key, payload_json, created_at)
            VALUES('upsert', 'event', NEW.source_key, NEW.event_key,
                   json_object(
                       'id', NEW.id,
                       'source_key', NEW.source_key,
                       'event_key', NEW.event_key,
                       'event_type', NEW.event_type,
                       'occurred_at', NEW.occurred_at,
                       'observed_at', NEW.observed_at,
                       'day_key', NEW.day_key,
                       'payload', NEW.payload
                   ),
                   COALESCE(NEW.observed_at, NEW.created_at));
        END;

        CREATE TRIGGER IF NOT EXISTS trg_events_outbox_upd
        AFTER UPDATE ON source_events
        WHEN NEW.device_id = 'local' AND (
            NEW.payload IS NOT OLD.payload
            OR NEW.occurred_at IS NOT OLD.occurred_at
            OR NEW.day_key IS NOT OLD.day_key
            OR NEW.event_type IS NOT OLD.event_type
        )
        BEGIN
            INSERT INTO sync_outbox(op, entity, source_key, event_key, payload_json, created_at)
            VALUES('upsert', 'event', NEW.source_key, NEW.event_key,
                   json_object(
                       'id', NEW.id,
                       'source_key', NEW.source_key,
                       'event_key', NEW.event_key,
                       'event_type', NEW.event_type,
                       'occurred_at', NEW.occurred_at,
                       'observed_at', NEW.observed_at,
                       'day_key', NEW.day_key,
                       'payload', NEW.payload
                   ),
                   COALESCE(NEW.observed_at, NEW.created_at));
        END;

        CREATE TRIGGER IF NOT EXISTS trg_events_outbox_del
        AFTER DELETE ON source_events
        WHEN OLD.device_id = 'local'
        BEGIN
            INSERT INTO sync_outbox(op, entity, source_key, event_key, payload_json, created_at)
            VALUES('delete', 'event', OLD.source_key, OLD.event_key,
                   json_object(
                       'source_key', OLD.source_key,
                       'event_key', OLD.event_key,
                       'event_type', OLD.event_type,
                       'day_key', OLD.day_key,
                       'file', json_extract(OLD.payload, '$.file')
                   ),
                   OLD.created_at);
        END;

        CREATE TRIGGER IF NOT EXISTS trg_captures_outbox_ins
        AFTER INSERT ON screen_captures
        WHEN NEW.device_id = 'local' AND NEW.capture_id IS NOT NULL
        BEGIN
            INSERT INTO sync_outbox(op, entity, source_key, event_key, payload_json, created_at)
            VALUES('upsert', 'capture', 'screen_captures', NEW.capture_id,
                   json_object(
                       'capture_id', NEW.capture_id,
                       'captured_at', NEW.captured_at,
                       'monitor', NEW.monitor,
                       'app', NEW.app,
                       'window', NEW.window,
                       'image', NEW.image,
                       'text', NEW.text,
                       'engine', NEW.engine,
                       'ocr_ms', NEW.ocr_ms,
                       'error', NEW.error
                   ),
                   NEW.captured_at);
        END;
    """)


def bump_day_revisions(days) -> None:
    """Increment durable day revision counters inside the current transaction."""
    ts = now_iso()
    for d in sorted({x for x in days if x}):
        ex("INSERT INTO day_revisions(day_key, rev, updated_at) VALUES(?, 1, ?) "
           "ON CONFLICT(day_key) DO UPDATE SET rev = rev + 1, updated_at = excluded.updated_at",
           (d, ts))


def day_revision(day_key: str) -> int:
    row = q1("SELECT rev FROM day_revisions WHERE day_key=?", (day_key,))
    return int(row["rev"]) if row else 0


def q(sql, params=()):
    return connect().execute(sql, params).fetchall()


def q1(sql, params=()):
    return connect().execute(sql, params).fetchone()


def ex(sql, params=()):
    return connect().execute(sql, params)


class Tx:
    """Immediate write transaction; nested calls join the outer one."""

    def __enter__(self):
        conn = connect()
        self.depth = getattr(_LOCAL, "tx_depth", 0)
        if self.depth == 0:
            conn.execute("BEGIN IMMEDIATE")
        _LOCAL.tx_depth = self.depth + 1
        return conn

    def __exit__(self, et, ev, tb):
        conn = connect()
        _LOCAL.tx_depth = self.depth
        if self.depth == 0:
            if et is None:
                conn.execute("COMMIT")
            else:
                conn.execute("ROLLBACK")
        return False


def get_meta(key, default=None):
    row = q1("SELECT value FROM meta WHERE key=?", (key,))
    return row["value"] if row else default


def set_meta(key, value):
    ex("INSERT INTO meta(key,value) VALUES(?,?) "
       "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, str(value)))


def log_sync(source_key, new_events, detail=None):
    ex("INSERT INTO sync_log(at, source_key, new_events, detail) VALUES(?,?,?,?)",
       (now_iso(), source_key, new_events, detail))
