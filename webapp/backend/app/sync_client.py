import datetime as dt
import hashlib
import json
import threading
import urllib.error
import urllib.parse
import urllib.request
import uuid

from . import config, db
from .timeutil import iso, now_utc

_PUSH_LOCK = threading.Lock()


def _generation() -> str:
    gen = db.get_meta("sync_generation")
    if not gen:
        gen = uuid.uuid4().hex
        db.set_meta("sync_generation", gen)
    return gen


def bootstrap_outbox_if_needed(days_back: int = 30) -> int:
    if db.get_meta("sync_bootstrapped") == "1":
        return 0
    cutoff = iso(now_utc() - dt.timedelta(days=days_back))
    seeded = 0
    with db.Tx():
        if db.get_meta("sync_bootstrapped") == "1":
            return 0
        # 仅在 outbox 尚无事件记录时补录存量本地数据，避免与触发器重复
        existing = db.q1("SELECT COUNT(*) AS n FROM sync_outbox")["n"]
        if existing == 0:
            rows = db.q(
                "SELECT id, source_key, event_key, event_type, occurred_at, observed_at, day_key, payload, created_at "
                "FROM source_events WHERE device_id='local' AND occurred_at >= ? ORDER BY id",
                (cutoff,),
            )
            for r in rows:
                body = json.dumps({
                    "id": r["id"],
                    "source_key": r["source_key"],
                    "event_key": r["event_key"],
                    "event_type": r["event_type"],
                    "occurred_at": r["occurred_at"],
                    "observed_at": r["observed_at"],
                    "day_key": r["day_key"],
                    "payload": r["payload"],
                }, ensure_ascii=False)
                db.ex(
                    "INSERT INTO sync_outbox(op, entity, source_key, event_key, payload_json, created_at) "
                    "VALUES('upsert', 'event', ?, ?, ?, ?)",
                    (r["source_key"], r["event_key"], body, r["observed_at"] or r["created_at"]),
                )
                seeded += 1
            caps = db.q(
                "SELECT id, captured_at, monitor, app, window, image, text, engine, ocr_ms, error, capture_id "
                "FROM screen_captures WHERE device_id='local' AND captured_at >= ? ORDER BY id",
                (cutoff,),
            )
            for c in caps:
                cid = c["capture_id"]
                if not cid:
                    cid = hashlib.sha256(f"{c['id']}|{c['captured_at']}|{c['monitor']}".encode()).hexdigest()[:16]
                    db.ex("UPDATE screen_captures SET capture_id=? WHERE id=?", (cid, c["id"]))
                body = json.dumps({
                    "capture_id": cid,
                    "captured_at": c["captured_at"],
                    "monitor": c["monitor"],
                    "app": c["app"],
                    "window": c["window"],
                    "image": c["image"],
                    "text": c["text"],
                    "engine": c["engine"],
                    "ocr_ms": c["ocr_ms"],
                    "error": c["error"],
                }, ensure_ascii=False)
                db.ex(
                    "INSERT INTO sync_outbox(op, entity, source_key, event_key, payload_json, created_at) "
                    "VALUES('upsert', 'capture', 'screen_captures', ?, ?, ?)",
                    (cid, body, c["captured_at"]),
                )
                seeded += 1
        db.set_meta("sync_bootstrapped", "1")
    return seeded


def _http_post(url: str, body: bytes, headers: dict, timeout: float) -> tuple[int, dict]:
    hdrs = {"User-Agent": "ai-work-journal-sync/1.0", **headers}
    req = urllib.request.Request(url, data=body, headers=hdrs, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8", "replace")
        try:
            detail = json.loads(raw)
        except ValueError:
            detail = {"detail": raw[:300]}
        return e.code, detail


def _upload_capture_image(base_url: str, token: str, data: dict, timeout: float) -> None:
    rel = data.get("image")
    cid = data.get("capture_id")
    cap_at = data.get("captured_at")
    if not rel or not cid or not cap_at:
        return
    p = config.CAPTURE_DIR / rel
    if not p.is_file():
        return
    raw = p.read_bytes()
    if not raw:
        return
    sha = hashlib.sha256(raw).hexdigest()
    qs = urllib.parse.urlencode({"capture_id": cid, "captured_at": cap_at})
    url = f"{base_url}/api/v1/sync/capture-image?{qs}"
    status, resp = _http_post(
        url,
        raw,
        {
            "Content-Type": "image/jpeg",
            "X-Sync-Token": token,
            "X-Content-SHA256": sha,
        },
        timeout,
    )
    if status != 200:
        raise RuntimeError(f"capture image upload failed HTTP {status}: {resp}")


def _send_chunk(base_url: str, token: str, generation: str, chunk: list[dict],
                include_images: bool, timeout: float) -> dict:
    if include_images:
        for item in chunk:
            if item["entity"] == "capture" and item["op"] == "upsert":
                _upload_capture_image(base_url, token, item["data"], timeout)

    payload = {
        "schema_version": 1,
        "generation": generation,
        "from_seq": chunk[0]["seq"],
        "to_seq": chunk[-1]["seq"],
        "items": chunk,
    }
    raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    status, resp = _http_post(
        f"{base_url}/api/v1/sync/push",
        raw,
        {"Content-Type": "application/json", "X-Sync-Token": token},
        timeout,
    )
    if status == 413 and len(chunk) > 1:
        mid = len(chunk) // 2
        _send_chunk(base_url, token, generation, chunk[:mid], include_images, timeout)
        return _send_chunk(base_url, token, generation, chunk[mid:], include_images, timeout)
    if status != 200:
        raise RuntimeError(f"sync push failed HTTP {status}: {resp}")
    return resp


def push_pending() -> dict:
    base_url = (config.SYNC.get("push_url") or "").rstrip("/")
    token = config.SYNC_TOKEN
    if not base_url or not token:
        return {"ok": True, "skipped": "sync not configured", "pushed": 0}
    if not _PUSH_LOCK.acquire(blocking=False):
        return {"ok": True, "skipped": "push already running", "pushed": 0}
    try:
        bootstrap_outbox_if_needed()
        generation = _generation()
        batch_size = max(1, min(int(config.SYNC.get("batch_size", 200)), 500))
        include_images = bool(config.SYNC.get("include_images", True))
        timeout = float(config.SYNC.get("timeout", 30))
        last_seq = int(db.get_meta("sync_pushed_seq") or 0)
        total_pushed = 0
        batches = 0

        while True:
            rows = db.q(
                "SELECT seq, op, entity, source_key, event_key, payload_json "
                "FROM sync_outbox WHERE seq > ? ORDER BY seq LIMIT ?",
                (last_seq, batch_size),
            )
            if not rows:
                break
            chunk = [
                {
                    "seq": r["seq"],
                    "op": r["op"],
                    "entity": r["entity"],
                    "data": json.loads(r["payload_json"]) if r["payload_json"] else {},
                }
                for r in rows
            ]
            ack = _send_chunk(base_url, token, generation, chunk, include_images, timeout)
            acked_seq = int(ack.get("acked_seq") or chunk[-1]["seq"])
            db.set_meta("sync_pushed_seq", str(acked_seq))
            last_seq = acked_seq
            total_pushed += len(chunk)
            batches += 1

        if total_pushed:
            db.ex("DELETE FROM sync_outbox WHERE seq <= ? AND seq < (SELECT COALESCE(MAX(seq),0) - 2000 FROM sync_outbox)", (last_seq,))
            db.log_sync("sync:push", total_pushed, f"batches={batches} seq={last_seq}")
        return {"ok": True, "pushed": total_pushed, "batches": batches, "acked_seq": last_seq}
    finally:
        _PUSH_LOCK.release()
