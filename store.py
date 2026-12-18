from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
import sqlite3

BASE_DIR = Path(__file__).resolve().parent
DEFAULT_DB_PATH = BASE_DIR / "monitor.db"

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS snapshots (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    url TEXT NOT NULL,
    content_hash TEXT NOT NULL,
    text_content TEXT NOT NULL,
    status_code INTEGER NOT NULL,
    fetched_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_snapshots_url_id
    ON snapshots (url, id DESC);

CREATE TABLE IF NOT EXISTS changes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    url TEXT NOT NULL,
    old_snapshot_id INTEGER,
    new_snapshot_id INTEGER NOT NULL,
    old_hash TEXT NOT NULL,
    new_hash TEXT NOT NULL,
    diff_text TEXT NOT NULL,
    added_lines INTEGER NOT NULL,
    removed_lines INTEGER NOT NULL,
    alerted INTEGER NOT NULL DEFAULT 0,
    detected_at TEXT NOT NULL,
    FOREIGN KEY (old_snapshot_id) REFERENCES snapshots(id),
    FOREIGN KEY (new_snapshot_id) REFERENCES snapshots(id)
);

CREATE INDEX IF NOT EXISTS idx_changes_url_id
    ON changes (url, id DESC);
"""


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


@dataclass
class Snapshot:
    id: int
    url: str
    content_hash: str
    text_content: str
    status_code: int
    fetched_at: str


@dataclass
class ChangeRecord:
    id: int
    url: str
    old_snapshot_id: int | None
    new_snapshot_id: int
    old_hash: str
    new_hash: str
    diff_text: str
    added_lines: int
    removed_lines: int
    alerted: bool
    detected_at: str


class SnapshotStore:
    def __init__(self, db_path: str | Path = DEFAULT_DB_PATH) -> None:
        self.db_path = Path(db_path).resolve()
        self.init_schema()

    def _connect(self) -> sqlite3.Connection:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON;")
        return conn

    def init_schema(self) -> None:
        conn = self._connect()
        try:
            conn.executescript(SCHEMA_SQL)
            conn.commit()
        finally:
            conn.close()

    def get_latest_snapshot(self, url: str) -> Snapshot | None:
        conn = self._connect()
        try:
            row = conn.execute(
                """
                SELECT id, url, content_hash, text_content, status_code, fetched_at
                FROM snapshots
                WHERE url = ?
                ORDER BY id DESC
                LIMIT 1
                """,
                (url,),
            ).fetchone()
            return Snapshot(**dict(row)) if row else None
        finally:
            conn.close()

    def save_snapshot(
        self,
        url: str,
        content_hash: str,
        text_content: str,
        status_code: int = 200,
        fetched_at: str | None = None,
    ) -> Snapshot:
        timestamp = fetched_at or _utc_now_iso()
        conn = self._connect()
        try:
            cursor = conn.execute(
                """
                INSERT INTO snapshots (url, content_hash, text_content, status_code, fetched_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (url, content_hash, text_content, status_code, timestamp),
            )
            conn.commit()
            assert cursor.lastrowid is not None
            return Snapshot(
                id=cursor.lastrowid,
                url=url,
                content_hash=content_hash,
                text_content=text_content,
                status_code=status_code,
                fetched_at=timestamp,
            )
        finally:
            conn.close()

    def record_change(
        self,
        url: str,
        old_snapshot_id: int | None,
        new_snapshot_id: int,
        old_hash: str,
        new_hash: str,
        diff_text: str,
        added_lines: int,
        removed_lines: int,
        alerted: bool = False,
        detected_at: str | None = None,
    ) -> ChangeRecord:
        timestamp = detected_at or _utc_now_iso()
        conn = self._connect()
        try:
            cursor = conn.execute(
                """
                INSERT INTO changes (
                    url,
                    old_snapshot_id,
                    new_snapshot_id,
                    old_hash,
                    new_hash,
                    diff_text,
                    added_lines,
                    removed_lines,
                    alerted,
                    detected_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    url,
                    old_snapshot_id,
                    new_snapshot_id,
                    old_hash,
                    new_hash,
                    diff_text,
                    added_lines,
                    removed_lines,
                    int(alerted),
                    timestamp,
                ),
            )
            conn.commit()
            assert cursor.lastrowid is not None
            return ChangeRecord(
                id=cursor.lastrowid,
                url=url,
                old_snapshot_id=old_snapshot_id,
                new_snapshot_id=new_snapshot_id,
                old_hash=old_hash,
                new_hash=new_hash,
                diff_text=diff_text,
                added_lines=added_lines,
                removed_lines=removed_lines,
                alerted=alerted,
                detected_at=timestamp,
            )
        finally:
            conn.close()

    def mark_change_alerted(self, change_id: int) -> None:
        conn = self._connect()
        try:
            conn.execute(
                "UPDATE changes SET alerted = 1 WHERE id = ?",
                (change_id,),
            )
            conn.commit()
        finally:
            conn.close()

    def get_recent_changes(
        self, url: str | None = None, limit: int = 20
    ) -> list[ChangeRecord]:
        safe_limit = max(1, limit)
        conn = self._connect()
        try:
            if url:
                rows = conn.execute(
                    """
                    SELECT *
                    FROM changes
                    WHERE url = ?
                    ORDER BY id DESC
                    LIMIT ?
                    """,
                    (url, safe_limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT *
                    FROM changes
                    ORDER BY id DESC
                    LIMIT ?
                    """,
                    (safe_limit,),
                ).fetchall()

            return [
                ChangeRecord(
                    id=row["id"],
                    url=row["url"],
                    old_snapshot_id=row["old_snapshot_id"],
                    new_snapshot_id=row["new_snapshot_id"],
                    old_hash=row["old_hash"],
                    new_hash=row["new_hash"],
                    diff_text=row["diff_text"],
                    added_lines=row["added_lines"],
                    removed_lines=row["removed_lines"],
                    alerted=bool(row["alerted"]),
                    detected_at=row["detected_at"],
                )
                for row in rows
            ]
        finally:
            conn.close()

    def list_urls(self) -> list[str]:
        conn = self._connect()
        try:
            rows = conn.execute(
                "SELECT DISTINCT url FROM snapshots ORDER BY url ASC"
            ).fetchall()
            return [row["url"] for row in rows]
        finally:
            conn.close()
