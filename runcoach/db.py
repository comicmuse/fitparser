from __future__ import annotations

import logging
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

log = logging.getLogger(__name__)

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    stryd_activity_id INTEGER UNIQUE,
    name TEXT,
    date TEXT NOT NULL,
    distance_m REAL,
    moving_time_s INTEGER,
    fit_path TEXT,
    yaml_path TEXT,
    md_path TEXT,
    stage TEXT NOT NULL DEFAULT 'synced',
    error_message TEXT,
    avg_power_w REAL,
    avg_hr INTEGER,
    workout_name TEXT,
    commentary TEXT,
    analyzed_at TEXT,
    model_used TEXT,
    prompt_tokens INTEGER,
    completion_tokens INTEGER,
    synced_at TEXT NOT NULL,
    parsed_at TEXT,
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at TEXT NOT NULL DEFAULT (datetime('now')),
    is_manual_upload INTEGER NOT NULL DEFAULT 0,
    stryd_rss REAL,
    parsed_data TEXT,
    garmin_connect_id TEXT,
    strava_activity_id TEXT,
    strava_map_polyline TEXT,
    user_id INTEGER NOT NULL DEFAULT 1
);

CREATE TABLE IF NOT EXISTS sync_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    status TEXT NOT NULL,
    activities_found INTEGER,
    activities_new INTEGER,
    error_message TEXT,
    user_id INTEGER NOT NULL DEFAULT 1
);

CREATE INDEX IF NOT EXISTS idx_runs_date ON runs(date);
CREATE INDEX IF NOT EXISTS idx_runs_stage ON runs(stage);
CREATE INDEX IF NOT EXISTS idx_runs_user_id ON runs(user_id);

CREATE TABLE IF NOT EXISTS planned_workouts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    date TEXT NOT NULL,
    title TEXT,
    description TEXT,
    workout_type TEXT,
    duration_s REAL,
    distance_m REAL,
    stress REAL,
    intensity_zones TEXT,
    activity_id TEXT,
    raw_json TEXT,
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at TEXT NOT NULL DEFAULT (datetime('now')),
    user_id INTEGER NOT NULL DEFAULT 1
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_planned_date_title
    ON planned_workouts(date, title, user_id);
CREATE INDEX IF NOT EXISTS idx_planned_date ON planned_workouts(date);
CREATE INDEX IF NOT EXISTS idx_planned_workouts_user_id ON planned_workouts(user_id);

CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    username TEXT NOT NULL UNIQUE,
    password_hash TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    last_login TEXT,
    athlete_profile TEXT,
    stryd_athlete_id TEXT,
    strava_access_token TEXT,
    strava_refresh_token TEXT,
    strava_token_expires_at INTEGER,
    strava_athlete_id TEXT,
    strava_webhook_subscription_id INTEGER,
    display_name TEXT,
    race_date TEXT,
    race_distance TEXT,
    stryd_email TEXT,
    stryd_password TEXT,
    is_active INTEGER NOT NULL DEFAULT 1,
    is_admin INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS run_chat (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id INTEGER NOT NULL,
    user_id INTEGER NOT NULL,
    role TEXT NOT NULL CHECK(role IN ('user', 'assistant')),
    message TEXT NOT NULL,
    model_used TEXT,
    prompt_tokens INTEGER,
    completion_tokens INTEGER,
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    FOREIGN KEY (run_id) REFERENCES runs(id),
    FOREIGN KEY (user_id) REFERENCES users(id)
);

CREATE INDEX IF NOT EXISTS idx_run_chat_run_user ON run_chat(run_id, user_id);

CREATE TABLE IF NOT EXISTS device_tokens (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    token TEXT NOT NULL UNIQUE,
    platform TEXT NOT NULL DEFAULT 'android',
    kind TEXT NOT NULL DEFAULT 'token',
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    FOREIGN KEY (user_id) REFERENCES users(id)
);

CREATE INDEX IF NOT EXISTS idx_device_tokens_user_id ON device_tokens(user_id);

CREATE TABLE IF NOT EXISTS strava_routes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    strava_route_id TEXT NOT NULL,
    name TEXT,
    distance_m REAL,
    start_lat REAL,
    start_lng REAL,
    polyline TEXT,
    cached_at TEXT NOT NULL DEFAULT (datetime('now')),
    FOREIGN KEY (user_id) REFERENCES users(id),
    UNIQUE (user_id, strava_route_id)
);

CREATE INDEX IF NOT EXISTS idx_strava_routes_user ON strava_routes(user_id);

CREATE TABLE IF NOT EXISTS site_settings (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS llm_usage (
    user_id    INTEGER NOT NULL REFERENCES users(id),
    date       TEXT NOT NULL,
    call_count INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (user_id, date)
);

-- One-time codes sent by email (email verification, password reset).
-- Only a keyed hash of the code is stored.
CREATE TABLE IF NOT EXISTS email_codes (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id     INTEGER NOT NULL REFERENCES users(id),
    purpose     TEXT NOT NULL,          -- 'verify_email' or 'reset_password'
    code_hash   TEXT NOT NULL,
    email       TEXT NOT NULL,          -- address the code was sent to
    created_at  TEXT NOT NULL,
    expires_at  TEXT NOT NULL,
    attempts    INTEGER NOT NULL DEFAULT 0,  -- wrong guesses
    consumed_at TEXT,                   -- set when used or superseded
    requester   TEXT                    -- keyed hash of the requesting client
);

CREATE INDEX IF NOT EXISTS idx_email_codes_user ON email_codes(user_id, purpose);
"""


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _add_column_if_missing(
    conn: sqlite3.Connection, table: str, column: str, col_def: str
) -> None:
    existing = {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
    if column not in existing:
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {col_def}")


class RunCoachDB:
    def __init__(self, db_path: Path):
        db_path.parent.mkdir(parents=True, exist_ok=True)
        self._path = db_path
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self._path))
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        return conn

    def _init_schema(self) -> None:
        with self._connect() as conn:
            conn.executescript(SCHEMA_SQL)
            # Column migrations
            _add_column_if_missing(conn, "users", "llm_daily_limit", "INTEGER")
            # Push target type: 'token' (FCM registration token, legacy) or
            # 'fid' (Firebase Installation ID). Existing rows are tokens.
            _add_column_if_missing(
                conn, "device_tokens", "kind", "TEXT NOT NULL DEFAULT 'token'"
            )
            _add_column_if_missing(
                conn, "run_chat", "status", "TEXT NOT NULL DEFAULT 'ok'"
            )
            # Accounts (issue #86). Emails are stored lower-cased.
            _add_column_if_missing(conn, "users", "email", "TEXT")
            _add_column_if_missing(conn, "users", "email_verified_at", "TEXT")
            # 'approved' or 'pending' (waiting for an admin). Existing users
            # are approved.
            _add_column_if_missing(
                conn, "users", "approval_status", "TEXT NOT NULL DEFAULT 'approved'"
            )
            _add_column_if_missing(
                conn, "users", "must_change_password", "INTEGER NOT NULL DEFAULT 0"
            )
            # Bumped on every password change; web sessions and JWTs carry it,
            # so a change or reset signs the user out everywhere else.
            _add_column_if_missing(
                conn, "users", "token_version", "INTEGER NOT NULL DEFAULT 0"
            )
            _add_column_if_missing(conn, "email_codes", "requester", "TEXT")
            # Only verified addresses are unique: an unverified claim must not
            # stop the address's owner from using it (verifying it clears any
            # other account's unverified claim).
            conn.execute("DROP INDEX IF EXISTS idx_users_email")
            conn.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS idx_users_verified_email "
                "ON users(email) WHERE email IS NOT NULL AND email_verified_at IS NOT NULL"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_users_email_lookup ON users(email)"
            )
            # Seed site_settings with defaults
            conn.execute(
                "INSERT OR IGNORE INTO site_settings (key, value) VALUES (?, ?)",
                ("llm_limiting_enabled", "0"),
            )
            conn.execute(
                "INSERT OR IGNORE INTO site_settings (key, value) VALUES (?, ?)",
                ("llm_daily_limit_default", "10"),
            )
            conn.execute(
                "INSERT OR IGNORE INTO site_settings (key, value) VALUES (?, ?)",
                ("registration_auto_approve", "0"),
            )
            # Always ensure the first-ever user is an admin (idempotent).
            conn.execute(
                """UPDATE users SET is_admin = 1
                   WHERE id = (SELECT MIN(id) FROM users)
                   AND NOT EXISTS (SELECT 1 FROM users WHERE is_admin = 1)"""
            )
            # Seed athlete_profile from coach_profile.txt on first startup if blank.
            seed_path = Path(__file__).resolve().parent.parent / "coach_profile.txt"
            try:
                seed_text = seed_path.read_text(encoding="utf-8").strip()
                if seed_text:
                    conn.execute(
                        """UPDATE users SET athlete_profile = ?
                           WHERE athlete_profile IS NULL AND id = (SELECT MIN(id) FROM users)""",
                        (seed_text,),
                    )
            except FileNotFoundError:
                pass
            except Exception:
                log.exception("Failed to seed athlete_profile from coach_profile.txt")

    # ------ site_settings ------

    def get_site_setting(self, key: str, default: str | None = None) -> str | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT value FROM site_settings WHERE key = ?", (key,)
            ).fetchone()
        return row["value"] if row else default

    def set_site_setting(self, key: str, value: str) -> None:
        with self._connect() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO site_settings (key, value) VALUES (?, ?)",
                (key, value),
            )

    def delete_site_setting(self, key: str) -> None:
        with self._connect() as conn:
            conn.execute("DELETE FROM site_settings WHERE key = ?", (key,))

    # ------ llm_usage ------

    def check_and_increment_llm_usage(
        self, user_id: int, date: str, limit: int
    ) -> tuple[bool, int]:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT call_count FROM llm_usage WHERE user_id = ? AND date = ?",
                (user_id, date),
            ).fetchone()
            current = row["call_count"] if row else 0
            if current < limit:
                conn.execute(
                    """INSERT INTO llm_usage (user_id, date, call_count) VALUES (?, ?, 1)
                       ON CONFLICT (user_id, date) DO UPDATE SET call_count = call_count + 1""",
                    (user_id, date),
                )
                return True, current + 1
            return False, current

    # ------ runs ------

    def get_all_runs(self, user_id: int) -> list[dict]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM runs WHERE user_id = ? ORDER BY date DESC, id DESC",
                (user_id,),
            ).fetchall()
        return [dict(r) for r in rows]

    def get_run(self, run_id: int, user_id: int = 1) -> Optional[dict]:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM runs WHERE id = ? AND user_id = ?",
                (run_id, user_id),
            ).fetchone()
        return dict(row) if row else None

    def get_run_by_stryd_id(
        self, stryd_activity_id: int, user_id: int = 1
    ) -> Optional[dict]:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM runs WHERE stryd_activity_id = ? AND user_id = ?",
                (stryd_activity_id, user_id),
            ).fetchone()
        return dict(row) if row else None

    def insert_run(
        self,
        stryd_activity_id: int,
        name: str,
        date: str,
        fit_path: str,
        user_id: int = 1,
        distance_m: float | None = None,
        moving_time_s: int | None = None,
        stryd_rss: float | None = None,
    ) -> int:
        now = _now_iso()
        with self._connect() as conn:
            cur = conn.execute(
                """INSERT INTO runs
                   (stryd_activity_id, name, date, fit_path,
                    distance_m, moving_time_s, stage, synced_at, stryd_rss, user_id)
                   VALUES (?, ?, ?, ?, ?, ?, 'synced', ?, ?, ?)""",
                (stryd_activity_id, name, date, fit_path,
                 distance_m, moving_time_s, now, stryd_rss, user_id),
            )
            return cur.lastrowid

    def insert_manual_run(
        self,
        name: str,
        date: str,
        fit_path: str,
        distance_m: float | None = None,
        moving_time_s: int | None = None,
        user_id: int = 1,
    ) -> int:
        """Insert a manually uploaded run (no Stryd activity ID)."""
        now = _now_iso()
        with self._connect() as conn:
            cur = conn.execute(
                """INSERT INTO runs
                   (stryd_activity_id, name, date, fit_path,
                    distance_m, moving_time_s, stage, synced_at, is_manual_upload, user_id)
                   VALUES (NULL, ?, ?, ?, ?, ?, 'synced', ?, 1, ?)""",
                (name, date, fit_path, distance_m, moving_time_s, now, user_id),
            )
            return cur.lastrowid

    def get_run_by_fit_path(
        self, fit_path: str, user_id: int = 1
    ) -> Optional[dict]:
        """Get a run by its FIT file path."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM runs WHERE fit_path = ? AND user_id = ?",
                (fit_path, user_id),
            ).fetchone()
        return dict(row) if row else None

    def update_parsed(
        self,
        run_id: int,
        yaml_path: str | None,
        avg_power_w: float | None,
        avg_hr: int | None,
        workout_name: str | None,
        parsed_data: str | None = None,
    ) -> None:
        now = _now_iso()
        with self._connect() as conn:
            conn.execute(
                """UPDATE runs
                   SET stage='parsed', yaml_path=?, avg_power_w=?,
                       avg_hr=?, workout_name=?, parsed_data=?, parsed_at=?, updated_at=?
                   WHERE id=?""",
                (yaml_path, avg_power_w, avg_hr, workout_name, parsed_data, now, now, run_id),
            )

    def store_parsed_data(self, run_id: int, parsed_data: str) -> None:
        """Overwrite parsed_data for an existing run (used by migration command)."""
        now = _now_iso()
        with self._connect() as conn:
            conn.execute(
                "UPDATE runs SET parsed_data = ?, updated_at = ? WHERE id = ?",
                (parsed_data, now, run_id),
            )

    def update_analyzed(
        self,
        run_id: int,
        md_path: str | None = None,
        commentary: str = "",
        model_used: str = "",
        prompt_tokens: int | None = None,
        completion_tokens: int | None = None,
    ) -> None:
        now = _now_iso()
        with self._connect() as conn:
            conn.execute(
                """UPDATE runs
                   SET stage='analyzed', md_path=?, commentary=?,
                       analyzed_at=?, model_used=?,
                       prompt_tokens=?, completion_tokens=?, updated_at=?
                   WHERE id=?""",
                (md_path, commentary, now, model_used,
                 prompt_tokens, completion_tokens, now, run_id),
            )

    def add_chat_message(
        self,
        run_id: int,
        user_id: int,
        role: str,
        message: str,
        model_used: str | None = None,
        prompt_tokens: int | None = None,
        completion_tokens: int | None = None,
        status: str = "ok",
    ) -> int:
        with self._connect() as conn:
            cur = conn.execute(
                """INSERT INTO run_chat
                   (run_id, user_id, role, message, model_used,
                    prompt_tokens, completion_tokens, created_at, status)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (run_id, user_id, role, message, model_used,
                 prompt_tokens, completion_tokens, _now_iso(), status),
            )
            return cur.lastrowid

    def get_chat_history(self, run_id: int, user_id: int) -> list[dict]:
        with self._connect() as conn:
            rows = conn.execute(
                """SELECT id, run_id, user_id, role, message,
                          model_used, prompt_tokens, completion_tokens,
                          created_at, status
                   FROM run_chat
                   WHERE run_id = ? AND user_id = ?
                   ORDER BY created_at ASC, id ASC""",
                (run_id, user_id),
            ).fetchall()
            return [dict(r) for r in rows]

    def update_error(self, run_id: int, error_message: str) -> None:
        now = _now_iso()
        with self._connect() as conn:
            conn.execute(
                """UPDATE runs
                   SET stage='error', error_message=?, updated_at=?
                   WHERE id=?""",
                (error_message, now, run_id),
            )

    def get_pending_runs(
        self, stage: str, user_id: int = 1, date_from: str | None = None
    ) -> list[dict]:
        with self._connect() as conn:
            if date_from:
                rows = conn.execute(
                    "SELECT * FROM runs WHERE stage = ? AND user_id = ? AND date >= ? ORDER BY date ASC",
                    (stage, user_id, date_from),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM runs WHERE stage = ? AND user_id = ? ORDER BY date ASC",
                    (stage, user_id),
                ).fetchall()
        return [dict(r) for r in rows]

    def reset_errors_to_synced(self) -> int:
        """Reset all error runs back to synced so they can be re-processed."""
        now = _now_iso()
        with self._connect() as conn:
            cur = conn.execute(
                """UPDATE runs
                   SET stage='synced', error_message=NULL, updated_at=?
                   WHERE stage='error'""",
                (now,),
            )
            return cur.rowcount

    # ------ sync_log ------

    def start_sync_log(self, user_id: int = 1) -> int:
        now = _now_iso()
        with self._connect() as conn:
            cur = conn.execute(
                "INSERT INTO sync_log (started_at, status, user_id) VALUES (?, 'running', ?)",
                (now, user_id),
            )
            return cur.lastrowid

    def finish_sync_log(
        self,
        log_id: int,
        status: str,
        activities_found: int = 0,
        activities_new: int = 0,
        error_message: str | None = None,
    ) -> None:
        now = _now_iso()
        with self._connect() as conn:
            conn.execute(
                """UPDATE sync_log
                   SET finished_at=?, status=?,
                       activities_found=?, activities_new=?,
                       error_message=?
                   WHERE id=?""",
                (now, status, activities_found, activities_new,
                 error_message, log_id),
            )

    def get_last_sync(self, user_id: int = 1) -> Optional[dict]:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM sync_log WHERE user_id = ? ORDER BY id DESC LIMIT 1",
                (user_id,),
            ).fetchone()
        return dict(row) if row else None

    def get_sync_stats(self, user_id: int = 1) -> dict:
        with self._connect() as conn:
            total = conn.execute(
                "SELECT COUNT(*) FROM runs WHERE user_id = ?", (user_id,)
            ).fetchone()[0]
            pending_parse = conn.execute(
                "SELECT COUNT(*) FROM runs WHERE stage='synced' AND user_id = ?", (user_id,)
            ).fetchone()[0]
            pending_analyze = conn.execute(
                "SELECT COUNT(*) FROM runs WHERE stage='parsed' AND user_id = ?", (user_id,)
            ).fetchone()[0]
            errors = conn.execute(
                "SELECT COUNT(*) FROM runs WHERE stage='error' AND user_id = ?", (user_id,)
            ).fetchone()[0]
        return {
            "total_runs": total,
            "pending_parse": pending_parse,
            "pending_analyze": pending_analyze,
            "errors": errors,
        }

    # ------ planned_workouts ------

    def upsert_planned_workout(
        self,
        date: str,
        title: str,
        user_id: int = 1,
        description: str | None = None,
        workout_type: str | None = None,
        duration_s: float | None = None,
        distance_m: float | None = None,
        stress: float | None = None,
        intensity_zones: str | None = None,
        activity_id: str | None = None,
        raw_json: str | None = None,
    ) -> int:
        """Insert or update a planned workout (keyed on date + title + user_id)."""
        now = _now_iso()
        with self._connect() as conn:
            cur = conn.execute(
                """INSERT INTO planned_workouts
                   (date, title, user_id, description, workout_type, duration_s,
                    distance_m, stress, intensity_zones, activity_id,
                    raw_json, created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(date, title, user_id) DO UPDATE SET
                     description = excluded.description,
                     workout_type = excluded.workout_type,
                     duration_s = excluded.duration_s,
                     distance_m = excluded.distance_m,
                     stress = excluded.stress,
                     intensity_zones = excluded.intensity_zones,
                     activity_id = excluded.activity_id,
                     raw_json = excluded.raw_json,
                     updated_at = excluded.updated_at""",
                (date, title, user_id, description, workout_type, duration_s,
                 distance_m, stress, intensity_zones, activity_id,
                 raw_json, now, now),
            )
            return cur.lastrowid

    def delete_planned_workout(
        self, date: str, title: str, user_id: int = 1
    ) -> bool:
        """Delete a planned workout by date and title. Returns True if deleted."""
        with self._connect() as conn:
            cur = conn.execute(
                "DELETE FROM planned_workouts WHERE date = ? AND title = ? AND user_id = ?",
                (date, title, user_id),
            )
            return cur.rowcount > 0

    def get_planned_workout_for_date(
        self, date: str, user_id: int = 1
    ) -> list[dict]:
        """Get all planned workouts for a given date."""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM planned_workouts WHERE date = ? AND user_id = ? ORDER BY id",
                (date, user_id),
            ).fetchall()
        return [dict(r) for r in rows]

    def get_upcoming_planned_workouts(
        self,
        from_date: str,
        limit: int = 14,
        user_id: int = 1,
        exclude_completed: bool = False,
    ) -> list[dict]:
        """Get upcoming planned workouts from a date onwards.

        When exclude_completed=True, dates that already have any run recorded
        are omitted (workout considered done regardless of run source).
        """
        with self._connect() as conn:
            if exclude_completed:
                rows = conn.execute(
                    """SELECT * FROM planned_workouts
                       WHERE date >= ? AND user_id = ?
                         AND NOT EXISTS (
                           SELECT 1 FROM runs r
                           WHERE r.date = planned_workouts.date
                             AND r.user_id = planned_workouts.user_id
                         )
                       ORDER BY date ASC
                       LIMIT ?""",
                    (from_date, user_id, limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    """SELECT * FROM planned_workouts
                       WHERE date >= ? AND user_id = ?
                       ORDER BY date ASC
                       LIMIT ?""",
                    (from_date, user_id, limit),
                ).fetchall()
        return [dict(r) for r in rows]

    def get_all_planned_workouts(self, user_id: int = 1) -> list[dict]:
        """Get all planned workouts ordered by date."""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM planned_workouts WHERE user_id = ? ORDER BY date ASC",
                (user_id,),
            ).fetchall()
        return [dict(r) for r in rows]

    def get_planned_workouts_in_range(
        self, start_date: str, end_date: str, user_id: int = 1
    ) -> list[dict]:
        """Get planned workouts within a date range [start, end)."""
        with self._connect() as conn:
            rows = conn.execute(
                """SELECT * FROM planned_workouts
                   WHERE date >= ? AND date < ? AND user_id = ?
                   ORDER BY date ASC""",
                (start_date, end_date, user_id),
            ).fetchall()
        return [dict(r) for r in rows]

    def get_past_planned_workouts(
        self,
        before_date: str,
        limit: int = 10,
        offset: int = 0,
        user_id: int = 1,
    ) -> list[dict]:
        """Get past planned workouts (before a date), most recent first."""
        with self._connect() as conn:
            rows = conn.execute(
                """SELECT * FROM planned_workouts
                   WHERE date < ? AND user_id = ?
                   ORDER BY date DESC
                   LIMIT ? OFFSET ?""",
                (before_date, user_id, limit, offset),
            ).fetchall()
        return [dict(r) for r in rows]

    def count_past_planned_workouts(
        self, before_date: str, user_id: int = 1
    ) -> int:
        with self._connect() as conn:
            return conn.execute(
                "SELECT COUNT(*) FROM planned_workouts WHERE date < ? AND user_id = ?",
                (before_date, user_id),
            ).fetchone()[0]

    def count_upcoming_planned_workouts(
        self, from_date: str, user_id: int = 1
    ) -> int:
        with self._connect() as conn:
            return conn.execute(
                "SELECT COUNT(*) FROM planned_workouts WHERE date >= ? AND user_id = ?",
                (from_date, user_id),
            ).fetchone()[0]

    def get_upcoming_planned_workouts_paged(
        self,
        from_date: str,
        limit: int = 10,
        offset: int = 0,
        user_id: int = 1,
    ) -> list[dict]:
        """Get upcoming planned workouts with pagination."""
        with self._connect() as conn:
            rows = conn.execute(
                """SELECT * FROM planned_workouts
                   WHERE date >= ? AND user_id = ?
                   ORDER BY date ASC
                   LIMIT ? OFFSET ?""",
                (from_date, user_id, limit, offset),
            ).fetchall()
        return [dict(r) for r in rows]

    def get_runs_in_date_range(
        self, start_date: str, end_date: str, user_id: int = 1
    ) -> list[dict]:
        """Get runs within a date range [start, end)."""
        with self._connect() as conn:
            rows = conn.execute(
                """SELECT * FROM runs
                   WHERE date >= ? AND date < ? AND user_id = ?
                   ORDER BY date ASC""",
                (start_date, end_date, user_id),
            ).fetchall()
        return [dict(r) for r in rows]

    def get_runs_paginated(
        self, limit: int = 10, offset: int = 0, user_id: int = 1
    ) -> list[dict]:
        """Get all runs with pagination, most recent first."""
        return self.get_runs_paginated_filtered(limit=limit, offset=offset, user_id=user_id)

    def count_runs(self, user_id: int = 1) -> int:
        return self.count_runs_filtered(user_id=user_id)

    def _build_run_filter(
        self,
        user_id: int = 1,
        year: int | None = None,
        month: int | None = None,
    ) -> tuple[str, list]:
        """Build WHERE clause and params list for run filtering."""
        conditions: list[str] = ["user_id = ?"]
        params: list = [user_id]
        if year is not None:
            conditions.append("strftime('%Y', date) = ?")
            params.append(str(year))
        if month is not None:
            conditions.append("strftime('%m', date) = ?")
            params.append(f"{month:02d}")
        where = f"WHERE {' AND '.join(conditions)}" if conditions else ""
        return where, params

    def get_runs_paginated_filtered(
        self,
        limit: int = 10,
        offset: int = 0,
        user_id: int = 1,
        year: int | None = None,
        month: int | None = None,
    ) -> list[dict]:
        """Get runs with optional year/month filter, most recent first."""
        where, params = self._build_run_filter(user_id=user_id, year=year, month=month)
        params.extend([limit, offset])
        with self._connect() as conn:
            rows = conn.execute(
                f"SELECT * FROM runs {where} ORDER BY date DESC, id DESC LIMIT ? OFFSET ?",
                params,
            ).fetchall()
        return [dict(r) for r in rows]

    def count_runs_filtered(
        self,
        user_id: int = 1,
        year: int | None = None,
        month: int | None = None,
    ) -> int:
        """Count runs with optional year/month filter."""
        where, params = self._build_run_filter(user_id=user_id, year=year, month=month)
        with self._connect() as conn:
            return conn.execute(
                f"SELECT COUNT(*) FROM runs {where}",
                params,
            ).fetchone()[0]

    def get_year_month_summary(self, user_id: int = 1) -> list[dict]:
        """Return [{year, month, count}] for every month that has runs, newest first."""
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT CAST(strftime('%Y', date) AS INTEGER) AS year,
                       CAST(strftime('%m', date) AS INTEGER) AS month,
                       COUNT(*) AS count
                FROM runs
                WHERE user_id = ?
                GROUP BY year, month
                ORDER BY year DESC, month DESC
                """,
                (user_id,),
            ).fetchall()
        return [{"year": r["year"], "month": r["month"], "count": r["count"]} for r in rows]

    def get_runs_for_month(self, year: int, month: int, user_id: int = 1) -> list[dict]:
        """Return all runs for a given year/month, most recent first."""
        prefix = f"{year:04d}-{month:02d}-"
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM runs WHERE date LIKE ? AND user_id = ? ORDER BY date DESC, id DESC",
                (prefix + "%", user_id),
            ).fetchall()
        return [dict(r) for r in rows]

    # ------ users ------

    def get_user_by_username(self, username: str) -> Optional[dict]:
        """Get a user by username."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM users WHERE username = ?",
                (username,),
            ).fetchone()
        return dict(row) if row else None

    def get_user_by_id(self, user_id: int) -> Optional[dict]:
        """Get a user by ID."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM users WHERE id = ?",
                (user_id,),
            ).fetchone()
        return dict(row) if row else None

    def get_all_users(self) -> list[dict]:
        """Return all users ordered by id."""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM users ORDER BY id ASC"
            ).fetchall()
        return [dict(r) for r in rows]

    def set_user_active(self, user_id: int, is_active: bool) -> None:
        with self._connect() as conn:
            conn.execute(
                "UPDATE users SET is_active = ? WHERE id = ?",
                (1 if is_active else 0, user_id),
            )

    def set_user_admin(self, user_id: int, is_admin: bool) -> None:
        with self._connect() as conn:
            conn.execute(
                "UPDATE users SET is_admin = ? WHERE id = ?",
                (1 if is_admin else 0, user_id),
            )

    def set_user_llm_limit(self, user_id: int, limit: int | None) -> None:
        with self._connect() as conn:
            conn.execute(
                "UPDATE users SET llm_daily_limit = ? WHERE id = ?",
                (limit, user_id),
            )

    def delete_user(self, user_id: int) -> None:
        with self._connect() as conn:
            conn.execute("DELETE FROM runs WHERE user_id = ?", (user_id,))
            conn.execute("DELETE FROM planned_workouts WHERE user_id = ?", (user_id,))
            conn.execute("DELETE FROM sync_log WHERE user_id = ?", (user_id,))
            conn.execute("DELETE FROM email_codes WHERE user_id = ?", (user_id,))
            conn.execute("DELETE FROM users WHERE id = ?", (user_id,))

    def create_user(
        self,
        username: str,
        password_hash: str,
        email: str | None = None,
        approval_status: str = "approved",
    ) -> int:
        """Create a new user. ``email`` should already be normalised."""
        now = _now_iso()
        with self._connect() as conn:
            cur = conn.execute(
                """INSERT INTO users (username, password_hash, created_at, email, approval_status)
                   VALUES (?, ?, ?, ?, ?)""",
                (username, password_hash, now, email, approval_status),
            )
            return cur.lastrowid

    def count_users(self) -> int:
        with self._connect() as conn:
            return conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]

    def get_users_by_email(self, email: str) -> list[dict]:
        """Users with this (normalised, lower-case) email, the verified holder
        (there is at most one) first."""
        with self._connect() as conn:
            rows = conn.execute(
                """SELECT * FROM users WHERE email = ?
                   ORDER BY email_verified_at IS NULL, id""",
                (email,),
            ).fetchall()
        return [dict(r) for r in rows]

    def get_user_by_verified_email(self, email: str) -> Optional[dict]:
        """The user whose verified email this is, if any."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM users WHERE email = ? AND email_verified_at IS NOT NULL",
                (email,),
            ).fetchone()
        return dict(row) if row else None

    def get_admin_users(self) -> list[dict]:
        """Active, approved admins."""
        with self._connect() as conn:
            rows = conn.execute(
                """SELECT * FROM users WHERE is_admin = 1 AND is_active = 1
                   AND approval_status = 'approved' ORDER BY id"""
            ).fetchall()
        return [dict(r) for r in rows]

    def set_user_email(self, user_id: int, email: str | None, verified: bool) -> None:
        """Set a user's email. Verifying an address takes it from any other
        account that claimed it without verifying it."""
        with self._connect() as conn:
            if verified and email:
                conn.execute(
                    """UPDATE users SET email = NULL
                       WHERE email = ? AND id != ? AND email_verified_at IS NULL""",
                    (email, user_id),
                )
            conn.execute(
                "UPDATE users SET email = ?, email_verified_at = ? WHERE id = ?",
                (email, _now_iso() if verified else None, user_id),
            )

    def set_user_approval_status(self, user_id: int, status: str) -> None:
        with self._connect() as conn:
            conn.execute(
                "UPDATE users SET approval_status = ? WHERE id = ?",
                (status, user_id),
            )

    def set_user_password(
        self, user_id: int, password_hash: str, must_change: bool = False
    ) -> int:
        """Set a new password hash and bump token_version (signing the user out
        of every existing session). Returns the new token_version."""
        with self._connect() as conn:
            conn.execute(
                """UPDATE users SET password_hash = ?, must_change_password = ?,
                   token_version = token_version + 1 WHERE id = ?""",
                (password_hash, 1 if must_change else 0, user_id),
            )
            row = conn.execute(
                "SELECT token_version FROM users WHERE id = ?", (user_id,)
            ).fetchone()
        return row[0] if row else 0

    # ------ email_codes ------

    def create_email_code(
        self, user_id: int, purpose: str, code_hash: str, email: str, expires_at: str,
        requester: str | None = None,
    ) -> int:
        """Store a new code, superseding any unused code for the same purpose."""
        now = _now_iso()
        with self._connect() as conn:
            conn.execute(
                """UPDATE email_codes SET consumed_at = ?
                   WHERE user_id = ? AND purpose = ? AND consumed_at IS NULL""",
                (now, user_id, purpose),
            )
            cur = conn.execute(
                """INSERT INTO email_codes
                   (user_id, purpose, code_hash, email, created_at, expires_at, requester)
                   VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (user_id, purpose, code_hash, email, now, expires_at, requester),
            )
            return cur.lastrowid

    def get_active_email_code(self, user_id: int, purpose: str) -> Optional[dict]:
        """The newest unused code for this user and purpose (may be expired)."""
        with self._connect() as conn:
            row = conn.execute(
                """SELECT * FROM email_codes
                   WHERE user_id = ? AND purpose = ? AND consumed_at IS NULL
                   ORDER BY id DESC LIMIT 1""",
                (user_id, purpose),
            ).fetchone()
        return dict(row) if row else None

    def count_email_codes_since(
        self, user_id: int, purpose: str, since_iso: str, requester: str | None = None
    ) -> int:
        """Codes issued since ``since_iso``; only those for ``requester`` if given."""
        sql = """SELECT COUNT(*) FROM email_codes
                 WHERE user_id = ? AND purpose = ? AND created_at >= ?"""
        params: list = [user_id, purpose, since_iso]
        if requester is not None:
            sql += " AND requester = ?"
            params.append(requester)
        with self._connect() as conn:
            return conn.execute(sql, params).fetchone()[0]

    def count_email_code_failures_since(
        self, user_id: int, purpose: str, since_iso: str
    ) -> int:
        """Wrong guesses at this user's codes issued since ``since_iso``."""
        with self._connect() as conn:
            return conn.execute(
                """SELECT COALESCE(SUM(attempts), 0) FROM email_codes
                   WHERE user_id = ? AND purpose = ? AND created_at >= ?""",
                (user_id, purpose, since_iso),
            ).fetchone()[0]

    def reserve_email_code_attempt(self, code_id: int, max_attempts: int) -> int | None:
        """Atomically count a guess against an unused code. Returns the new
        attempt count, or None if the code is used up or out of attempts."""
        with self._connect() as conn:
            cur = conn.execute(
                """UPDATE email_codes SET attempts = attempts + 1
                   WHERE id = ? AND consumed_at IS NULL AND attempts < ?""",
                (code_id, max_attempts),
            )
            if cur.rowcount != 1:
                return None
            return conn.execute(
                "SELECT attempts FROM email_codes WHERE id = ?", (code_id,)
            ).fetchone()[0]

    def consume_email_code(self, code_id: int) -> bool:
        """Use a code after a correct guess: gives back the attempt reserved
        for it. False if it had already been used (a concurrent request)."""
        with self._connect() as conn:
            cur = conn.execute(
                """UPDATE email_codes SET consumed_at = ?, attempts = attempts - 1
                   WHERE id = ? AND consumed_at IS NULL""",
                (_now_iso(), code_id),
            )
            return cur.rowcount == 1

    def update_last_login(self, user_id: int) -> None:
        """Update user's last login timestamp."""
        now = _now_iso()
        with self._connect() as conn:
            conn.execute(
                "UPDATE users SET last_login = ? WHERE id = ?",
                (now, user_id),
            )

    def ensure_default_user(self, username: str, password_hash: str) -> int:
        """
        Ensure default user exists, create if not.
        The bootstrapped default user is always an admin.
        Returns the user ID.
        """
        user = self.get_user_by_username(username)
        if user:
            return user["id"]
        user_id = self.create_user(username, password_hash)
        self.set_user_admin(user_id, True)
        return user_id

    def get_athlete_profile(self, user_id: int) -> str:
        """Return the athlete profile text for a user (empty string if not set)."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT athlete_profile FROM users WHERE id = ?", (user_id,)
            ).fetchone()
        if row and row[0]:
            return row[0]
        return ""

    def get_stryd_athlete_id(self, user_id: int) -> str | None:
        """Return the Stryd athlete UUID for a user, or None if not set."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT stryd_athlete_id FROM users WHERE id = ?", (user_id,)
            ).fetchone()
        return row[0] if row and row[0] else None

    def update_stryd_athlete_id(self, user_id: int, stryd_athlete_id: str) -> None:
        """Update the Stryd athlete UUID for a user."""
        with self._connect() as conn:
            conn.execute(
                "UPDATE users SET stryd_athlete_id = ? WHERE id = ?",
                (stryd_athlete_id, user_id),
            )

    def update_athlete_profile(self, user_id: int, profile_text: str) -> None:
        """Update the athlete profile text for a user."""
        with self._connect() as conn:
            conn.execute(
                "UPDATE users SET athlete_profile = ? WHERE id = ?",
                (profile_text, user_id),
            )

    def get_race_goal(self, user_id: int) -> dict:
        """Return the race goal for a user as a dict with race_date and race_distance."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT race_date, race_distance FROM users WHERE id = ?", (user_id,)
            ).fetchone()
        if row:
            return {"race_date": row[0] or None, "race_distance": row[1] or None}
        return {"race_date": None, "race_distance": None}

    def update_race_goal(
        self,
        user_id: int,
        race_date: str | None,
        race_distance: str | None,
    ) -> None:
        """Update the race date and distance for a user."""
        with self._connect() as conn:
            conn.execute(
                "UPDATE users SET race_date = ?, race_distance = ? WHERE id = ?",
                (race_date or None, race_distance or None, user_id),
            )

    def get_display_name(self, user_id: int) -> str:
        """Return the display name for a user (empty string if not set)."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT display_name FROM users WHERE id = ?", (user_id,)
            ).fetchone()
        return row[0] if row and row[0] else ""

    def update_user_info(self, user_id: int, display_name: str, username: str) -> None:
        """Update the display name and login username for a user."""
        with self._connect() as conn:
            conn.execute(
                "UPDATE users SET display_name = ?, username = ? WHERE id = ?",
                (display_name, username, user_id),
            )

    def get_default_user_id(self) -> int | None:
        """Return the ID of the first (default) user, or None if no users exist."""
        with self._connect() as conn:
            row = conn.execute("SELECT id FROM users ORDER BY id ASC LIMIT 1").fetchone()
        return row[0] if row else None

    def get_stryd_credentials(self, user_id: int) -> dict:
        """Return Stryd credentials for a user as {stryd_email, stryd_password}."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT stryd_email, stryd_password FROM users WHERE id = ?",
                (user_id,),
            ).fetchone()
        if row:
            return {"stryd_email": row[0] or "", "stryd_password": row[1] or ""}
        return {"stryd_email": "", "stryd_password": ""}

    def update_stryd_credentials(
        self, user_id: int, stryd_email: str, stryd_password: str
    ) -> None:
        """Update Stryd login credentials for a user."""
        with self._connect() as conn:
            conn.execute(
                "UPDATE users SET stryd_email = ?, stryd_password = ? WHERE id = ?",
                (stryd_email, stryd_password, user_id),
            )

    # ------ Strava OAuth tokens ------

    def get_user_by_strava_athlete_id(self, strava_athlete_id: str) -> Optional[dict]:
        """Find a user by their Strava athlete ID."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM users WHERE strava_athlete_id = ?",
                (str(strava_athlete_id),),
            ).fetchone()
        return dict(row) if row else None

    def get_strava_tokens(self, user_id: int) -> Optional[dict]:
        """Return Strava OAuth tokens for a user, or None if not connected."""
        with self._connect() as conn:
            row = conn.execute(
                """SELECT strava_access_token, strava_refresh_token,
                          strava_token_expires_at, strava_athlete_id
                   FROM users WHERE id = ?""",
                (user_id,),
            ).fetchone()
        if row and row[0]:
            return {
                "strava_access_token": row[0],
                "strava_refresh_token": row[1],
                "strava_token_expires_at": row[2],
                "strava_athlete_id": row[3],
            }
        return None

    def save_strava_tokens(
        self,
        user_id: int,
        access_token: str,
        refresh_token: str,
        expires_at: int,
        strava_athlete_id: str | None = None,
    ) -> None:
        """Save (or update) Strava OAuth tokens for a user."""
        with self._connect() as conn:
            if strava_athlete_id is not None:
                conn.execute(
                    """UPDATE users
                       SET strava_access_token = ?, strava_refresh_token = ?,
                           strava_token_expires_at = ?, strava_athlete_id = ?
                       WHERE id = ?""",
                    (access_token, refresh_token, expires_at, strava_athlete_id, user_id),
                )
            else:
                conn.execute(
                    """UPDATE users
                       SET strava_access_token = ?, strava_refresh_token = ?,
                           strava_token_expires_at = ?
                       WHERE id = ?""",
                    (access_token, refresh_token, expires_at, user_id),
                )

    def clear_strava_tokens(self, user_id: int) -> None:
        """Remove all Strava credentials for a user."""
        with self._connect() as conn:
            conn.execute(
                """UPDATE users
                   SET strava_access_token = NULL, strava_refresh_token = NULL,
                       strava_token_expires_at = NULL
                   WHERE id = ?""",
                (user_id,),
            )

    def save_strava_webhook_subscription_id(
        self, user_id: int, subscription_id: int
    ) -> None:
        """Store the Strava webhook subscription ID for the user."""
        with self._connect() as conn:
            conn.execute(
                "UPDATE users SET strava_webhook_subscription_id = ? WHERE id = ?",
                (subscription_id, user_id),
            )

    def get_strava_webhook_subscription_id(self, user_id: int) -> int | None:
        """Return the stored Strava webhook subscription ID, or None."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT strava_webhook_subscription_id FROM users WHERE id = ?",
                (user_id,),
            ).fetchone()
        return row[0] if row and row[0] is not None else None

    def update_run_name(self, run_id: int, name: str) -> None:
        """Update the display name of a run."""
        with self._connect() as conn:
            conn.execute(
                "UPDATE runs SET name = ? WHERE id = ?",
                (name, run_id),
            )

    def update_run_rss(self, run_id: int, stryd_rss: float) -> None:
        """Set stryd_rss for a run."""
        with self._connect() as conn:
            conn.execute(
                "UPDATE runs SET stryd_rss = ? WHERE id = ?",
                (stryd_rss, run_id),
            )

    def update_run_strava_data(
        self,
        run_id: int,
        strava_activity_id: str | None = None,
        strava_map_polyline: str | None = None,
    ) -> None:
        """Update Strava activity ID and/or map polyline for a run."""
        with self._connect() as conn:
            conn.execute(
                """UPDATE runs
                   SET strava_activity_id = COALESCE(?, strava_activity_id),
                       strava_map_polyline = COALESCE(?, strava_map_polyline)
                   WHERE id = ?""",
                (strava_activity_id, strava_map_polyline, run_id),
            )

    def get_run_by_strava_id(
        self, strava_activity_id: str, user_id: int = 1
    ) -> Optional[dict]:
        """Get a run by its Strava activity ID."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM runs WHERE strava_activity_id = ? AND user_id = ?",
                (str(strava_activity_id), user_id),
            ).fetchone()
        return dict(row) if row else None

    def get_runs_on_date(self, date: str, user_id: int = 1) -> list[dict]:
        """Get all runs for a specific date."""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM runs WHERE date = ? AND user_id = ? ORDER BY id ASC",
                (date, user_id),
            ).fetchall()
        return [dict(r) for r in rows]

    def get_unlinked_runs(self, user_id: int = 1) -> list[dict]:
        """Return all runs that have no Strava activity ID linked yet."""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM runs WHERE strava_activity_id IS NULL AND user_id = ? ORDER BY date ASC",
                (user_id,),
            ).fetchall()
        return [dict(r) for r in rows]

    def get_user_password_hash(self, user_id: int) -> str | None:
        """Return the stored password hash for the given user, or None."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT password_hash FROM users WHERE id = ?", (user_id,)
            ).fetchone()
        return row[0] if row else None

    # ------ device_tokens ------

    DEVICE_TOKEN_KINDS = ("token", "fid")

    def upsert_device_token(
        self,
        user_id: int,
        token: str,
        platform: str = "android",
        kind: str = "token",
    ) -> None:
        """Register a push target for a user.

        ``kind`` is ``"token"`` for an FCM registration token (what app
        builds before the FID migration send) or ``"fid"`` for a Firebase
        Installation ID. ``token`` holds the value either way.
        """
        if kind not in self.DEVICE_TOKEN_KINDS:
            raise ValueError(f"Unknown device token kind: {kind!r}")
        now = _now_iso()
        with self._connect() as conn:
            conn.execute(
                """INSERT INTO device_tokens (user_id, token, platform, kind, created_at)
                   VALUES (?, ?, ?, ?, ?)
                   ON CONFLICT(token) DO UPDATE SET
                     user_id = excluded.user_id,
                     platform = excluded.platform,
                     kind = excluded.kind""",
                (user_id, token, platform, kind, now),
            )

    def get_device_tokens_for_user(self, user_id: int) -> list[dict]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM device_tokens WHERE user_id = ?",
                (user_id,),
            ).fetchall()
        return [dict(r) for r in rows]

    def delete_device_token(self, token: str, user_id: int | None = None) -> None:
        with self._connect() as conn:
            if user_id is not None:
                conn.execute(
                    "DELETE FROM device_tokens WHERE token = ? AND user_id = ?",
                    (token, user_id),
                )
            else:
                conn.execute("DELETE FROM device_tokens WHERE token = ?", (token,))

    # ------ strava_routes ------

    def upsert_strava_routes(self, user_id: int, routes: list[dict]) -> None:
        """Cache Strava saved routes for a user. Each dict must have strava_route_id,
        name, distance_m, start_lat, start_lng, polyline. Upserts on (user_id, strava_route_id)."""
        now = _now_iso()
        with self._connect() as conn:
            for r in routes:
                conn.execute(
                    """INSERT INTO strava_routes
                       (user_id, strava_route_id, name, distance_m, start_lat, start_lng, polyline, cached_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                       ON CONFLICT(user_id, strava_route_id) DO UPDATE SET
                         name = excluded.name,
                         distance_m = excluded.distance_m,
                         start_lat = excluded.start_lat,
                         start_lng = excluded.start_lng,
                         polyline = excluded.polyline,
                         cached_at = excluded.cached_at""",
                    (user_id, r["strava_route_id"], r.get("name"), r.get("distance_m"),
                     r.get("start_lat"), r.get("start_lng"), r.get("polyline"), now),
                )

    def get_strava_routes(self, user_id: int) -> list[dict]:
        """Return all cached Strava saved routes for a user."""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM strava_routes WHERE user_id = ? ORDER BY name",
                (user_id,),
            ).fetchall()
        return [dict(r) for r in rows]

    def get_runs_with_polylines(self, user_id: int, limit: int = 200) -> list[dict]:
        """Return the most recent runs that have a Strava map polyline, ordered newest first."""
        with self._connect() as conn:
            rows = conn.execute(
                """SELECT id, name, date, distance_m, strava_map_polyline, strava_activity_id
                   FROM runs
                   WHERE user_id = ?
                     AND strava_map_polyline IS NOT NULL
                     AND strava_map_polyline != ''
                   ORDER BY date DESC, id DESC
                   LIMIT ?""",
                (user_id, limit),
            ).fetchall()
        return [dict(r) for r in rows]
