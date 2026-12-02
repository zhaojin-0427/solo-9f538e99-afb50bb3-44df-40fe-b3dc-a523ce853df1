"""SQLite persistence for issued masking jobs.

A job is keyed by a human-readable order number (单号).  Two projector PNGs
are rendered once at issue time and stored as BLOBs together with the exact
form/timestamp, so:
  * re-downloading after an edit to the draft still returns the issued image;
  * restarting the process still returns the issued image;
  * the two PNGs are claimed independently, each once, by a different person;
  * a job can be re-issued only through the explicit revoke/reissue path,
    which never alters the old revision's stored assets.
"""

from __future__ import annotations

import json
import os
import secrets
import sqlite3
import string
import threading
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Iterator

SIDES = ("left", "right")
SIDE_LABELS = {"left": "左机", "right": "右机"}

_ALPHABET = string.ascii_uppercase + string.digits
ORDER_RE = r"^[A-Z0-9][A-Z0-9-]{2,31}$"


class StoreError(Exception):
    """Base class for storage errors."""


class OrderNotFound(StoreError):
    pass


class AlreadyClaimed(StoreError):
    """The requested projector has already been handed out for this job."""

    def __init__(self, side: str, claimed_by: str, claimed_at: str):
        self.side = side
        self.claimed_by = claimed_by
        self.claimed_at = claimed_at
        super().__init__(f"{SIDE_LABELS[side]}已由 {claimed_by} 领取")


class InvalidClaimToken(StoreError):
    pass


class RevisionConflict(StoreError):
    """The client acted on a stale revision of the job."""

    def __init__(self, current: dict):
        self.current = current
        super().__init__("该单号已被他人修改，请刷新后重试")


def now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def _name_key(name: str) -> str:
    """Case/whitespace-insensitive identity used to recognise a retry."""
    return " ".join((name or "").split()).casefold()


class Store:
    def __init__(self, db_path: str):
        self.db_path = db_path
        self._lock = threading.Lock()
        parent = os.path.dirname(os.path.abspath(db_path))
        os.makedirs(parent, exist_ok=True)
        self._init_schema()

    # ------------------------------------------------------------------ sql
    # Connections run in autocommit mode; multi-statement units open their
    # own explicit transaction so that the check-and-write is atomic across
    # threads *and* across gunicorn workers (each worker has its own Store).
    @contextmanager
    def _connection(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self.db_path, timeout=30, isolation_level=None)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA foreign_keys = ON")
            conn.execute("PRAGMA busy_timeout = 30000")
            yield conn
        finally:
            conn.close()

    @contextmanager
    def _read(self) -> Iterator[sqlite3.Connection]:
        """One committed snapshot shared by every SELECT in the block."""
        with self._connection() as conn:
            conn.execute("BEGIN")
            try:
                yield conn
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
            else:
                conn.execute("COMMIT")

    @contextmanager
    def _write(self) -> Iterator[sqlite3.Connection]:
        """A serialised read-modify-write transaction.

        ``BEGIN IMMEDIATE`` takes the database write lock up front, so two
        processes can never both observe "no claim yet" and race the insert:
        the second waits for the first to commit and then sees its row.
        """
        with self._lock, self._connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                yield conn
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
            else:
                conn.execute("COMMIT")

    def _init_schema(self) -> None:
        with self._lock, self._connection() as conn:
            conn.execute("PRAGMA journal_mode = WAL")
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS jobs (
                    id             INTEGER PRIMARY KEY AUTOINCREMENT,
                    order_no       TEXT NOT NULL UNIQUE,
                    config_json    TEXT NOT NULL,
                    preview_png    BLOB NOT NULL,
                    left_png       BLOB NOT NULL,
                    right_png      BLOB NOT NULL,
                    left_sha256    TEXT NOT NULL,
                    right_sha256   TEXT NOT NULL,
                    left_w         INTEGER NOT NULL,
                    left_h         INTEGER NOT NULL,
                    right_w        INTEGER NOT NULL,
                    right_h        INTEGER NOT NULL,
                    revision       INTEGER NOT NULL DEFAULT 1,
                    title          TEXT NOT NULL DEFAULT '',
                    created_at     TEXT NOT NULL,
                    updated_at     TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS claims (
                    job_id       INTEGER NOT NULL REFERENCES jobs(id),
                    side         TEXT NOT NULL CHECK (side IN ('left','right')),
                    token        TEXT NOT NULL UNIQUE,
                    claimed_by   TEXT NOT NULL,
                    claimed_at   TEXT NOT NULL,
                    downloads    INTEGER NOT NULL DEFAULT 0,
                    last_down_at TEXT,
                    PRIMARY KEY (job_id, side)
                );

                CREATE TABLE IF NOT EXISTS events (
                    id         INTEGER PRIMARY KEY AUTOINCREMENT,
                    job_id     INTEGER NOT NULL REFERENCES jobs(id),
                    kind       TEXT NOT NULL,
                    detail     TEXT NOT NULL DEFAULT '',
                    at         TEXT NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_events_job ON events(job_id);

                CREATE TABLE IF NOT EXISTS drafts (
                    key        TEXT PRIMARY KEY,
                    form_json  TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                """
            )

    # --------------------------------------------------------------- reads
    @staticmethod
    def _row_to_job(row: sqlite3.Row) -> dict:
        return {
            "id": row["id"],
            "order_no": row["order_no"],
            "config": json.loads(row["config_json"]),
            "preview_png": row["preview_png"],
            "left_png": row["left_png"],
            "right_png": row["right_png"],
            "left_sha256": row["left_sha256"],
            "right_sha256": row["right_sha256"],
            "left_w": row["left_w"],
            "left_h": row["left_h"],
            "right_w": row["right_w"],
            "right_h": row["right_h"],
            "revision": row["revision"],
            "title": row["title"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }

    def get_job(self, order_no: str) -> dict | None:
        with self._read() as conn:
            row = conn.execute(
                "SELECT * FROM jobs WHERE order_no = ?", (order_no,)
            ).fetchone()
        return self._row_to_job(row) if row else None

    def jobs_for_side(self, side: str) -> list[dict]:
        """Issued jobs that still have this side unclaimed, newest first."""
        if side not in SIDES:
            raise ValueError(f"unknown side {side!r}")
        with self._read() as conn:
            rows = conn.execute(
                """
                SELECT j.* FROM jobs j
                LEFT JOIN claims c ON c.job_id = j.id AND c.side = ?
                WHERE c.job_id IS NULL
                ORDER BY j.updated_at DESC, j.id DESC
                """,
                (side,),
            ).fetchall()
        return [self._row_to_job(r) for r in rows]

    def claims_for_job(self, job_id: int) -> dict[str, dict]:
        with self._read() as conn:
            return self._claims_for_job(conn, job_id)

    @staticmethod
    def _claims_for_job(conn: sqlite3.Connection, job_id: int) -> dict[str, dict]:
        rows = conn.execute(
            "SELECT * FROM claims WHERE job_id = ?", (job_id,)
        ).fetchall()
        return {
            r["side"]: {
                "claimed_by": r["claimed_by"],
                "claimed_at": r["claimed_at"],
                "downloads": r["downloads"],
                "last_down_at": r["last_down_at"],
            }
            for r in rows
        }

    @staticmethod
    def _events_for_job(conn: sqlite3.Connection, job_id: int) -> list[dict]:
        rows = conn.execute(
            "SELECT kind, detail, at FROM events WHERE job_id = ? ORDER BY id",
            (job_id,),
        ).fetchall()
        return [dict(r) for r in rows]

    def job_state(self, order_no: str) -> dict | None:
        """Job, per-side claims (incl. download counts) and events from a
        single committed snapshot.

        The detail page renders all three from this one read, so a claim or
        download committed mid-page-load can never leave the table saying one
        thing and the timeline another.
        """
        with self._read() as conn:
            row = conn.execute(
                "SELECT * FROM jobs WHERE order_no = ?", (order_no,)
            ).fetchone()
            if row is None:
                return None
            job = self._row_to_job(row)
            return {
                "job": job,
                "claims": self._claims_for_job(conn, job["id"]),
                "events": self._events_for_job(conn, job["id"]),
            }

    def recent_jobs(self, limit: int = 20) -> list[dict]:
        with self._read() as conn:
            rows = conn.execute(
                "SELECT * FROM jobs ORDER BY updated_at DESC, id DESC LIMIT ?",
                (max(1, min(200, int(limit))),),
            ).fetchall()
        return [self._row_to_job(r) for r in rows]

    def get_draft(self) -> dict | None:
        with self._read() as conn:
            row = conn.execute(
                "SELECT form_json FROM drafts WHERE key = 'current'"
            ).fetchone()
        if not row:
            return None
        try:
            return json.loads(row["form_json"])
        except json.JSONDecodeError:
            return None

    def save_draft(self, form: dict) -> None:
        if not isinstance(form, dict):
            raise StoreError("草稿必须是 JSON 对象")
        with self._write() as conn:
            conn.execute(
                """
                INSERT INTO drafts (key, form_json, updated_at) VALUES ('current', ?, ?)
                ON CONFLICT(key) DO UPDATE
                SET form_json = excluded.form_json, updated_at = excluded.updated_at
                """,
                (json.dumps(form, ensure_ascii=False, sort_keys=True), now_iso()),
            )

    def job_summary(
        self,
        row: dict,
        include_assets: bool = False,
        claims: dict[str, dict] | None = None,
    ) -> dict:
        if claims is None:
            claims = self.claims_for_job(row["id"])
        summary = {
            "order_no": row["order_no"],
            "title": row["title"],
            "revision": row["revision"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
            "screen": {
                "w": row["config"]["screen_w"],
                "h": row["config"]["screen_h"],
            },
            "sizes": {
                "left": {"w": row["left_w"], "h": row["left_h"]},
                "right": {"w": row["right_w"], "h": row["right_h"]},
            },
            "claims": claims,
            "pending": [s for s in SIDES if s not in claims],
        }
        if include_assets:
            summary["config"] = row["config"]
            summary["sha256"] = {
                "left": row["left_sha256"],
                "right": row["right_sha256"],
            }
            summary["preview_url"] = (
                f"/api/jobs/{row['order_no']}/preview.png?rev={row['revision']}"
            )
        return summary

    # ------------------------------------------------------------- writes
    @staticmethod
    def _new_order_no(conn: sqlite3.Connection) -> str:
        for _ in range(50):
            body = "".join(secrets.choice(_ALPHABET) for _ in range(8))
            order_no = f"PRJ-{body[:4]}-{body[4:]}"
            exists = conn.execute(
                "SELECT 1 FROM jobs WHERE order_no = ?", (order_no,)
            ).fetchone()
            if not exists:
                return order_no
        raise StoreError("无法生成唯一单号，请重试")

    def issue(
        self,
        form: dict,
        preview_png: bytes,
        left_png: bytes,
        right_png: bytes,
        *,
        left_sha256: str,
        right_sha256: str,
        left_w: int,
        left_h: int,
        right_w: int,
        right_h: int,
        title: str = "",
        order_no: str | None = None,
    ) -> dict:
        stamp = now_iso()
        with self._write() as conn:
            if order_no is None:
                order_no = self._new_order_no(conn)
            else:
                exists = conn.execute(
                    "SELECT 1 FROM jobs WHERE order_no = ?", (order_no,)
                ).fetchone()
                if exists:
                    raise RevisionConflict({"order_no": order_no})
            cur = conn.execute(
                """
                INSERT INTO jobs (
                    order_no, config_json, preview_png, left_png, right_png,
                    left_sha256, right_sha256, left_w, left_h, right_w, right_h,
                    revision, title, created_at, updated_at
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,1,?,?,?)
                """,
                (
                    order_no,
                    json.dumps(form, ensure_ascii=False, sort_keys=True),
                    preview_png,
                    left_png,
                    right_png,
                    left_sha256,
                    right_sha256,
                    left_w,
                    left_h,
                    right_w,
                    right_h,
                    title,
                    stamp,
                    stamp,
                ),
            )
            job_id = int(cur.lastrowid)
            conn.execute(
                "INSERT INTO events (job_id, kind, detail, at) VALUES (?,?,?,?)",
                (job_id, "issue", "签发", stamp),
            )
        job = self.get_job(order_no)
        assert job is not None
        return job

    def claim(
        self,
        order_no: str,
        side: str,
        claimed_by: str,
        *,
        token: str | None = None,
        expected_revision: int | None = None,
    ) -> dict:
        if side not in SIDES:
            raise ValueError(f"unknown side {side!r}")
        claimed_by = (claimed_by or "").strip()
        if not claimed_by:
            raise StoreError("请填写领取人姓名")
        if len(claimed_by) > 60:
            raise StoreError("领取人姓名过长")
        name_key = _name_key(claimed_by)
        stamp = now_iso()
        with self._write() as conn:
            job = conn.execute(
                "SELECT * FROM jobs WHERE order_no = ?", (order_no,)
            ).fetchone()
            if job is None:
                raise OrderNotFound(order_no)
            if expected_revision is not None and job["revision"] != expected_revision:
                raise RevisionConflict(self._row_to_job(job))
            new_token = token or secrets.token_urlsafe(18)
            if not (
                len(new_token) >= 16
                and all(ch.isalnum() or ch in "-_" for ch in new_token)
            ):
                raise InvalidClaimToken("领取凭证无效")
            existing = conn.execute(
                "SELECT * FROM claims WHERE job_id = ? AND side = ?",
                (job["id"], side),
            ).fetchone()
            size = {"w": job[f"{side}_w"], "h": job[f"{side}_h"]}
            if existing is not None:
                return self._claim_result_from_existing(
                    existing, side, new_token, name_key, size
                )
            try:
                conn.execute(
                    """
                    INSERT INTO claims (job_id, side, token, claimed_by, claimed_at)
                    VALUES (?,?,?,?,?)
                    """,
                    (job["id"], side, new_token, claimed_by, stamp),
                )
            except sqlite3.IntegrityError:
                # The write lock should make this unreachable, but if a row
                # does conflict, report the real claimant instead of a
                # placeholder -- and still let the same person back in.
                existing = conn.execute(
                    "SELECT * FROM claims WHERE job_id = ? AND side = ?",
                    (job["id"], side),
                ).fetchone()
                if existing is None:
                    raise StoreError("领取登记冲突，请重试") from None
                return self._claim_result_from_existing(
                    existing, side, new_token, name_key, size
                )
            conn.execute(
                "INSERT INTO events (job_id, kind, detail, at) VALUES (?,?,?,?)",
                (job["id"], f"claim_{side}", claimed_by, stamp),
            )
            return {
                "token": new_token,
                "claimed_by": claimed_by,
                "claimed_at": stamp,
                "reused": False,
                "side": side,
                "size": size,
            }

    @staticmethod
    def _claim_result_from_existing(
        existing: sqlite3.Row,
        side: str,
        offered_token: str,
        name_key: str,
        size: dict,
    ) -> dict:
        # 1) an explicit token that matches the stored one is always honoured
        #    (this is what old download links / retries carry);
        # 2) the same person retrying by name gets the very same link back,
        #    with no second claim row and no second claim event.
        if secrets.compare_digest(existing["token"], offered_token) or (
            _name_key(existing["claimed_by"]) == name_key
        ):
            return {
                "token": existing["token"],
                "claimed_by": existing["claimed_by"],
                "claimed_at": existing["claimed_at"],
                "reused": True,
                "side": side,
                "size": size,
            }
        raise AlreadyClaimed(
            side, existing["claimed_by"], existing["claimed_at"]
        )

    def find_claim(self, order_no: str, side: str, token: str) -> dict:
        if side not in SIDES:
            raise ValueError(f"unknown side {side!r}")
        with self._read() as conn:
            job = conn.execute(
                "SELECT * FROM jobs WHERE order_no = ?", (order_no,)
            ).fetchone()
            if job is None:
                raise OrderNotFound(order_no)
            claim = conn.execute(
                "SELECT * FROM claims WHERE job_id = ? AND side = ?",
                (job["id"], side),
            ).fetchone()
        if claim is None or not secrets.compare_digest(claim["token"], token or ""):
            raise InvalidClaimToken("领取凭证与单号不匹配")
        return {
            "job": self._row_to_job(job),
            "claim": {
                "claimed_by": claim["claimed_by"],
                "claimed_at": claim["claimed_at"],
                "downloads": claim["downloads"],
            },
            "size": {
                "w": job[f"{side}_w"],
                "h": job[f"{side}_h"],
            },
        }

    def record_download(self, job_id: int, side: str, token: str) -> bool:
        """Count one download for the matching claim.

        Returns False when the token no longer matches; in that case no
        counter change and no event is written, so the detail page's counts
        and timeline always stay in step.
        """
        stamp = now_iso()
        with self._write() as conn:
            cur = conn.execute(
                """
                UPDATE claims SET downloads = downloads + 1, last_down_at = ?
                WHERE job_id = ? AND side = ? AND token = ?
                """,
                (stamp, job_id, side, token),
            )
            if cur.rowcount == 0:
                return False
            conn.execute(
                "INSERT INTO events (job_id, kind, detail, at) VALUES (?,?,?,?)",
                (job_id, f"download_{side}", "下载原图", stamp),
            )
            return True

    def events(self, job_id: int) -> list[dict]:
        with self._read() as conn:
            return self._events_for_job(conn, job_id)
