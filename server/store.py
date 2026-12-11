"""SQLite store for WeCom KF sync cursors, message dedupe, and sliding-window batches."""

from __future__ import annotations

import json
import sqlite3
import time
from pathlib import Path
from typing import Any


class InboxStore:
    def __init__(self, db_path: Path, merge_window_seconds: int = 20) -> None:
        self.db_path = db_path
        self.merge_window_seconds = merge_window_seconds
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=15.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        return conn

    def _init_db(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS kf_cursors (
                    open_kfid TEXT PRIMARY KEY,
                    cursor TEXT NOT NULL,
                    updated_at REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS seen_messages (
                    msgid TEXT PRIMARY KEY,
                    open_kfid TEXT NOT NULL,
                    created_at REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS batches (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    open_kfid TEXT NOT NULL,
                    external_userid TEXT NOT NULL,
                    markdown TEXT NOT NULL,
                    media_files_json TEXT NOT NULL DEFAULT '[]',
                    senders_json TEXT NOT NULL DEFAULT '[]',
                    message_count INTEGER NOT NULL DEFAULT 0,
                    image_count INTEGER NOT NULL DEFAULT 0,
                    is_read INTEGER NOT NULL DEFAULT 0,
                    force_closed INTEGER NOT NULL DEFAULT 0,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL
                );
                """
            )

    def get_cursor(self, open_kfid: str) -> str:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT cursor FROM kf_cursors WHERE open_kfid = ?",
                (open_kfid,),
            ).fetchone()
            return str(row["cursor"]) if row else ""

    def save_cursor(self, open_kfid: str, cursor: str) -> None:
        if not cursor:
            return
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO kf_cursors (open_kfid, cursor, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(open_kfid) DO UPDATE SET
                    cursor = excluded.cursor,
                    updated_at = excluded.updated_at
                """,
                (open_kfid, cursor, time.time()),
            )

    def mark_message_seen(self, msgid: str, open_kfid: str) -> bool:
        """Return True if this msgid is NEW, False if already processed."""
        if not msgid:
            return True
        with self._connect() as conn:
            cur = conn.execute(
                "INSERT OR IGNORE INTO seen_messages (msgid, open_kfid, created_at) VALUES (?, ?, ?)",
                (msgid, open_kfid, time.time()),
            )
            return cur.rowcount > 0

    def force_close_active_batch(self, external_userid: str) -> None:
        with self._connect() as conn:
            conn.execute(
                "UPDATE batches SET force_closed = 1 WHERE external_userid = ? AND is_read = 0 AND force_closed = 0",
                (external_userid,),
            )

    def ingest_entry(
        self,
        open_kfid: str,
        external_userid: str,
        markdown_chunk: str,
        media_files: list[dict[str, str]],
        senders: list[str],
        message_count: int,
        image_count: int,
        now_ts: float | None = None,
    ) -> tuple[dict[str, Any], bool]:
        """
        Insert or append into an active unread batch within `merge_window_seconds`.
        Returns (batch_dict, is_appended).
        """
        now = now_ts if now_ts is not None else time.time()
        with self._connect() as conn:
            candidate = conn.execute(
                """
                SELECT * FROM batches
                WHERE external_userid = ? AND is_read = 0 AND force_closed = 0
                ORDER BY id DESC LIMIT 1
                """,
                (external_userid,),
            ).fetchone()

            if candidate and (now - float(candidate["updated_at"])) <= self.merge_window_seconds:
                batch_id = int(candidate["id"])
                merged_md = f"{candidate['markdown']}\n\n{markdown_chunk}".strip()
                existing_media = json.loads(candidate["media_files_json"])
                existing_media.extend(media_files)
                existing_senders = json.loads(candidate["senders_json"])
                for s in senders:
                    if s not in existing_senders:
                        existing_senders.append(s)
                new_msg_count = int(candidate["message_count"]) + message_count
                new_img_count = int(candidate["image_count"]) + image_count

                conn.execute(
                    """
                    UPDATE batches
                    SET markdown = ?, media_files_json = ?, senders_json = ?,
                        message_count = ?, image_count = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (
                        merged_md,
                        json.dumps(existing_media, ensure_ascii=False),
                        json.dumps(existing_senders, ensure_ascii=False),
                        new_msg_count,
                        new_img_count,
                        now,
                        batch_id,
                    ),
                )
                row = conn.execute("SELECT * FROM batches WHERE id = ?", (batch_id,)).fetchone()
                return self._row_to_dict(row), True

            cur = conn.execute(
                """
                INSERT INTO batches (
                    open_kfid, external_userid, markdown, media_files_json, senders_json,
                    message_count, image_count, is_read, force_closed, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 0, 0, ?, ?)
                """,
                (
                    open_kfid,
                    external_userid,
                    markdown_chunk.strip(),
                    json.dumps(media_files, ensure_ascii=False),
                    json.dumps(senders, ensure_ascii=False),
                    message_count,
                    image_count,
                    now,
                    now,
                ),
            )
            batch_id = int(cur.lastrowid)
            row = conn.execute("SELECT * FROM batches WHERE id = ?", (batch_id,)).fetchone()
            return self._row_to_dict(row), False

    def wipe_all_data(self) -> int:
        """Delete all batches & seen message IDs and VACUUM SQLite pages."""
        with self._connect() as conn:
            row = conn.execute("SELECT COUNT(*) AS cnt FROM batches").fetchone()
            count = int(row["cnt"]) if row else 0
            conn.execute("DELETE FROM batches")
            conn.execute("DELETE FROM seen_messages")
        with sqlite3.connect(str(self.db_path), isolation_level=None) as raw_conn:
            raw_conn.execute("VACUUM")
        return count

    def delete_batch_by_id(self, batch_id: int) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM batches WHERE id = ?", (batch_id,)).fetchone()
            if not row:
                return None
            conn.execute("DELETE FROM batches WHERE id = ?", (batch_id,))
            return self._row_to_dict(row)

    def drop_latest_batch(self, external_userid: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM batches WHERE external_userid = ? ORDER BY id DESC LIMIT 1",
                (external_userid,),
            ).fetchone()
            if not row:
                return None
            conn.execute("DELETE FROM batches WHERE id = ?", (int(row["id"]),))
            return self._row_to_dict(row)

    def list_batches(self, unread_only: bool = False, limit: int = 20) -> list[dict[str, Any]]:
        with self._connect() as conn:
            if unread_only:
                rows = conn.execute(
                    "SELECT * FROM batches WHERE is_read = 0 ORDER BY id ASC LIMIT ?",
                    (limit,),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM batches ORDER BY id DESC LIMIT ?",
                    (limit,),
                ).fetchall()
            return [self._row_to_dict(r) for r in rows]

    def get_batch(self, batch_id: int, mark_read: bool = False) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM batches WHERE id = ?", (batch_id,)).fetchone()
            if not row:
                return None
            if mark_read and not int(row["is_read"]):
                conn.execute("UPDATE batches SET is_read = 1 WHERE id = ?", (batch_id,))
                row = conn.execute("SELECT * FROM batches WHERE id = ?", (batch_id,)).fetchone()
            return self._row_to_dict(row)

    def pull_unread_batches(self, limit: int = 20) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM batches WHERE is_read = 0 ORDER BY id ASC LIMIT ?",
                (limit,),
            ).fetchall()
            if not rows:
                return []
            ids = [int(r["id"]) for r in rows]
            placeholders = ",".join("?" for _ in ids)
            conn.execute(f"UPDATE batches SET is_read = 1 WHERE id IN ({placeholders})", ids)
            updated = conn.execute(
                f"SELECT * FROM batches WHERE id IN ({placeholders}) ORDER BY id ASC",
                ids,
            ).fetchall()
            return [self._row_to_dict(r) for r in updated]

    def latest_batch_id(self) -> int:
        with self._connect() as conn:
            row = conn.execute("SELECT COALESCE(MAX(id), 0) AS max_id FROM batches").fetchone()
            return int(row["max_id"]) if row else 0

    @staticmethod
    def _row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
        batch_id = int(row["id"])
        return {
            "id": batch_id,
            "code": f"#{batch_id:03d}",
            "open_kfid": row["open_kfid"],
            "external_userid": row["external_userid"],
            "markdown": row["markdown"],
            "media_files": json.loads(row["media_files_json"]),
            "senders": json.loads(row["senders_json"]),
            "message_count": int(row["message_count"]),
            "image_count": int(row["image_count"]),
            "is_read": bool(row["is_read"]),
            "created_at": float(row["created_at"]),
            "updated_at": float(row["updated_at"]),
        }
