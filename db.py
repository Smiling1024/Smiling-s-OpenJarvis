"""Dual PostgreSQL / SQLite persistence layer for LifeRebuild Personal Life OS."""

from __future__ import annotations

import calendar
import json
import math
import os
import re
import shutil
import sqlite3
import threading
import time
from contextlib import contextmanager
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Iterable, Iterator
from zoneinfo import ZoneInfo

HKT_TZ = ZoneInfo("Asia/Hong_Kong")


def get_logical_today_hkt(now_dt: datetime | None = None) -> str:
    """Return YYYY-MM-DD in Asia/Hong_Kong shifted back 2 hours (02:00 AM HKT rollover)."""
    current = now_dt.astimezone(HKT_TZ) if now_dt is not None else datetime.now(HKT_TZ)
    return (current - timedelta(hours=2)).date().isoformat()

DATABASE_URL = (os.environ.get("DATABASE_URL") or "").strip()
if DATABASE_URL.startswith("postgres://"):
    DATABASE_URL = "postgresql://" + DATABASE_URL[len("postgres://") :]
USE_POSTGRES = DATABASE_URL.startswith("postgresql://")

BASE_DIR = Path(__file__).resolve().parent
DB_PATH = Path(os.environ.get("LIFEREBUILD_DB_PATH") or (BASE_DIR / "jarvis.db"))
DB_PATH.parent.mkdir(parents=True, exist_ok=True)

_SERIAL_TABLES = {
    "tasks",
    "habits",
    "habit_logs",
    "workouts",
    "workout_templates",
    "nutrition_logs",
    "water_logs",
    "goals",
    "goal_steps",
    "chat_messages",
    "reading_notes",
    "study_logs",
    "practice_skills",
    "practice_logs",
    "lapse_lessons",
    "finance_categories",
    "finance_transactions",
    "email_alerts",
    "push_subscriptions",
    "watched_sites",
    "companion_captures",
    "webauthn_credentials",
    "auto_tick_rules",
}

_PG_NOW_EXPR = "to_char(NOW() AT TIME ZONE 'UTC', 'YYYY-MM-DD HH24:MI:SS')"
_INSERT_TBL_RE = re.compile(r"^\s*INSERT\s+INTO\s+([a-zA-Z_][a-zA-Z0-9_]*)\b", re.IGNORECASE)


class _HybridRow(dict):
    """Dict-like row supporting both column-name lookup and positional integer indexing like sqlite3.Row."""

    def __getitem__(self, key: str | int) -> Any:
        if isinstance(key, int):
            return list(self.values())[key]
        return super().__getitem__(key)


def _qmark_to_pct(sql: str, escape_pct: bool = True) -> str:
    out: list[str] = []
    in_sq = False
    i = 0
    n = len(sql)
    while i < n:
        ch = sql[i]
        if ch == "'":
            out.append(ch)
            if in_sq and i + 1 < n and sql[i + 1] == "'":
                out.append("'")
                i += 2
                continue
            in_sq = not in_sq
        elif ch == "%" and escape_pct:
            out.append("%%")
        elif ch == "?" and not in_sq:
            out.append("%s")
        else:
            out.append(ch)
        i += 1
    return "".join(out)


def _translate_pg_sql(sql: str, for_executemany: bool = False, escape_pct: bool = True) -> tuple[str, bool]:
    s = sql.strip()
    has_semi = s.endswith(";")
    if has_semi:
        s = s[:-1].rstrip()

    s = re.sub(r"datetime\s*\(\s*'now'\s*\)", _PG_NOW_EXPR, s, flags=re.IGNORECASE)
    was_or_ignore = bool(re.match(r"^\s*INSERT\s+OR\s+IGNORE\s+INTO\b", s, flags=re.IGNORECASE))
    if was_or_ignore:
        s = re.sub(r"^\s*INSERT\s+OR\s+IGNORE\s+INTO\b", "INSERT INTO", s, count=1, flags=re.IGNORECASE)
        if not re.search(r"\bON\s+CONFLICT\b", s, flags=re.IGNORECASE):
            s = f"{s} ON CONFLICT DO NOTHING"

    s = _qmark_to_pct(s, escape_pct=escape_pct)

    want_returning = False
    if not for_executemany:
        m = _INSERT_TBL_RE.match(s)
        if m and m.group(1).lower() in _SERIAL_TABLES and not re.search(r"\bRETURNING\b", s, flags=re.IGNORECASE):
            s = f"{s} RETURNING id"
            want_returning = True

    if has_semi:
        s = f"{s};"
    return s, want_returning


class _PgCursorWrapper:
    def __init__(self, cur: Any, lastrowid: int | None = None, has_returning: bool = False) -> None:
        self._cur = cur
        self.lastrowid = lastrowid
        self._has_returning = has_returning

    def fetchone(self) -> _HybridRow | None:
        if self._has_returning:
            return None
        row = self._cur.fetchone()
        return _HybridRow(row) if row is not None else None

    def fetchall(self) -> list[_HybridRow]:
        if self._has_returning:
            return []
        return [_HybridRow(r) for r in self._cur.fetchall()]

    def __getattr__(self, name: str) -> Any:
        return getattr(self._cur, name)


class _PgConnWrapper:
    def __init__(self, raw_conn: Any) -> None:
        self._conn = raw_conn

    def execute(self, sql: str, params: Iterable[Any] = ()) -> _PgCursorWrapper:
        from psycopg2.extras import RealDictCursor

        pg_sql, want_ret = _translate_pg_sql(sql, for_executemany=False, escape_pct=True)
        cur = self._conn.cursor(cursor_factory=RealDictCursor)
        cur.execute(pg_sql, tuple(params) if params is not None else ())
        last_id: int | None = None
        if want_ret:
            row = cur.fetchone()
            if row and "id" in row:
                last_id = int(row["id"])
        return _PgCursorWrapper(cur, lastrowid=last_id, has_returning=want_ret)

    def executemany(self, sql: str, seq_of_params: Iterable[Iterable[Any]]) -> _PgCursorWrapper:
        from psycopg2.extras import RealDictCursor

        pg_sql, _ = _translate_pg_sql(sql, for_executemany=True, escape_pct=True)
        cur = self._conn.cursor(cursor_factory=RealDictCursor)
        cur.executemany(pg_sql, [tuple(p) for p in seq_of_params])
        return _PgCursorWrapper(cur)

    def executescript(self, script: str) -> None:
        cur = self._conn.cursor()
        for stmt in script.split(";"):
            cleaned = stmt.strip()
            if cleaned:
                pg_stmt, _ = _translate_pg_sql(cleaned, for_executemany=True, escape_pct=False)
                cur.execute(pg_stmt)

    def commit(self) -> None:
        self._conn.commit()

    def rollback(self) -> None:
        self._conn.rollback()

    def close(self) -> None:
        self._conn.close()


_PG_POOL: Any = None
_PG_POOL_LOCK = threading.Lock()
_PG_CONN_LAST_USED: dict[int, float] = {}
_PG_PING_INTERVAL = 20.0


def _pg_dsn() -> str:
    dsn = DATABASE_URL
    if "sslmode=" not in dsn:
        sep = "&" if "?" in dsn else "?"
        dsn = f"{dsn}{sep}sslmode=prefer"
    return dsn


def _get_pg_pool() -> Any:
    global _PG_POOL
    if _PG_POOL is not None:
        return _PG_POOL
    with _PG_POOL_LOCK:
        if _PG_POOL is None:
            from psycopg2.pool import ThreadedConnectionPool

            _PG_POOL = ThreadedConnectionPool(
                minconn=1,
                maxconn=8,
                dsn=_pg_dsn(),
                keepalives=1,
                keepalives_idle=30,
                keepalives_interval=10,
                keepalives_count=5,
                connect_timeout=10,
            )
    return _PG_POOL


def _acquire_pg_conn(pool: Any) -> Any:
    import psycopg2
    from psycopg2.extensions import STATUS_READY

    for attempt in range(2):
        raw = pool.getconn()
        if getattr(raw, "closed", 0):
            _PG_CONN_LAST_USED.pop(id(raw), None)
            try:
                pool.putconn(raw, close=True)
            except Exception:
                pass
            continue
        try:
            if raw.status != STATUS_READY:
                raw.rollback()
        except Exception:
            _PG_CONN_LAST_USED.pop(id(raw), None)
            try:
                pool.putconn(raw, close=True)
            except Exception:
                pass
            continue
        last_used = _PG_CONN_LAST_USED.get(id(raw), 0.0)
        if attempt == 0 and (time.monotonic() - last_used) > _PG_PING_INTERVAL:
            try:
                cur = raw.cursor()
                cur.execute("SELECT 1")
                cur.close()
                raw.rollback()
            except (psycopg2.OperationalError, psycopg2.InterfaceError, Exception):
                _PG_CONN_LAST_USED.pop(id(raw), None)
                try:
                    pool.putconn(raw, close=True)
                except Exception:
                    pass
                continue
        return raw
    return pool.getconn()


def _release_pg_conn(pool: Any, raw: Any, broken: bool = False) -> None:
    is_broken = broken or bool(getattr(raw, "closed", 0))
    if is_broken:
        _PG_CONN_LAST_USED.pop(id(raw), None)
    else:
        _PG_CONN_LAST_USED[id(raw)] = time.monotonic()
    try:
        pool.putconn(raw, close=is_broken)
    except Exception:
        try:
            raw.close()
        except Exception:
            pass


@contextmanager
def get_conn() -> Iterator[Any]:
    if USE_POSTGRES:
        import psycopg2

        pool = _get_pg_pool()
        raw = _acquire_pg_conn(pool)
        wrapper = _PgConnWrapper(raw)
        broken = False
        try:
            yield wrapper
            wrapper.commit()
        except Exception as exc:
            if isinstance(exc, (psycopg2.OperationalError, psycopg2.InterfaceError)) or getattr(raw, "closed", 0):
                broken = True
            else:
                try:
                    wrapper.rollback()
                except Exception:
                    broken = True
            raise
        finally:
            _release_pg_conn(pool, raw, broken=broken)
        return

    conn = sqlite3.connect(str(DB_PATH), timeout=15.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON;")
    conn.execute("PRAGMA journal_mode = WAL;")
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def _ensure_column(conn: Any, table: str, column: str, definition: str) -> None:
    if USE_POSTGRES:
        pg_def = re.sub(r"\bREAL\b", "DOUBLE PRECISION", definition, flags=re.IGNORECASE)
        pg_def = re.sub(r"\bINTEGER\b", "INTEGER", pg_def, flags=re.IGNORECASE)
        conn.execute(f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS {column} {pg_def}")
        return
    cols = {r["name"] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}
    if column not in cols:
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")


def _ddl_for_backend(sqlite_ddl: str) -> str:
    if not USE_POSTGRES:
        return sqlite_ddl
    pg = sqlite_ddl
    pg = re.sub(r"\bINTEGER\s+PRIMARY\s+KEY\s+AUTOINCREMENT\b", "SERIAL PRIMARY KEY", pg, flags=re.IGNORECASE)
    pg = re.sub(r"\bREAL\b", "DOUBLE PRECISION", pg, flags=re.IGNORECASE)
    pg = re.sub(r"\(\s*datetime\s*\(\s*'now'\s*\)\s*\)", f"({_PG_NOW_EXPR})", pg, flags=re.IGNORECASE)
    return pg


def init_db(today_str: str | None = None) -> None:
    """Create schema and run safe migrations without auto-seeding dummy user records."""
    ts = today_str or get_logical_today_hkt()
    with get_conn() as conn:
        conn.executescript(
            _ddl_for_backend(
                """
            CREATE TABLE IF NOT EXISTS settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS tasks (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                date TEXT NOT NULL,
                title TEXT NOT NULL,
                scheduled_time TEXT DEFAULT '',
                duration_min INTEGER NOT NULL DEFAULT 30,
                category TEXT DEFAULT 'focus',
                sort_order INTEGER NOT NULL DEFAULT 0,
                completed INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL DEFAULT (datetime('now'))
            );

            CREATE TABLE IF NOT EXISTS habits (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                title TEXT NOT NULL,
                icon TEXT DEFAULT 'check',
                color TEXT DEFAULT 'sage',
                target_label TEXT DEFAULT 'Daily',
                routine_period TEXT NOT NULL DEFAULT 'morning',
                sort_order INTEGER NOT NULL DEFAULT 0,
                active INTEGER NOT NULL DEFAULT 1,
                created_at TEXT NOT NULL DEFAULT (datetime('now'))
            );

            CREATE TABLE IF NOT EXISTS habit_logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                habit_id INTEGER NOT NULL,
                date TEXT NOT NULL,
                completed INTEGER NOT NULL DEFAULT 1,
                UNIQUE(habit_id, date),
                FOREIGN KEY (habit_id) REFERENCES habits(id) ON DELETE CASCADE
            );

            CREATE TABLE IF NOT EXISTS workouts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                date TEXT NOT NULL,
                exercise TEXT NOT NULL,
                sets INTEGER NOT NULL DEFAULT 1,
                reps INTEGER NOT NULL DEFAULT 10,
                weight_kg REAL NOT NULL DEFAULT 0,
                notes TEXT DEFAULT '',
                created_at TEXT NOT NULL DEFAULT (datetime('now'))
            );

            CREATE TABLE IF NOT EXISTS workout_templates (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL UNIQUE,
                split_tag TEXT NOT NULL DEFAULT 'Strength',
                exercises_json TEXT NOT NULL,
                sort_order INTEGER NOT NULL DEFAULT 0
            );

            CREATE TABLE IF NOT EXISTS nutrition_logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                date TEXT NOT NULL,
                name TEXT NOT NULL,
                meal TEXT DEFAULT 'snack',
                calories INTEGER NOT NULL DEFAULT 0,
                protein_g REAL NOT NULL DEFAULT 0,
                carbs_g REAL NOT NULL DEFAULT 0,
                fat_g REAL NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL DEFAULT (datetime('now'))
            );

            CREATE TABLE IF NOT EXISTS water_logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                date TEXT NOT NULL,
                amount_ml INTEGER NOT NULL,
                created_at TEXT NOT NULL DEFAULT (datetime('now'))
            );

            CREATE TABLE IF NOT EXISTS checkins (
                date TEXT PRIMARY KEY,
                mood INTEGER NOT NULL DEFAULT 7,
                energy INTEGER NOT NULL DEFAULT 7,
                sleep_hours REAL NOT NULL DEFAULT 7.5,
                sleep_quality INTEGER NOT NULL DEFAULT 7,
                journal TEXT NOT NULL DEFAULT '',
                steps INTEGER NOT NULL DEFAULT 0,
                active_kcal INTEGER NOT NULL DEFAULT 0,
                updated_at TEXT NOT NULL DEFAULT (datetime('now'))
            );

            CREATE TABLE IF NOT EXISTS goals (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                title TEXT NOT NULL,
                category TEXT NOT NULL DEFAULT 'personal',
                timeframe TEXT NOT NULL DEFAULT 'monthly',
                due_date TEXT DEFAULT '',
                notes TEXT DEFAULT '',
                archived INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL DEFAULT (datetime('now'))
            );

            CREATE TABLE IF NOT EXISTS goal_steps (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                goal_id INTEGER NOT NULL,
                title TEXT NOT NULL,
                completed INTEGER NOT NULL DEFAULT 0,
                sort_order INTEGER NOT NULL DEFAULT 0,
                FOREIGN KEY (goal_id) REFERENCES goals(id) ON DELETE CASCADE
            );

            CREATE TABLE IF NOT EXISTS chat_messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                date TEXT NOT NULL,
                room TEXT NOT NULL DEFAULT 'coach',
                role TEXT NOT NULL,
                content TEXT NOT NULL,
                actions_json TEXT DEFAULT '[]',
                image_data TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL DEFAULT (datetime('now'))
            );

            CREATE TABLE IF NOT EXISTS daily_briefings (
                date TEXT PRIMARY KEY,
                briefing TEXT NOT NULL,
                schedule_json TEXT DEFAULT '[]',
                updated_at TEXT NOT NULL DEFAULT (datetime('now'))
            );

            CREATE TABLE IF NOT EXISTS health_insights (
                date TEXT PRIMARY KEY,
                headline TEXT NOT NULL,
                macro_advice TEXT NOT NULL,
                recovery_advice TEXT NOT NULL,
                action_items_json TEXT DEFAULT '[]',
                updated_at TEXT NOT NULL DEFAULT (datetime('now'))
            );

            CREATE TABLE IF NOT EXISTS reading_notes (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                date TEXT NOT NULL,
                source_url TEXT DEFAULT '',
                source_title TEXT DEFAULT '',
                question TEXT NOT NULL,
                summary TEXT NOT NULL,
                best_solution TEXT NOT NULL,
                takeaways_json TEXT DEFAULT '[]',
                created_at TEXT NOT NULL DEFAULT (datetime('now'))
            );

            CREATE TABLE IF NOT EXISTS body_weight_logs (
                date TEXT PRIMARY KEY,
                weight_kg REAL NOT NULL,
                updated_at TEXT NOT NULL DEFAULT (datetime('now'))
            );

            CREATE TABLE IF NOT EXISTS workout_insights (
                date TEXT PRIMARY KEY,
                summary TEXT NOT NULL,
                weekly_volume_kg REAL NOT NULL DEFAULT 0,
                monthly_volume_kg REAL NOT NULL DEFAULT 0,
                recommendations_json TEXT DEFAULT '[]',
                updated_at TEXT NOT NULL DEFAULT (datetime('now'))
            );

            CREATE TABLE IF NOT EXISTS study_logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                date TEXT NOT NULL,
                subject TEXT NOT NULL,
                duration_min INTEGER NOT NULL DEFAULT 30,
                focus_rating INTEGER NOT NULL DEFAULT 7,
                notes TEXT DEFAULT '',
                created_at TEXT NOT NULL DEFAULT (datetime('now'))
            );

            CREATE TABLE IF NOT EXISTS practice_skills (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL UNIQUE,
                metric_unit TEXT NOT NULL DEFAULT 'score',
                target_label TEXT DEFAULT '',
                created_at TEXT NOT NULL DEFAULT (datetime('now'))
            );

            CREATE TABLE IF NOT EXISTS practice_logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                skill_id INTEGER NOT NULL REFERENCES practice_skills(id) ON DELETE CASCADE,
                skill_name TEXT NOT NULL,
                date TEXT NOT NULL,
                duration_min INTEGER NOT NULL DEFAULT 30,
                metric_value REAL NOT NULL DEFAULT 0,
                metric_unit TEXT NOT NULL DEFAULT 'score',
                notes TEXT DEFAULT '',
                created_at TEXT NOT NULL DEFAULT (datetime('now'))
            );

            CREATE TABLE IF NOT EXISTS monthly_reviews (
                month TEXT PRIMARY KEY,
                headline TEXT NOT NULL,
                executive_summary TEXT NOT NULL,
                overall_grade TEXT NOT NULL DEFAULT 'B',
                section_grades_json TEXT DEFAULT '{}',
                domain_highlights_json TEXT DEFAULT '{}',
                recommendations_json TEXT DEFAULT '[]',
                metrics_json TEXT DEFAULT '{}',
                updated_at TEXT NOT NULL DEFAULT (datetime('now'))
            );

            CREATE TABLE IF NOT EXISTS lapse_lessons (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                habit_id INTEGER,
                target_name TEXT NOT NULL,
                target_type TEXT NOT NULL DEFAULT 'habit',
                days_lapsed INTEGER NOT NULL DEFAULT 14,
                reason TEXT NOT NULL,
                solution TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'active',
                created_at TEXT NOT NULL DEFAULT (datetime('now'))
            );

            CREATE TABLE IF NOT EXISTS finance_categories (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                kind TEXT NOT NULL DEFAULT 'expense',
                color TEXT NOT NULL DEFAULT '#7A98B3',
                is_default INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL DEFAULT (datetime('now'))
            );

            CREATE TABLE IF NOT EXISTS finance_transactions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                date TEXT NOT NULL,
                tx_type TEXT NOT NULL,
                category_id INTEGER REFERENCES finance_categories(id) ON DELETE SET NULL,
                category_name TEXT NOT NULL DEFAULT '',
                category_color TEXT NOT NULL DEFAULT '#7A98B3',
                amount REAL NOT NULL,
                note TEXT DEFAULT '',
                created_at TEXT NOT NULL DEFAULT (datetime('now'))
            );

            CREATE TABLE IF NOT EXISTS email_alerts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                message_id TEXT UNIQUE NOT NULL,
                subject TEXT NOT NULL,
                sender TEXT DEFAULT '',
                received_at TEXT DEFAULT '',
                category TEXT NOT NULL DEFAULT 'urgent',
                summary TEXT NOT NULL,
                action_title TEXT DEFAULT '',
                action_date TEXT DEFAULT '',
                action_time TEXT DEFAULT '09:00',
                dismissed INTEGER NOT NULL DEFAULT 0,
                added_to_plan INTEGER NOT NULL DEFAULT 0,
                telegram_sent INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL DEFAULT (datetime('now'))
            );

            CREATE TABLE IF NOT EXISTS seen_emails (
                message_id TEXT PRIMARY KEY,
                seen_at TEXT NOT NULL DEFAULT (datetime('now'))
            );

            CREATE TABLE IF NOT EXISTS push_subscriptions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                endpoint TEXT UNIQUE NOT NULL,
                p256dh TEXT NOT NULL,
                auth TEXT NOT NULL,
                user_agent TEXT DEFAULT '',
                created_at TEXT NOT NULL DEFAULT (datetime('now'))
            );

            CREATE TABLE IF NOT EXISTS watched_sites (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL DEFAULT '',
                url TEXT NOT NULL,
                enabled INTEGER NOT NULL DEFAULT 1,
                last_hash TEXT NOT NULL DEFAULT '',
                last_excerpt TEXT NOT NULL DEFAULT '',
                last_summary TEXT NOT NULL DEFAULT '',
                last_checked_at TEXT NOT NULL DEFAULT '',
                last_changed_at TEXT NOT NULL DEFAULT '',
                last_status TEXT NOT NULL DEFAULT 'Pending',
                created_at TEXT NOT NULL DEFAULT (datetime('now'))
            );

            CREATE TABLE IF NOT EXISTS companion_captures (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                title TEXT NOT NULL DEFAULT '',
                url TEXT NOT NULL DEFAULT '',
                page_text TEXT NOT NULL DEFAULT '',
                ai_advice TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL DEFAULT (datetime('now'))
            );

            CREATE TABLE IF NOT EXISTS monthly_benchmarks (
                month TEXT PRIMARY KEY,
                locked INTEGER NOT NULL DEFAULT 1,
                study_hours_a REAL NOT NULL DEFAULT 45.0,
                gym_sessions_a INTEGER NOT NULL DEFAULT 12,
                habits_rate_a REAL NOT NULL DEFAULT 85.0,
                nutrition_days_a INTEGER NOT NULL DEFAULT 18,
                savings_rate_a REAL NOT NULL DEFAULT 25.0,
                sleep_hours_a REAL NOT NULL DEFAULT 7.5,
                mood_score_a REAL NOT NULL DEFAULT 7.5,
                calibration_note TEXT NOT NULL DEFAULT '',
                basis_json TEXT NOT NULL DEFAULT '{}',
                locked_at TEXT NOT NULL DEFAULT (datetime('now'))
            );

            CREATE TABLE IF NOT EXISTS webauthn_credentials (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                credential_id TEXT UNIQUE NOT NULL,
                public_key_pem TEXT NOT NULL,
                alg INTEGER NOT NULL DEFAULT -7,
                sign_count INTEGER NOT NULL DEFAULT 0,
                device_label TEXT NOT NULL DEFAULT 'iPhone / iPad Passkey',
                created_at TEXT NOT NULL DEFAULT (datetime('now'))
            );

            CREATE TABLE IF NOT EXISTS webauthn_challenges (
                token TEXT PRIMARY KEY,
                kind TEXT NOT NULL,
                rp_id TEXT NOT NULL,
                challenge_b64 TEXT NOT NULL,
                expires_at BIGINT NOT NULL,
                created_at TEXT NOT NULL DEFAULT (datetime('now'))
            );

            CREATE TABLE IF NOT EXISTS auto_tick_rules (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                metric TEXT NOT NULL,
                threshold REAL NOT NULL,
                habit_id INTEGER NOT NULL REFERENCES habits(id) ON DELETE CASCADE,
                enabled INTEGER NOT NULL DEFAULT 1,
                last_notified_date TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL DEFAULT (datetime('now'))
            );

            CREATE INDEX IF NOT EXISTS idx_tasks_date ON tasks(date);
            CREATE INDEX IF NOT EXISTS idx_habit_logs_date ON habit_logs(date);
            CREATE INDEX IF NOT EXISTS idx_workouts_date ON workouts(date);
            CREATE INDEX IF NOT EXISTS idx_nutrition_date ON nutrition_logs(date);
            CREATE INDEX IF NOT EXISTS idx_water_date ON water_logs(date);
            CREATE INDEX IF NOT EXISTS idx_chat_date ON chat_messages(date);
            CREATE INDEX IF NOT EXISTS idx_goal_steps_goal ON goal_steps(goal_id);
            CREATE INDEX IF NOT EXISTS idx_reading_date ON reading_notes(date);
            CREATE INDEX IF NOT EXISTS idx_study_date ON study_logs(date);
            CREATE INDEX IF NOT EXISTS idx_practice_date ON practice_logs(date);
            CREATE INDEX IF NOT EXISTS idx_practice_skill ON practice_logs(skill_name);
            CREATE INDEX IF NOT EXISTS idx_lapse_created ON lapse_lessons(created_at);
            CREATE INDEX IF NOT EXISTS idx_finance_tx_date ON finance_transactions(date);
            CREATE INDEX IF NOT EXISTS idx_email_alerts_dismissed ON email_alerts(dismissed, id);
            CREATE INDEX IF NOT EXISTS idx_watched_sites_enabled ON watched_sites(enabled, id);
            """
            )
        )

        # Safe migrations for pre-existing DB from v1/v2
        _ensure_column(conn, "tasks", "duration_min", "INTEGER NOT NULL DEFAULT 30")
        _ensure_column(conn, "tasks", "sort_order", "INTEGER NOT NULL DEFAULT 0")
        _ensure_column(conn, "tasks", "importance", "INTEGER NOT NULL DEFAULT 5")
        _ensure_column(conn, "tasks", "deadline_date", "TEXT NOT NULL DEFAULT ''")
        _ensure_column(conn, "tasks", "progress_pct", "INTEGER NOT NULL DEFAULT 0")
        _ensure_column(conn, "habits", "routine_period", "TEXT NOT NULL DEFAULT 'morning'")
        _ensure_column(conn, "habits", "recurrence", "TEXT NOT NULL DEFAULT 'daily'")
        _ensure_column(conn, "habits", "scheduled_time", "TEXT NOT NULL DEFAULT ''")
        _ensure_column(conn, "habits", "bare_minimum", "TEXT NOT NULL DEFAULT ''")
        _ensure_column(conn, "habits", "difficulty_tier", "INTEGER NOT NULL DEFAULT 1")
        _ensure_column(conn, "habits", "difficulty_tiers_json", "TEXT NOT NULL DEFAULT '[]'")
        _ensure_column(conn, "habits", "log_category", "TEXT NOT NULL DEFAULT ''")
        _ensure_column(conn, "habits", "metric_type", "TEXT NOT NULL DEFAULT 'manual'")
        _ensure_column(conn, "habits", "dummy_target", "REAL NOT NULL DEFAULT 0")
        _ensure_column(conn, "habits", "tier1_target", "REAL NOT NULL DEFAULT 0")
        _ensure_column(conn, "habits", "tier2_target", "REAL NOT NULL DEFAULT 0")
        _ensure_column(conn, "habits", "tier3_target", "REAL NOT NULL DEFAULT 0")
        _ensure_column(conn, "habits", "evolution_notice", "TEXT NOT NULL DEFAULT ''")
        _ensure_column(conn, "habits", "last_evolved_date", "TEXT NOT NULL DEFAULT ''")
        _ensure_column(conn, "habit_logs", "mode", "TEXT NOT NULL DEFAULT 'full'")
        _ensure_column(conn, "habit_logs", "tier_achieved", "INTEGER NOT NULL DEFAULT 1")
        _ensure_column(conn, "habit_logs", "metric_value", "REAL NOT NULL DEFAULT 0")
        _ensure_column(conn, "monthly_reviews", "overall_grade", "TEXT NOT NULL DEFAULT 'B'")
        _ensure_column(conn, "monthly_reviews", "section_grades_json", "TEXT NOT NULL DEFAULT '{}'")
        _ensure_column(conn, "email_alerts", "push_sent", "INTEGER NOT NULL DEFAULT 0")
        _ensure_column(conn, "chat_messages", "room", "TEXT NOT NULL DEFAULT 'coach'")
        _ensure_column(conn, "chat_messages", "image_data", "TEXT NOT NULL DEFAULT ''")
        _ensure_column(conn, "checkins", "steps", "INTEGER NOT NULL DEFAULT 0")
        _ensure_column(conn, "checkins", "active_kcal", "INTEGER NOT NULL DEFAULT 0")
        _ensure_column(conn, "checkins", "screen_time_min", "INTEGER NOT NULL DEFAULT 0")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_chat_date_room ON chat_messages(date, room)")

        # Default goals, rest, sentinel & web push settings
        for k, v in (
            ("calorie_goal", "2100"),
            ("protein_goal", "140"),
            ("carbs_goal", "230"),
            ("fat_goal", "68"),
            ("water_goal_ml", "2500"),
            ("workout_goal_volume", "4500"),
            ("low_energy_mode", "0"),
            ("rest_mode_active", "0"),
            ("rest_mode_strategy", "freeze"),
            ("rest_mode_start", ""),
            ("rest_mode_end", ""),
            ("rest_mode_days", "3"),
            ("rest_gradual_applied", ""),
            ("sentinel_enabled", "0"),
            ("sentinel_last_run", ""),
            ("sentinel_last_status", "Idle"),
            ("ms_graph_access_token", ""),
            ("ms_graph_refresh_token", ""),
            ("ms_graph_client_id", ""),
            ("ms_graph_client_secret", ""),
            ("ms_graph_tenant_id", "common"),
            ("ms_graph_user_email", ""),
            ("ms_graph_user_name", ""),
            ("personal_writing_style", ""),
            ("personal_sample_replies", ""),
            ("companion_token", (os.environ.get("COMPANION_TOKEN") or "你的專屬密鑰").strip()),
            ("watcher_last_run", ""),
            ("watcher_last_status", "Idle"),
            ("vapid_public_key", ""),
            ("vapid_private_key", ""),
            ("vapid_subject", "mailto:jarvis@liferebuild.local"),
            ("steps_routine_id", ""),
            ("steps_threshold", "7000"),
            ("steps_last_notified_date", ""),
            ("sync_version", str(int(time.time() * 1000))),
        ):
            conn.execute("INSERT OR IGNORE INTO settings (key, value) VALUES (?, ?)", (k, v))
        ensure_vapid_keys(conn)

        # Backfill defaults on any user-created routines if needed (never auto-seed dummy records)
        _backfill_habit_defaults(conn)

        # Structural workout split templates (empty of logged history) & default finance categories
        tpl_count = conn.execute("SELECT COUNT(*) FROM workout_templates").fetchone()[0]
        if tpl_count == 0:
            _seed_workout_templates(conn)

        fc_count = conn.execute("SELECT COUNT(*) FROM finance_categories").fetchone()[0]
        if fc_count == 0:
            _seed_finance_defaults(conn)


def _seed_finance_defaults(conn: sqlite3.Connection) -> None:
    defaults = [
        ("Necessities", "expense", "#7A98B3", 1),
        ("Entertainment", "expense", "#B58A4A", 1),
        ("Study & Gym", "expense", "#5E8B7E", 1),
        ("Food & Dining", "expense", "#A65252", 1),
        ("Transport", "expense", "#8E84B3", 1),
        ("Income / Allowance", "income", "#5E8B7E", 1),
        ("Part-Time / Freelance", "income", "#7A98B3", 1),
        ("Bonus / Gift", "income", "#B58A4A", 1),
    ]
    conn.executemany(
        "INSERT INTO finance_categories (name, kind, color, is_default) VALUES (?, ?, ?, ?)",
        defaults,
    )


DEFAULT_METRIC_LADDERS: dict[str, tuple[float, float, float, float]] = {
    "steps": (2000.0, 5000.0, 7000.0, 10000.0),
    "study_minutes": (15.0, 30.0, 60.0, 90.0),
    "protein_g": (60.0, 100.0, 130.0, 150.0),
    "screen_time": (180.0, 120.0, 90.0, 60.0),
}


def infer_habit_metric_type(title: str) -> str:
    t = (title or "").strip().lower()
    if any(k in t for k in ("step", "walk", "步", "行路")):
        return "steps"
    if any(k in t for k in ("study", "learn", "read", "course", "homework", "讀書", "學習", "溫習", "複習")):
        return "study_minutes"
    if any(k in t for k in ("protein", "calo", "nutrition", "diet", "macro", "飲食", "蛋白", "熱量")):
        return "protein_g"
    if any(k in t for k in ("screen", "phone", "social", "螢幕", "手機", "少看")):
        return "screen_time"
    return "manual"


def format_metric_target(val: float, metric_type: str) -> str:
    v = float(val or 0.0)
    if v <= 0:
        return ""
    num = f"{int(round(v)):,}" if abs(v - round(v)) < 0.05 else f"{round(v, 1):g}"
    if metric_type == "steps":
        return f"{num} steps"
    if metric_type in ("study_minutes", "screen_time"):
        return f"{num} min"
    if metric_type == "protein_g":
        return f"{num}g protein"
    return num


def tier_score_weight(tier_achieved: int) -> float:
    t = int(tier_achieved)
    if t <= 0:
        return 0.60
    if t == 1:
        return 1.00
    if t == 2:
        return 1.20
    return 1.40


def evaluate_14d_habit_consistency(conn: Any, habit_row: dict[str, Any], date_str: str) -> dict[str, Any]:
    """Compute rolling 14-day Tier 1+ consistency and eligibility for autonomous AI Tier Evolution."""
    hid = int(habit_row["id"])
    rec = (habit_row.get("recurrence") or "daily") or "daily"
    anchor = date.fromisoformat(date_str)
    start_d = anchor - timedelta(days=13)
    start_str = start_d.isoformat()

    rows = conn.execute(
        """
        SELECT date, completed, COALESCE(mode, 'full') AS mode, COALESCE(tier_achieved, 1) AS tier_achieved
        FROM habit_logs
        WHERE habit_id = ? AND date BETWEEN ? AND ?
        """,
        (hid, start_str, date_str),
    ).fetchall()
    t1_plus_dates: set[str] = set()
    any_done_dates: set[str] = set()
    for r in rows:
        if not bool(r["completed"]):
            continue
        ds = str(r["date"])
        any_done_dates.add(ds)
        t_ach = 0 if (str(r["mode"] or "") == "bare_minimum" and int(r["tier_achieved"] or 0) == 0) else int(r["tier_achieved"] or 1)
        if str(r["mode"] or "") == "bare_minimum" and int(r["tier_achieved"] or 1) <= 0:
            t_ach = 0
        if t_ach >= 1:
            t1_plus_dates.add(ds)

    scheduled_14d = 0
    for off in range(14):
        cds = (start_d + timedelta(days=off)).isoformat()
        if _habit_applies_to_date(rec, cds):
            scheduled_14d += 1
    scheduled_14d = max(1, scheduled_14d)
    tier1_plus_days = len(t1_plus_dates)
    rate_pct = round((tier1_plus_days / scheduled_14d) * 100.0, 1)

    last_ev = str(habit_row.get("last_evolved_date") or "").strip()
    cooldown_ok = True
    if last_ev:
        try:
            cooldown_ok = (anchor - date.fromisoformat(last_ev)).days >= 14
        except ValueError:
            cooldown_ok = True

    eligible = (tier1_plus_days >= 7) and ((tier1_plus_days / scheduled_14d) >= 0.80) and cooldown_ok
    return {
        "habit_id": hid,
        "scheduled_14d": scheduled_14d,
        "tier1_plus_days": tier1_plus_days,
        "any_logged_days": len(any_done_dates),
        "rate_pct": rate_pct,
        "eligible": eligible,
    }


def infer_habit_log_category(title: str) -> str:
    t = (title or "").strip().lower()
    if any(k in t for k in ("gym", "workout", "strength", "lift", "ppl", "squat", "bench", "deadlift", "健身", "重訓", "訓練", "舉重")):
        return "gym"
    if any(k in t for k in ("nutrition", "diet", "protein", "macro", "calor", "meal", "water", "hydrat", "drink", "飲食", "蛋白質", "喝水", "飲水", "熱量")):
        return "nutrition"
    if any(k in t for k in ("sleep", "bed", "screen-free", "zero screens", "nap", "睡眠", "睡覺", "早睡", "睡前")):
        return "sleep"
    if any(k in t for k in ("mood", "reflect", "journal", "meditat", "mindful", "gratitude", "心情", "反思", "日記", "冥想")):
        return "mood"
    if any(k in t for k in ("study", "exam", "lecture", "course", "homework", "coding", "algorithm", "學習", "讀書", "複習", "課程")):
        return "study"
    if any(k in t for k in ("practice", "skill", "guitar", "piano", "basketball", "language", "drill", "練習", "技能", "彈琴", "吉他")):
        return "practice"
    if any(k in t for k in ("finance", "budget", "expense", "spend", "saving", "money", "invest", "理財", "記帳", "開銷", "儲蓄", "預算", "花費")):
        return "finance"
    return "none"


def _backfill_habit_defaults(conn: sqlite3.Connection) -> None:
    defaults = {
        "morning sunlight": ("07:30", "daily", "Step outside for 2 min", ["5 min sunlight", "10 min walk", "20 min outdoor walk"]),
        "hydrate 500ml": ("07:15", "daily", "Drink 1 glass (200ml)", ["250ml on wake", "500ml + electrolytes", "750ml + morning stretch"]),
        "strength training": ("17:30", "mon,wed,fri,sat", "10 min mobility or 20 push-ups", ["20 min bodyweight", "35 min compound lift", "50 min full PPL"]),
        "water": ("14:00", "daily", "Reach 1.5L water", ["1.5L daily", "2.2L daily", "2.8L daily"]),
        "read": ("21:30", "daily", "Read 2 pages", ["Read 2 pages", "Read 10 pages", "Read 25 pages"]),
        "screen-free": ("22:30", "daily", "Phone away 10 min before bed", ["15 min screen-free", "30 min screen-free", "45 min + journal"]),
    }
    rows = conn.execute(
        "SELECT id, title, scheduled_time, recurrence, bare_minimum, difficulty_tiers_json, log_category, metric_type, dummy_target, tier1_target, tier2_target, tier3_target FROM habits"
    ).fetchall()
    for r in rows:
        t_low = r["title"].lower()
        for key, (stime, rec, bare, tiers) in defaults.items():
            if key in t_low:
                new_t = r["scheduled_time"] or stime
                new_r = r["recurrence"] or rec
                new_b = r["bare_minimum"] or bare
                cur_tiers = r["difficulty_tiers_json"] or "[]"
                new_tiers = cur_tiers if cur_tiers not in ("", "[]") else json.dumps(tiers, ensure_ascii=False)
                conn.execute(
                    "UPDATE habits SET scheduled_time = ?, recurrence = ?, bare_minimum = ?, difficulty_tiers_json = ? WHERE id = ?",
                    (new_t, new_r, new_b, new_tiers, r["id"]),
                )
                break
        if not (r["log_category"] or "").strip():
            conn.execute(
                "UPDATE habits SET log_category = ? WHERE id = ?",
                (infer_habit_log_category(r["title"]), r["id"]),
            )
        mtype = (r["metric_type"] or "manual").strip().lower()
        if mtype == "manual":
            inferred_m = infer_habit_metric_type(r["title"])
            if inferred_m != "manual":
                mtype = inferred_m
                conn.execute("UPDATE habits SET metric_type = ? WHERE id = ?", (mtype, r["id"]))
        if mtype in DEFAULT_METRIC_LADDERS and not any(
            float(r[k] or 0) > 0 for k in ("dummy_target", "tier1_target", "tier2_target", "tier3_target")
        ):
            d0, t1, t2, t3 = DEFAULT_METRIC_LADDERS[mtype]
            conn.execute(
                "UPDATE habits SET dummy_target = ?, tier1_target = ?, tier2_target = ?, tier3_target = ? WHERE id = ?",
                (d0, t1, t2, t3, r["id"]),
            )


def _habit_applies_to_date(recurrence: str, date_str: str) -> bool:
    rec = (recurrence or "daily").strip().lower()
    if not rec or rec == "daily":
        return True
    wd = date.fromisoformat(date_str).strftime("%a").lower()[:3]
    days = {p.strip()[:3] for p in rec.split(",") if p.strip()}
    return wd in days


def compute_letter_grade(score: float) -> str:
    s = max(0.0, min(100.0, float(score)))
    if s >= 97:
        return "A+"
    if s >= 93:
        return "A"
    if s >= 90:
        return "A-"
    if s >= 87:
        return "B+"
    if s >= 83:
        return "B"
    if s >= 80:
        return "B-"
    if s >= 77:
        return "C+"
    if s >= 73:
        return "C"
    if s >= 70:
        return "C-"
    if s >= 60:
        return "D"
    return "F"


def compute_habit_percentile(title: str, difficulty_tier: int, streak: int, completed_today: bool = False) -> tuple[float, str]:
    """Estimate 18-24 age-bracket percentile (lower Top X% = rarer) from habit type, difficulty tier, and streak."""
    t_low = (title or "").lower()
    tier = max(1, min(3, int(difficulty_tier or 1)))
    if any(k in t_low for k in ("read", "book", "page")):
        base_by_tier = {1: 15.0, 2: 5.0, 3: 2.0}
    elif any(k in t_low for k in ("strength", "gym", "workout", "push", "pull", "leg", "lift")):
        base_by_tier = {1: 20.0, 2: 10.0, 3: 4.0}
    elif any(k in t_low for k in ("study", "code", "learn", "language", "practice")):
        base_by_tier = {1: 22.0, 2: 10.0, 3: 4.0}
    elif any(k in t_low for k in ("screen", "sleep", "meditat", "journal", "sunlight")):
        base_by_tier = {1: 25.0, 2: 12.0, 3: 5.0}
    else:
        base_by_tier = {1: 28.0, 2: 15.0, 3: 7.0}

    pct = base_by_tier[tier]
    eff_streak = max(streak, 1 if completed_today else 0)
    if eff_streak == 0:
        pct = min(50.0, round(pct * 1.6))
    elif eff_streak >= 30:
        pct = max(1.0, round(pct * 0.55, 1))
    elif eff_streak >= 14:
        pct = max(1.0, round(pct * 0.7, 1))
    elif eff_streak >= 7:
        pct = max(1.0, round(pct * 0.85, 1))
    pct_val = int(pct) if pct >= 5 or pct == int(pct) else round(pct, 1)
    return float(pct_val), f"Top {pct_val}%"


def compute_compound_percentile(habits: list[dict[str, Any]], gym_7d_sessions: int, study_7d_sessions: int) -> dict[str, Any]:
    """Compute compound 18-24 peer percentile when maintaining multiple habits + Gym/Study streaks simultaneously."""
    active_probs: list[float] = []
    pillars: list[str] = []
    for h in habits:
        if int(h.get("streak") or 0) >= 1 or h.get("completed"):
            p = max(1.0, float(h.get("percentile_pct") or 20.0)) / 100.0
            active_probs.append(p)
            pillars.append(h["title"])
    if gym_7d_sessions >= 1:
        gym_p = 0.08 if gym_7d_sessions >= 3 else 0.20
        active_probs.append(gym_p)
        if not any("strength" in x.lower() or "gym" in x.lower() for x in pillars):
            pillars.append("Gym")
    if study_7d_sessions >= 1:
        study_p = 0.10 if study_7d_sessions >= 3 else 0.22
        active_probs.append(study_p)
        pillars.append("Study")

    if not active_probs:
        return {"top_pct": 50.0, "label": "Top 50% of 18–24s", "active_pillars": 0}

    # Dampened joint probability (correlation exponent 0.58)
    joint = 1.0
    for p in active_probs[:5]:
        joint *= (p ** 0.58)
    pct = max(0.5, min(45.0, round(joint * 100.0, 1)))
    pct_disp = int(pct) if pct >= 5 or pct == int(pct) else pct
    return {
        "top_pct": pct,
        "label": f"Top {pct_disp}% of 18–24s",
        "active_pillars": len(active_probs),
    }


def detect_lapsed_items(
    conn: sqlite3.Connection,
    date_str: str,
    rest_mode: dict[str, Any],
    habit_dates_map: dict[int, set[str]] | None = None,
    hrows: list[Any] | None = None,
) -> list[dict[str, Any]]:
    """Detect active habits or Gym routine with 14+ days of zero logs outside of Rest Mode."""
    if rest_mode.get("active"):
        return []
    anchor = date.fromisoformat(date_str)
    recent_cut = (anchor - timedelta(days=14)).isoformat()

    r_end = rest_mode.get("end_date") or ""
    if r_end and r_end >= recent_cut:
        return []

    lapsed: list[dict[str, Any]] = []
    if hrows is None:
        hrows = conn.execute("SELECT id, title, created_at FROM habits WHERE active = 1").fetchall()
    recent_rows = conn.execute(
        "SELECT habit_id, target_type FROM lapse_lessons WHERE substr(created_at, 1, 10) >= ?",
        (recent_cut,),
    ).fetchall()
    recent_habit_lessons = {int(r["habit_id"]) for r in recent_rows if r["habit_id"] is not None}
    recent_gym_lesson = any(r["target_type"] == "gym" for r in recent_rows)

    if habit_dates_map is None:
        last_map = {
            int(r["habit_id"]): r["last_d"]
            for r in conn.execute(
                "SELECT habit_id, MAX(date) AS last_d FROM habit_logs WHERE completed = 1 AND date <= ? GROUP BY habit_id",
                (date_str,),
            ).fetchall()
        }
    else:
        last_map = {hid: max(ds) for hid, ds in habit_dates_map.items() if ds}

    for h in hrows:
        hid = int(h["id"])
        if hid in recent_habit_lessons:
            continue
        last_d = last_map.get(hid) or str(h["created_at"] or date_str)[:10]
        try:
            gap = (anchor - date.fromisoformat(last_d)).days
        except ValueError:
            gap = 0
        if gap >= 14:
            lapsed.append({
                "target_type": "habit",
                "habit_id": hid,
                "target_name": h["title"],
                "days_lapsed": gap,
                "last_date": last_d,
            })

    if not recent_gym_lesson:
        gym_last = conn.execute("SELECT MAX(date) AS last_d FROM workouts WHERE date <= ?", (date_str,)).fetchone()
        if gym_last and gym_last["last_d"]:
            gap = (anchor - date.fromisoformat(gym_last["last_d"])).days
            if gap >= 14:
                lapsed.append({
                    "target_type": "gym",
                    "habit_id": None,
                    "target_name": "Gym Training (PPL)",
                    "days_lapsed": gap,
                    "last_date": gym_last["last_d"],
                })

    lapsed.sort(key=lambda x: -x["days_lapsed"])
    return lapsed


def detect_early_dropoffs(
    conn: sqlite3.Connection,
    date_str: str,
    rest_mode: dict[str, Any],
    habit_dates_map: dict[int, set[str]] | None = None,
    hrows: list[Any] | None = None,
) -> list[dict[str, Any]]:
    """Find 3-13 day early drop-offs that match past Experience Vault lessons."""
    if rest_mode.get("active"):
        return []
    anchor = date.fromisoformat(date_str)
    lessons = [
        dict(r)
        for r in conn.execute(
            "SELECT id, habit_id, target_name, target_type, days_lapsed, reason, solution, created_at FROM lapse_lessons ORDER BY id DESC LIMIT 30"
        ).fetchall()
    ]
    if not lessons:
        return []

    if hrows is None:
        hrows = conn.execute("SELECT id, title FROM habits WHERE active = 1").fetchall()
    if habit_dates_map is None:
        last_map = {
            int(r["habit_id"]): r["last_d"]
            for r in conn.execute(
                "SELECT habit_id, MAX(date) AS last_d FROM habit_logs WHERE completed = 1 AND date <= ? GROUP BY habit_id",
                (date_str,),
            ).fetchall()
        }
    else:
        last_map = {hid: max(ds) for hid, ds in habit_dates_map.items() if ds}

    warnings: list[dict[str, Any]] = []
    for h in hrows:
        hid = int(h["id"])
        last_d = last_map.get(hid)
        if not last_d:
            continue
        gap = (anchor - date.fromisoformat(last_d)).days
        if 3 <= gap < 14:
            matched = next(
                (ls for ls in lessons if ls["habit_id"] == hid or h["title"].lower() in ls["target_name"].lower()),
                None,
            )
            if matched:
                warnings.append({
                    "target_name": h["title"],
                    "days_missed": gap,
                    "past_reason": matched["reason"],
                    "past_solution": matched["solution"],
                })

    gym_last = conn.execute("SELECT MAX(date) AS last_d FROM workouts WHERE date <= ?", (date_str,)).fetchone()
    if gym_last and gym_last["last_d"]:
        gap = (anchor - date.fromisoformat(gym_last["last_d"])).days
        if 4 <= gap < 14:
            matched = next((ls for ls in lessons if ls["target_type"] == "gym"), None)
            if matched:
                warnings.append({
                    "target_name": "Gym Training (PPL)",
                    "days_missed": gap,
                    "past_reason": matched["reason"],
                    "past_solution": matched["solution"],
                })
    return warnings


def search_lapse_lessons(conn: sqlite3.Connection, query: str = "") -> list[dict[str, Any]]:
    q = (query or "").strip()
    if q:
        like = f"%{q}%"
        rows = conn.execute(
            """
            SELECT id, habit_id, target_name, target_type, days_lapsed, reason, solution, created_at
            FROM lapse_lessons
            WHERE lower(target_name) LIKE lower(?) OR lower(reason) LIKE lower(?) OR lower(solution) LIKE lower(?)
            ORDER BY id DESC LIMIT 50
            """,
            (like, like, like),
        ).fetchall()
    else:
        rows = conn.execute(
            """
            SELECT id, habit_id, target_name, target_type, days_lapsed, reason, solution, created_at
            FROM lapse_lessons
            ORDER BY id DESC LIMIT 50
            """
        ).fetchall()
    return [dict(r) for r in rows]


def compute_task_urgency(task: dict[str, Any], anchor_date_str: str) -> dict[str, Any]:
    """Compute dynamic urgency score (1-10) from importance, days to deadline, and unfinished progress."""
    t = dict(task)
    completed = bool(t.get("completed"))
    importance = max(1, min(10, int(t.get("importance") or 5)))
    progress_pct = 100 if completed else max(0, min(100, int(t.get("progress_pct") or 0)))
    deadline = (t.get("deadline_date") or "").strip() or t.get("date") or anchor_date_str
    try:
        days_left = (date.fromisoformat(deadline) - date.fromisoformat(anchor_date_str)).days
    except ValueError:
        days_left = 7
        deadline = anchor_date_str

    if completed or progress_pct >= 100:
        urgency = 0.0
    else:
        if days_left <= 0:
            boost = 4.8
        elif days_left == 1:
            boost = 4.2
        elif days_left <= 3:
            boost = 3.8
        elif days_left <= 7:
            boost = 2.2
        elif days_left <= 14:
            boost = 1.0
        else:
            boost = 0.0
        unfinished_ratio = (100 - progress_pct) / 100.0
        urgency = min(10.0, round(importance + boost * unfinished_ratio, 1))

    if urgency >= 8.0:
        tier = "critical"
    elif urgency >= 5.0:
        tier = "medium"
    else:
        tier = "low"

    t["completed"] = completed
    t["importance"] = importance
    t["progress_pct"] = progress_pct
    t["deadline_date"] = deadline
    t["days_left"] = days_left
    t["urgency_score"] = urgency
    t["urgency_tier"] = tier
    return t


def _seed_study_practice(conn: sqlite3.Connection, today_str: str) -> None:
    ref = date.fromisoformat(today_str)
    skills = [
        ("Coding", "score", "LeetCode / System Design"),
        ("Guitar", "BPM", "Clean tempo"),
        ("English Speaking", "score", "Fluency 1-10"),
        ("Basketball", "reps", "Made shots"),
    ]
    skill_ids: dict[str, int] = {}
    for name, unit, tgt in skills:
        conn.execute(
            "INSERT OR IGNORE INTO practice_skills (name, metric_unit, target_label) VALUES (?, ?, ?)",
            (name, unit, tgt),
        )
        row = conn.execute("SELECT id FROM practice_skills WHERE name = ?", (name,)).fetchone()
        if row:
            skill_ids[name] = int(row["id"])

    practice_seed = [
        ("Coding", "score", 14, 45, 72, "Array & two-pointers"),
        ("Coding", "score", 10, 50, 78, "Binary search trees"),
        ("Coding", "score", 6, 60, 84, "DP patterns"),
        ("Coding", "score", 2, 55, 89, "Graph BFS/DFS"),
        ("Guitar", "BPM", 12, 25, 88, "Fingerstyle chord changes"),
        ("Guitar", "BPM", 7, 30, 96, "Metronome clean run"),
        ("Guitar", "BPM", 3, 30, 104, "16th-note phrasing"),
        ("English Speaking", "score", 9, 20, 6.5, "Shadowing practice"),
        ("English Speaking", "score", 4, 25, 7.5, "Mock Q&A"),
        ("Basketball", "reps", 8, 40, 42, "Mid-range spot shooting"),
        ("Basketball", "reps", 2, 45, 56, "Free throws & catch-shoot"),
    ]
    for sname, unit, days_ago, dur, val, note in practice_seed:
        sid = skill_ids.get(sname)
        if sid:
            d = (ref - timedelta(days=days_ago)).isoformat()
            conn.execute(
                "INSERT INTO practice_logs (skill_id, skill_name, date, duration_min, metric_value, metric_unit, notes) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (sid, sname, d, dur, val, unit, note),
            )

    study_seed = [
        (3, "System Design Notes", 45, 8, "Caching & DB indexing"),
        (1, "Algorithm Review", 50, 9, "Sliding window drills"),
    ]
    for days_ago, subj, dur, focus, note in study_seed:
        d = (ref - timedelta(days=days_ago)).isoformat()
        conn.execute(
            "INSERT INTO study_logs (date, subject, duration_min, focus_rating, notes) VALUES (?, ?, ?, ?, ?)",
            (d, subj, dur, focus, note),
        )


def _seed_core_data(conn: sqlite3.Connection, today_str: str) -> None:
    today = date.fromisoformat(today_str)

    habits_seed = [
        ("Morning Sunlight & Walk", "sun", "amber", "15 min", "morning", 1),
        ("Hydrate 500ml on Wake", "drop", "teal", "500 ml", "morning", 2),
        ("Strength Training", "dumbbell", "slate", "45 min", "afternoon", 3),
        ("Hit 2.5L Water Goal", "drop", "teal", "2500 ml", "afternoon", 4),
        ("Read 20 Pages", "book", "sage", "20 min", "evening", 5),
        ("Screen-Free Before Bed", "moon", "slate", "30 min", "evening", 6),
    ]
    habit_ids: list[int] = []
    for title, icon, color, target_label, period, sort_order in habits_seed:
        cur = conn.execute(
            """
            INSERT INTO habits (title, icon, color, target_label, routine_period, sort_order)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (title, icon, color, target_label, period, sort_order),
        )
        habit_ids.append(int(cur.lastrowid))

    kcal_pattern = [
        1980, 2140, 1890, 2220, 2050, 1950, 2310,
        2010, 1920, 2080, 2190, 1960, 2110, 2040,
        1870, 2150, 2020, 2260, 1990, 2090, 1940,
        2120, 2050, 1910, 2180, 2060, 1995,
    ]
    water_pattern = [
        2200, 2500, 1900, 2600, 2400, 2100, 2750,
        2350, 2500, 2250, 2600, 2450, 2000, 2550,
        2300, 2500, 2650, 2400, 2150, 2550, 2700,
        2450, 2600, 2300, 2500, 2650, 2400,
    ]
    workout_days = {
        1: [("Back Squat", 4, 8, 80), ("Romanian Deadlift", 3, 10, 65), ("Walking Lunges", 3, 12, 24)],
        3: [("Overhead Press", 4, 8, 42.5), ("Pull-Ups", 4, 8, 10), ("Lateral Raises", 3, 15, 10)],
        5: [("Incline Dumbbell Press", 4, 10, 26), ("Cable Row", 3, 12, 55), ("Tricep Pushdown", 3, 12, 22.5)],
        7: [("Deadlift", 3, 5, 110), ("Barbell Row", 4, 8, 65), ("Face Pulls", 3, 15, 20)],
        9: [("Bench Press", 4, 8, 62.5), ("Dumbbell Row", 3, 10, 28), ("Bicep Curls", 3, 12, 14)],
        11: [("Front Squat", 4, 8, 65), ("Leg Press", 3, 12, 130), ("Calf Raises", 4, 15, 45)],
        13: [("Overhead Press", 4, 8, 40), ("Lat Pulldown", 4, 10, 55), ("Dips", 3, 10, 12)],
        16: [("Bench Press", 4, 8, 60), ("Cable Fly", 3, 12, 17.5), ("Plank Hold", 3, 1, 15)],
        19: [("Back Squat", 4, 8, 77.5), ("Leg Curl", 3, 12, 42), ("Split Squat", 3, 10, 20)],
        22: [("Deadlift", 3, 5, 105), ("Chest Supported Row", 3, 10, 45), ("Hammer Curls", 3, 12, 12.5)],
        25: [("Bench Press", 3, 10, 57.5), ("Incline DB Press", 3, 10, 24), ("Lateral Raises", 3, 15, 9)],
    }

    for days_ago in range(27, 0, -1):
        d = (today - timedelta(days=days_ago)).isoformat()
        idx = 27 - days_ago
        cal = kcal_pattern[idx]
        conn.execute(
            """
            INSERT INTO nutrition_logs (date, name, meal, calories, protein_g, carbs_g, fat_g)
            VALUES (?, 'Daily Meals (Logged)', 'lunch', ?, ?, ?, ?)
            """,
            (d, cal, round(cal * 0.27 / 4, 1), round(cal * 0.43 / 4, 1), round(cal * 0.30 / 9, 1)),
        )
        conn.execute("INSERT INTO water_logs (date, amount_ml) VALUES (?, ?)", (d, water_pattern[idx]))
        for h_idx, hid in enumerate(habit_ids):
            if h_idx in (0, 1):
                done = days_ago <= 12 or days_ago % 4 != 0
            elif h_idx == 2:
                done = days_ago in workout_days
            elif h_idx == 3:
                done = days_ago <= 8 or water_pattern[idx] >= 2400
            elif h_idx == 4:
                done = days_ago <= 6 or days_ago % 3 != 1
            else:
                done = days_ago <= 4 or days_ago % 2 == 0
            if done:
                conn.execute(
                    "INSERT OR IGNORE INTO habit_logs (habit_id, date, completed) VALUES (?, ?, 1)",
                    (hid, d),
                )
        if days_ago in workout_days:
            for ex, sets, reps, weight in workout_days[days_ago]:
                conn.execute(
                    "INSERT INTO workouts (date, exercise, sets, reps, weight_kg, notes) VALUES (?, ?, ?, ?, ?, 'Strength block')",
                    (d, ex, sets, reps, weight),
                )

    today_tasks = [
        ("Morning mobility & coffee", "07:30", 30, "wellness", 1, 1),
        ("Deep work: Q1 roadmap review", "09:30", 90, "focus", 2, 1),
        ("Upper body gym session", "17:30", 60, "fitness", 3, 0),
        ("Prep high-protein dinner", "19:30", 45, "nutrition", 4, 0),
        ("Evening reflection & journal", "22:00", 20, "wellness", 5, 0),
    ]
    for title, t_str, dur, cat, order, done in today_tasks:
        conn.execute(
            "INSERT INTO tasks (date, title, scheduled_time, duration_min, category, sort_order, completed) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (today_str, title, t_str, dur, cat, order, done),
        )

    for hid in (habit_ids[0], habit_ids[1], habit_ids[4]):
        conn.execute(
            "INSERT OR IGNORE INTO habit_logs (habit_id, date, completed) VALUES (?, ?, 1)",
            (hid, today_str),
        )

    conn.execute(
        """
        INSERT INTO nutrition_logs (date, name, meal, calories, protein_g, carbs_g, fat_g)
        VALUES (?, 'Greek Yogurt Bowl & Berries', 'breakfast', 380, 28, 42, 10)
        """,
        (today_str,),
    )
    conn.execute("INSERT INTO water_logs (date, amount_ml) VALUES (?, 750)", (today_str,))
    conn.execute(
        "INSERT INTO workouts (date, exercise, sets, reps, weight_kg, notes) VALUES (?, 'Incline Dumbbell Press', 3, 10, 24, 'Warm-up + working sets')",
        (today_str,),
    )
    conn.execute(
        "INSERT INTO chat_messages (date, role, content, actions_json) VALUES (?, 'assistant', ?, '[]')",
        (
            today_str,
            "Welcome to LifeRebuild OS! Tell me how you feel, what you ate, trained, or finished — by typing or tapping the mic in English or 繁體中文 — and I'll update all your modules at once.",
        ),
    )


def _seed_workout_templates(conn: sqlite3.Connection) -> None:
    templates = [
        (
            "Push Day",
            "Chest · Shoulders · Tris",
            [
                {"exercise": "Bench Press", "sets": 4, "reps": 8, "weight_kg": 60, "notes": "Controlled eccentric"},
                {"exercise": "Incline Dumbbell Press", "sets": 3, "reps": 10, "weight_kg": 24, "notes": "30° bench"},
                {"exercise": "Overhead Press", "sets": 3, "reps": 10, "weight_kg": 35, "notes": "Strict form"},
                {"exercise": "Lateral Raises", "sets": 3, "reps": 15, "weight_kg": 10, "notes": "Short rest"},
                {"exercise": "Tricep Pushdown", "sets": 3, "reps": 12, "weight_kg": 22.5, "notes": "Lockout pause"},
            ],
            1,
        ),
        (
            "Pull Day",
            "Back · Rear Delts · Bis",
            [
                {"exercise": "Barbell Row", "sets": 4, "reps": 8, "weight_kg": 60, "notes": "Full squeeze"},
                {"exercise": "Lat Pulldown", "sets": 3, "reps": 10, "weight_kg": 55, "notes": "Wide grip"},
                {"exercise": "Seated Cable Row", "sets": 3, "reps": 12, "weight_kg": 50, "notes": "Pause at chest"},
                {"exercise": "Face Pulls", "sets": 3, "reps": 15, "weight_kg": 17.5, "notes": "External rotation"},
                {"exercise": "Dumbbell Bicep Curls", "sets": 3, "reps": 12, "weight_kg": 12.5, "notes": "No swing"},
            ],
            2,
        ),
        (
            "Leg Day",
            "Quads · Hams · Core",
            [
                {"exercise": "Back Squat", "sets": 4, "reps": 8, "weight_kg": 80, "notes": "Below parallel"},
                {"exercise": "Romanian Deadlift", "sets": 3, "reps": 10, "weight_kg": 65, "notes": "Feel stretch"},
                {"exercise": "Walking Lunges", "sets": 3, "reps": 12, "weight_kg": 20, "notes": "Per leg"},
                {"exercise": "Leg Curl", "sets": 3, "reps": 12, "weight_kg": 40, "notes": "Tempo 3-1-1"},
                {"exercise": "Calf Raises", "sets": 4, "reps": 15, "weight_kg": 45, "notes": "Pause at top"},
            ],
            3,
        ),
        (
            "Upper Body",
            "Balanced Full Upper",
            [
                {"exercise": "Bench Press", "sets": 3, "reps": 10, "weight_kg": 60, "notes": ""},
                {"exercise": "Pull-Ups", "sets": 3, "reps": 8, "weight_kg": 0, "notes": "Bodyweight"},
                {"exercise": "Overhead Press", "sets": 3, "reps": 10, "weight_kg": 37.5, "notes": ""},
                {"exercise": "Dumbbell Row", "sets": 3, "reps": 10, "weight_kg": 26, "notes": "Each side"},
            ],
            4,
        ),
    ]
    for name, tag, exercises, order in templates:
        conn.execute(
            "INSERT OR IGNORE INTO workout_templates (name, split_tag, exercises_json, sort_order) VALUES (?, ?, ?, ?)",
            (name, tag, json.dumps(exercises), order),
        )


def _seed_checkins(conn: sqlite3.Connection, today_str: str) -> None:
    today = date.fromisoformat(today_str)
    mood_seq = [6, 7, 6, 8, 7, 7, 8, 6, 7, 8, 8, 7, 6, 7, 8, 7, 9, 8, 7, 7, 8, 7, 8, 8, 7, 8, 8]
    energy_seq = [6, 6, 5, 7, 7, 6, 8, 5, 7, 7, 8, 6, 6, 7, 8, 7, 8, 8, 6, 7, 8, 7, 7, 8, 7, 7, 8]
    sleep_seq = [6.5, 7.0, 6.0, 7.5, 7.5, 6.5, 8.0, 6.0, 7.0, 7.5, 8.0, 7.0, 6.5, 7.0, 7.5, 7.5, 8.5, 7.5, 6.5, 7.0, 8.0, 7.5, 7.5, 8.0, 7.0, 7.5, 7.5]
    qual_seq = [6, 7, 5, 8, 7, 6, 8, 5, 7, 8, 8, 7, 6, 7, 8, 7, 9, 8, 6, 7, 8, 7, 8, 8, 7, 8, 8]

    for days_ago in range(27, 0, -1):
        d = (today - timedelta(days=days_ago)).isoformat()
        idx = 27 - days_ago
        conn.execute(
            """
            INSERT OR IGNORE INTO checkins (date, mood, energy, sleep_hours, sleep_quality, journal)
            VALUES (?, ?, ?, ?, ?, '')
            """,
            (d, mood_seq[idx], energy_seq[idx], sleep_seq[idx], qual_seq[idx]),
        )

    conn.execute(
        """
        INSERT OR IGNORE INTO checkins (date, mood, energy, sleep_hours, sleep_quality, journal)
        VALUES (?, 8, 7, 7.5, 8, 'Feeling grounded and focused heading into the end of the year.')
        """,
        (today_str,),
    )


def _seed_goals(conn: sqlite3.Connection, today_str: str) -> None:
    today = date.fromisoformat(today_str)
    goals_seed = [
        (
            "Hit 4 Strength Sessions Weekly",
            "fitness",
            "weekly",
            (today + timedelta(days=3)).isoformat(),
            "Focus on progressive overload and clean form.",
            [
                ("Complete Push Day", 1),
                ("Complete Pull Day", 1),
                ("Complete Leg Day", 0),
                ("Complete Upper Body Session", 0),
            ],
        ),
        (
            "Build 80kg Bench Press (5×5)",
            "fitness",
            "quarterly",
            (today + timedelta(days=75)).isoformat(),
            "Add 2.5kg every 2 weeks while staying pain-free.",
            [
                ("Stabilize 60kg × 10 reps", 1),
                ("Hit 67.5kg × 5×5", 0),
                ("Hit 75kg × 5×5", 0),
                ("Test 80kg × 5×5", 0),
            ],
        ),
        (
            "Maintain 2.5L Hydration Streak",
            "wellness",
            "monthly",
            (today + timedelta(days=30)).isoformat(),
            "Drink 500ml immediately upon waking.",
            [
                ("Keep insulated bottle on desk", 1),
                ("Log morning 500ml 7 days straight", 1),
                ("Reach 25/30 days above 2.5L", 0),
            ],
        ),
        (
            "Finish 2 Non-Fiction Books",
            "learning",
            "monthly",
            (today + timedelta(days=28)).isoformat(),
            "20 pages every evening before sleep.",
            [
                ("Pick next two books", 1),
                ("Finish Book 1 (chapters 1–10)", 0),
                ("Write key takeaways note", 0),
                ("Finish Book 2", 0),
            ],
        ),
    ]
    for title, cat, tf, due, notes, steps in goals_seed:
        cur = conn.execute(
            "INSERT INTO goals (title, category, timeframe, due_date, notes) VALUES (?, ?, ?, ?, ?)",
            (title, cat, tf, due, notes),
        )
        gid = int(cur.lastrowid)
        for i, (st, done) in enumerate(steps, start=1):
            conn.execute(
                "INSERT INTO goal_steps (goal_id, title, completed, sort_order) VALUES (?, ?, ?, ?)",
                (gid, st, done, i),
            )


def _get_rest_status(conn: sqlite3.Connection, ref_date_str: str) -> dict[str, Any]:
    rows = conn.execute("SELECT key, value FROM settings WHERE key LIKE 'rest_%'").fetchall()
    raw = {r["key"]: r["value"] for r in rows}
    active_flag = raw.get("rest_mode_active", "0") == "1"
    strategy = raw.get("rest_mode_strategy", "freeze") or "freeze"
    if strategy not in ("freeze", "gradual_reset"):
        strategy = "freeze"
    start_s = raw.get("rest_mode_start", "")
    end_s = raw.get("rest_mode_end", "")
    days_total = int(raw.get("rest_mode_days", "3") or 3)
    gradual_applied = raw.get("rest_gradual_applied", "")

    is_active = False
    days_remaining = 0
    if active_flag and start_s and end_s:
        try:
            ref_d = date.fromisoformat(ref_date_str)
            st_d = date.fromisoformat(start_s)
            en_d = date.fromisoformat(end_s)
            if st_d <= ref_d <= en_d:
                is_active = True
                days_remaining = (en_d - ref_d).days + 1
            elif ref_d > en_d:
                # Rest window finished: apply gradual reset once if configured, then deactivate
                if strategy == "gradual_reset" and gradual_applied != end_s:
                    conn.execute("UPDATE habits SET difficulty_tier = 1 WHERE active = 1")
                    conn.execute(
                        "INSERT INTO settings (key, value) VALUES ('low_energy_mode', '1') ON CONFLICT(key) DO UPDATE SET value = '1'"
                    )
                    conn.execute(
                        "INSERT INTO settings (key, value) VALUES ('rest_gradual_applied', ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                        (end_s,),
                    )
                conn.execute(
                    "INSERT INTO settings (key, value) VALUES ('rest_mode_active', '0') ON CONFLICT(key) DO UPDATE SET value = '0'"
                )
        except ValueError:
            pass

    return {
        "active": is_active,
        "strategy": strategy,
        "start_date": start_s,
        "end_date": end_s,
        "days_total": days_total,
        "days_remaining": days_remaining,
    }


def get_settings(conn: sqlite3.Connection) -> dict[str, Any]:
    rows = conn.execute("SELECT key, value FROM settings").fetchall()
    raw = {r["key"]: r["value"] for r in rows}
    return {
        "calorie_goal": int(raw.get("calorie_goal", 2100)),
        "protein_goal": int(raw.get("protein_goal", 140)),
        "carbs_goal": int(raw.get("carbs_goal", 230)),
        "fat_goal": int(raw.get("fat_goal", 68)),
        "water_goal_ml": int(raw.get("water_goal_ml", 2500)),
        "workout_goal_volume": int(raw.get("workout_goal_volume", 4500)),
        "low_energy_mode": raw.get("low_energy_mode", "0") == "1",
    }


def _is_date_rest_protected(conn: sqlite3.Connection, ds: str) -> bool:
    rows = conn.execute(
        "SELECT key, value FROM settings WHERE key IN ('rest_mode_active', 'rest_mode_start', 'rest_mode_end')"
    ).fetchall()
    raw = {r["key"]: r["value"] for r in rows}
    if raw.get("rest_mode_active", "0") != "1":
        return False
    st = raw.get("rest_mode_start", "")
    en = raw.get("rest_mode_end", "")
    return bool(st and en and st <= ds <= en)


def _calc_streak_from_dates(
    dates_set: set[str],
    recurrence: str,
    ref_date_str: str,
    rest_on: bool,
    rest_st: str,
    rest_en: str,
) -> tuple[int, int]:
    if not dates_set:
        return 0, 0

    ref_date = date.fromisoformat(ref_date_str)
    cursor = ref_date
    if ref_date_str not in dates_set:
        cursor -= timedelta(days=1)
        for _ in range(35):
            cds = cursor.isoformat()
            if _habit_applies_to_date(recurrence, cds) and not (rest_on and rest_st <= cds <= rest_en):
                break
            cursor -= timedelta(days=1)

    current_streak = 0
    for _ in range(400):
        ds = cursor.isoformat()
        if (rest_on and rest_st <= ds <= rest_en) or not _habit_applies_to_date(recurrence, ds):
            if ds in dates_set:
                current_streak += 1
            cursor -= timedelta(days=1)
            continue
        if ds in dates_set:
            current_streak += 1
            cursor -= timedelta(days=1)
        else:
            break

    min_d = date.fromisoformat(min(dates_set))
    best = 0
    run = 0
    walk = min_d
    while walk <= ref_date:
        ds = walk.isoformat()
        if ds in dates_set:
            run += 1
            best = max(best, run)
        elif _habit_applies_to_date(recurrence, ds) and not (rest_on and rest_st <= ds <= rest_en):
            run = 0
        walk += timedelta(days=1)
    return current_streak, max(best, current_streak)


def _fetch_all_habit_dates(conn: sqlite3.Connection, ref_date_str: str) -> dict[int, set[str]]:
    out: dict[int, set[str]] = {}
    for r in conn.execute(
        "SELECT habit_id, date FROM habit_logs WHERE completed = 1 AND date <= ?",
        (ref_date_str,),
    ).fetchall():
        out.setdefault(int(r["habit_id"]), set()).add(r["date"])
    return out


def _compute_habit_streak(conn: sqlite3.Connection, habit_id: int, ref_date_str: str) -> tuple[int, int]:
    hrow = conn.execute("SELECT recurrence FROM habits WHERE id = ?", (habit_id,)).fetchone()
    recurrence = (hrow["recurrence"] if hrow else "daily") or "daily"

    rest_rows = conn.execute(
        "SELECT key, value FROM settings WHERE key IN ('rest_mode_active', 'rest_mode_start', 'rest_mode_end')"
    ).fetchall()
    rraw = {r["key"]: r["value"] for r in rest_rows}
    rest_st = rraw.get("rest_mode_start", "")
    rest_en = rraw.get("rest_mode_end", "")
    rest_on = bool(rest_st and rest_en and rraw.get("rest_mode_active", "0") == "1")

    rows = conn.execute(
        """
        SELECT date FROM habit_logs
        WHERE habit_id = ? AND completed = 1 AND date <= ?
        ORDER BY date DESC
        """,
        (habit_id, ref_date_str),
    ).fetchall()
    dates_set = {r["date"] for r in rows}
    return _calc_streak_from_dates(dates_set, recurrence, ref_date_str, rest_on, rest_st, rest_en)


def get_habit_heatmap(conn: sqlite3.Connection, end_date_str: str, days: int = 30) -> dict[str, Any]:
    end_d = date.fromisoformat(end_date_str)
    start_d = end_d - timedelta(days=days - 1)
    start_str = start_d.isoformat()

    active_habits = [
        dict(r)
        for r in conn.execute("SELECT id, title, routine_period FROM habits WHERE active = 1 ORDER BY sort_order, id").fetchall()
    ]
    total_habits = len(active_habits)

    rows = conn.execute(
        """
        SELECT habit_id, date FROM habit_logs
        WHERE completed = 1 AND date BETWEEN ? AND ?
        """,
        (start_str, end_date_str),
    ).fetchall()
    by_day: dict[str, set[int]] = {}
    for r in rows:
        by_day.setdefault(r["date"], set()).add(int(r["habit_id"]))

    daily_cells = []
    for i in range(days):
        cur = start_d + timedelta(days=i)
        ds = cur.isoformat()
        done_ids = by_day.get(ds, set())
        done_cnt = sum(1 for h in active_habits if h["id"] in done_ids)
        rate = round((done_cnt / total_habits) * 100) if total_habits > 0 else 0
        level = 0 if done_cnt == 0 else (1 if rate < 35 else (2 if rate < 70 else (3 if rate < 100 else 4)))
        daily_cells.append(
            {
                "date": ds,
                "label": cur.strftime("%b %d"),
                "weekday": cur.strftime("%a"),
                "done": done_cnt,
                "total": total_habits,
                "rate": rate,
                "level": level,
            }
        )

    per_habit = []
    for h in active_habits:
        cells = []
        for i in range(max(0, days - 14), days):
            cur = start_d + timedelta(days=i)
            ds = cur.isoformat()
            cells.append({"date": ds, "done": h["id"] in by_day.get(ds, set())})
        per_habit.append({"id": h["id"], "title": h["title"], "cells": cells})

    return {"days": days, "daily": daily_cells, "weekly_bars": daily_cells[-7:], "per_habit": per_habit}


def get_goals_list(conn: sqlite3.Connection | None = None) -> list[dict[str, Any]]:
    def _fetch(c: sqlite3.Connection) -> list[dict[str, Any]]:
        goal_rows = c.execute(
            """
            SELECT id, title, category, timeframe, due_date, notes, archived, created_at
            FROM goals WHERE archived = 0
            ORDER BY
              CASE timeframe WHEN 'weekly' THEN 1 WHEN 'monthly' THEN 2 ELSE 3 END,
              CASE WHEN due_date = '' THEN 1 ELSE 0 END,
              due_date ASC,
              id DESC
            """
        ).fetchall()
        step_rows = c.execute(
            "SELECT id, goal_id, title, completed, sort_order FROM goal_steps ORDER BY sort_order ASC, id ASC"
        ).fetchall()
        steps_by_goal: dict[int, list[dict[str, Any]]] = {}
        for sr in step_rows:
            d = dict(sr)
            d["completed"] = bool(d["completed"])
            steps_by_goal.setdefault(int(d["goal_id"]), []).append(d)

        out = []
        for gr in goal_rows:
            item = dict(gr)
            steps = steps_by_goal.get(item["id"], [])
            item["steps"] = steps
            done = sum(1 for s in steps if s["completed"])
            item["steps_done"] = done
            item["steps_total"] = len(steps)
            item["progress_pct"] = round((done / len(steps)) * 100) if steps else 0
            out.append(item)
        return out

    if conn is not None:
        return _fetch(conn)
    with get_conn() as c:
        return _fetch(c)


def _suggest_next_target(sets: int, reps: int, weight_kg: float) -> dict[str, Any]:
    """Double-progression target suggestion from last logged set."""
    if weight_kg <= 0:
        next_reps = reps + 2
        return {
            "sets": sets,
            "reps": next_reps,
            "weight_kg": 0.0,
            "label": f"{sets}×{next_reps} (bodyweight)",
            "alt_label": "",
        }
    if reps >= 12:
        step = 2.5 if weight_kg >= 20 else 2.0
        next_w = round(weight_kg + step, 1)
        next_r = max(8, reps - 2)
        alt_r = reps + 2
        return {
            "sets": sets,
            "reps": next_r,
            "weight_kg": next_w,
            "label": f"{sets}×{alt_r} @ {weight_kg:g}kg or {sets}×{next_r} @ {next_w:g}kg",
            "alt_label": f"{sets}×{next_r} @ {next_w:g}kg",
        }
    next_r = reps + 1 if reps < 6 else reps + 2
    step = 2.5 if weight_kg >= 20 else 2.0
    return {
        "sets": sets,
        "reps": next_r,
        "weight_kg": weight_kg,
        "label": f"{sets}×{next_r} @ {weight_kg:g}kg",
        "alt_label": f"{sets}×{reps} @ {round(weight_kg + step, 1):g}kg",
    }


def get_smart_exercise_targets(conn: sqlite3.Connection) -> dict[str, dict[str, Any]]:
    """Return latest logged performance and Smart Next Target per exercise (keyed lowercased)."""
    rows = conn.execute(
        """
        SELECT exercise, date, sets, reps, weight_kg
        FROM workouts
        ORDER BY date DESC, id DESC
        """
    ).fetchall()
    targets: dict[str, dict[str, Any]] = {}
    for r in rows:
        key = r["exercise"].strip().lower()
        if key in targets:
            continue
        w = float(r["weight_kg"])
        s = int(r["sets"])
        rp = int(r["reps"])
        targets[key] = {
            "exercise": r["exercise"],
            "last_date": r["date"],
            "last_sets": s,
            "last_reps": rp,
            "last_weight_kg": w,
            "last_label": f"{s}×{rp} @ {w:g}kg" if w > 0 else f"{s}×{rp} BW",
            "next_target": _suggest_next_target(s, rp, w),
        }
    return targets


def get_workout_templates(conn: sqlite3.Connection | None = None) -> list[dict[str, Any]]:
    def _fetch(c: sqlite3.Connection) -> list[dict[str, Any]]:
        targets = get_smart_exercise_targets(c)
        rows = c.execute(
            "SELECT id, name, split_tag, exercises_json FROM workout_templates ORDER BY sort_order, id"
        ).fetchall()
        out = []
        for r in rows:
            item = dict(r)
            exs = json.loads(item.pop("exercises_json") or "[]")
            enriched = []
            for ex in exs:
                e_copy = dict(ex)
                t_info = targets.get(str(e_copy.get("exercise", "")).strip().lower())
                if t_info:
                    e_copy["last_label"] = t_info["last_label"]
                    e_copy["last_date"] = t_info["last_date"]
                    e_copy["next_target"] = t_info["next_target"]["label"]
                else:
                    e_copy["last_label"] = ""
                    e_copy["last_date"] = ""
                    e_copy["next_target"] = ""
                enriched.append(e_copy)
            item["exercises"] = enriched
            out.append(item)
        return out

    if conn is not None:
        return _fetch(conn)
    with get_conn() as c:
        return _fetch(c)


def get_checkin_dict(conn: sqlite3.Connection, date_str: str) -> dict[str, Any]:
    row = conn.execute(
        "SELECT date, mood, energy, sleep_hours, sleep_quality, journal, steps, active_kcal, updated_at FROM checkins WHERE date = ?",
        (date_str,),
    ).fetchone()
    if row:
        return dict(row)
    return {
        "date": date_str,
        "mood": 7,
        "energy": 7,
        "sleep_hours": 7.5,
        "sleep_quality": 7,
        "journal": "",
        "steps": 0,
        "active_kcal": 0,
        "updated_at": "",
        "is_default": True,
    }


def get_wellbeing_trend(conn: sqlite3.Connection, end_date_str: str, days: int = 14) -> list[dict[str, Any]]:
    end_d = date.fromisoformat(end_date_str)
    start_d = end_d - timedelta(days=days - 1)
    rows = {
        r["date"]: dict(r)
        for r in conn.execute(
            "SELECT date, mood, energy, sleep_hours, sleep_quality FROM checkins WHERE date BETWEEN ? AND ?",
            (start_d.isoformat(), end_date_str),
        ).fetchall()
    }
    out = []
    for i in range(days):
        cur = start_d + timedelta(days=i)
        ds = cur.isoformat()
        r = rows.get(ds)
        out.append(
            {
                "date": ds,
                "label": cur.strftime("%m/%d"),
                "mood": r["mood"] if r else None,
                "energy": r["energy"] if r else None,
                "sleep_hours": r["sleep_hours"] if r else None,
                "sleep_quality": r["sleep_quality"] if r else None,
            }
        )
    return out


def get_today_snapshot(date_str: str) -> dict[str, Any]:
    with get_conn() as conn:
        rest_mode = _get_rest_status(conn, date_str)
        settings = get_settings(conn)

        tasks = [
            compute_task_urgency(dict(r), date_str)
            for r in conn.execute(
                """
                SELECT id, date, title, scheduled_time, duration_min, category, sort_order, completed,
                       importance, deadline_date, progress_pct
                FROM tasks WHERE date = ?
                ORDER BY sort_order ASC,
                         CASE WHEN scheduled_time = '' THEN 1 ELSE 0 END ASC,
                         scheduled_time ASC,
                         id ASC
                """,
                (date_str,),
            ).fetchall()
        ]

        habit_rows = conn.execute(
            """
            SELECT h.id, h.title, h.icon, h.color, h.target_label, h.routine_period,
                   h.recurrence, h.scheduled_time, h.bare_minimum,
                   h.difficulty_tier, h.difficulty_tiers_json, h.log_category,
                   h.metric_type, h.dummy_target, h.tier1_target, h.tier2_target, h.tier3_target,
                   h.evolution_notice, h.last_evolved_date, h.sort_order,
                   COALESCE(l.completed, 0) AS completed,
                   COALESCE(l.mode, '') AS log_mode,
                   COALESCE(l.tier_achieved, 1) AS tier_achieved,
                   COALESCE(l.metric_value, 0) AS metric_value
            FROM habits h
            LEFT JOIN habit_logs l ON l.habit_id = h.id AND l.date = ?
            WHERE h.active = 1
            ORDER BY CASE WHEN h.scheduled_time = '' THEN 1 ELSE 0 END ASC,
                     h.scheduled_time ASC,
                     h.sort_order ASC,
                     h.id ASC
            """,
            (date_str,),
        ).fetchall()
        habit_dates_map = _fetch_all_habit_dates(conn, date_str)
        rest_on = bool(rest_mode.get("active") and rest_mode.get("start_date") and rest_mode.get("end_date"))
        rest_st = rest_mode.get("start_date") or ""
        rest_en = rest_mode.get("end_date") or ""
        precomputed_streaks: dict[int, int] = {}

        habits: list[dict[str, Any]] = []
        for hr in habit_rows:
            hid = int(hr["id"])
            rec = (hr["recurrence"] or "daily") or "daily"
            cur_s, best_s = _calc_streak_from_dates(
                habit_dates_map.get(hid, set()),
                rec,
                date_str,
                rest_on,
                rest_st,
                rest_en,
            )
            precomputed_streaks[hid] = cur_s
            item = dict(hr)
            raw_tiers = item.pop("difficulty_tiers_json", "[]")
            try:
                tiers = [str(x).strip() for x in json.loads(raw_tiers or "[]") if str(x).strip()]
            except json.JSONDecodeError:
                tiers = []
            mtype = (item.get("metric_type") or "manual").strip().lower() or "manual"
            item["metric_type"] = mtype
            item["dummy_target"] = float(item.get("dummy_target") or 0.0)
            item["tier1_target"] = float(item.get("tier1_target") or 0.0)
            item["tier2_target"] = float(item.get("tier2_target") or 0.0)
            item["tier3_target"] = float(item.get("tier3_target") or 0.0)
            item["evolution_notice"] = str(item.get("evolution_notice") or "")
            item["last_evolved_date"] = str(item.get("last_evolved_date") or "")
            item["completed"] = bool(item["completed"])
            if item["completed"]:
                raw_tach = int(item.get("tier_achieved") if item.get("tier_achieved") is not None else 1)
                if item.get("log_mode") == "bare_minimum" and raw_tach <= 0:
                    item["tier_achieved"] = 0
                elif item.get("log_mode") == "bare_minimum" and raw_tach == 1 and not any(
                    item[k] > 0 for k in ("dummy_target", "tier1_target", "tier2_target", "tier3_target")
                ):
                    item["tier_achieved"] = 0
                else:
                    item["tier_achieved"] = max(0, min(3, raw_tach))
            else:
                item["tier_achieved"] = 0
            item["metric_value"] = float(item.get("metric_value") or 0.0)
            if not tiers and any(item[k] > 0 for k in ("tier1_target", "tier2_target", "tier3_target")):
                tiers = [
                    x for x in (
                        format_metric_target(item["tier1_target"], mtype),
                        format_metric_target(item["tier2_target"], mtype),
                        format_metric_target(item["tier3_target"], mtype),
                    ) if x
                ]
            if not (item.get("bare_minimum") or "").strip() and item["dummy_target"] > 0:
                item["bare_minimum"] = format_metric_target(item["dummy_target"], mtype)
            tier_num = max(1, int(item.get("difficulty_tier") or 1))
            if tiers:
                tier_num = min(tier_num, len(tiers))
                cur_tier_label = tiers[tier_num - 1]
            else:
                cur_tier_label = item["title"]
            item["difficulty_tier"] = tier_num
            item["difficulty_tiers"] = tiers
            item["current_tier_label"] = cur_tier_label
            item["log_category"] = (item.get("log_category") or "none").strip().lower() or "none"
            item["level_up_eligible"] = (cur_s >= 7) and (not tiers or tier_num < len(tiers))
            item["scheduled_today"] = _habit_applies_to_date(item["recurrence"], date_str)
            item["streak"] = cur_s
            item["best_streak"] = best_s
            pct_val, pct_lbl = compute_habit_percentile(item["title"], tier_num, cur_s, item["completed"])
            item["percentile_pct"] = pct_val
            item["percentile_label"] = pct_lbl
            habits.append(item)

        scheduled_routines = [h for h in habits if h["scheduled_today"]]

        workouts = []
        total_volume = 0.0
        total_sets = 0
        for wr in conn.execute(
            """
            SELECT id, date, exercise, sets, reps, weight_kg, notes, created_at
            FROM workouts WHERE date = ?
            ORDER BY id DESC
            """,
            (date_str,),
        ).fetchall():
            item = dict(wr)
            vol = round(float(item["sets"]) * float(item["reps"]) * float(item["weight_kg"]), 1)
            item["volume_kg"] = vol
            total_volume += vol
            total_sets += int(item["sets"])
            workouts.append(item)

        nutrition = [
            dict(r)
            for r in conn.execute(
                """
                SELECT id, date, name, meal, calories, protein_g, carbs_g, fat_g, created_at
                FROM nutrition_logs WHERE date = ?
                ORDER BY id DESC
                """,
                (date_str,),
            ).fetchall()
        ]
        total_calories = sum(int(n["calories"]) for n in nutrition)
        total_protein = round(sum(float(n["protein_g"]) for n in nutrition), 1)
        total_carbs = round(sum(float(n["carbs_g"]) for n in nutrition), 1)
        total_fat = round(sum(float(n["fat_g"]) for n in nutrition), 1)

        water_rows = [
            dict(r)
            for r in conn.execute(
                "SELECT id, date, amount_ml, created_at FROM water_logs WHERE date = ? ORDER BY id DESC",
                (date_str,),
            ).fetchall()
        ]
        total_water_ml = sum(int(w["amount_ml"]) for w in water_rows)

        checkin = get_checkin_dict(conn, date_str)
        heatmap = get_habit_heatmap(conn, date_str, 30)
        wellbeing_trend = get_wellbeing_trend(conn, date_str, 14)
        goals = get_goals_list(conn)
        templates = get_workout_templates(conn)
        exercise_targets = get_smart_exercise_targets(conn)

        b_row = conn.execute(
            "SELECT date, briefing, schedule_json, updated_at FROM daily_briefings WHERE date = ?",
            (date_str,),
        ).fetchone()
        daily_briefing = None
        if b_row:
            daily_briefing = {
                "date": b_row["date"],
                "briefing": b_row["briefing"],
                "schedule": json.loads(b_row["schedule_json"] or "[]"),
                "updated_at": b_row["updated_at"],
            }

        hi_row = conn.execute(
            "SELECT date, headline, macro_advice, recovery_advice, action_items_json, updated_at FROM health_insights WHERE date = ?",
            (date_str,),
        ).fetchone()
        health_insight = None
        if hi_row:
            health_insight = {
                "date": hi_row["date"],
                "headline": hi_row["headline"],
                "macro_advice": hi_row["macro_advice"],
                "recovery_advice": hi_row["recovery_advice"],
                "action_items": json.loads(hi_row["action_items_json"] or "[]"),
                "updated_at": hi_row["updated_at"],
            }

        wi_row = conn.execute(
            "SELECT date, summary, weekly_volume_kg, monthly_volume_kg, recommendations_json, updated_at FROM workout_insights ORDER BY date DESC LIMIT 1"
        ).fetchone()
        workout_insight = None
        if wi_row:
            workout_insight = {
                "date": wi_row["date"],
                "summary": wi_row["summary"],
                "weekly_volume_kg": wi_row["weekly_volume_kg"],
                "monthly_volume_kg": wi_row["monthly_volume_kg"],
                "recommendations": json.loads(wi_row["recommendations_json"] or "[]"),
                "updated_at": wi_row["updated_at"],
            }

        rn_rows = conn.execute(
            "SELECT id, date, source_url, source_title, question, summary, best_solution, takeaways_json, created_at FROM reading_notes ORDER BY id DESC LIMIT 12"
        ).fetchall()
        reading_notes = [
            {
                "id": r["id"],
                "date": r["date"],
                "source_url": r["source_url"],
                "source_title": r["source_title"],
                "question": r["question"],
                "summary": r["summary"],
                "best_solution": r["best_solution"],
                "takeaways": json.loads(r["takeaways_json"] or "[]"),
                "created_at": r["created_at"],
            }
            for r in rn_rows
        ]

        tasks_done = sum(1 for t in tasks if t["completed"])
        habits_done = sum(1 for h in scheduled_routines if h["completed"])
        habits_total = len(scheduled_routines)
        habit_points = sum(
            tier_score_weight(h.get("tier_achieved", 1))
            for h in scheduled_routines
            if h["completed"]
        )

        # Academic grade score (0-100) from routines (scaled by Dummy/T1/T2/T3), tasks, and health logs
        task_ratio = (tasks_done / len(tasks)) if tasks else 1.0
        habit_ratio = min(1.25, habit_points / habits_total) if habits_total else 1.0
        water_ratio = min(1.0, total_water_ml / max(1, settings["water_goal_ml"]))
        cal_ratio = min(1.0, total_calories / max(1, settings["calorie_goal"]))
        nutrition_score = (
            cal_ratio
            if total_calories <= settings["calorie_goal"] * 1.15
            else max(0.5, 1.0 - (total_calories - settings["calorie_goal"] * 1.15) / 1000)
        )
        workout_ratio = min(1.0, total_volume / max(1, settings["workout_goal_volume"] * 0.4)) if workouts else 0.0
        health_score = (water_ratio * 0.35) + (nutrition_score * 0.35) + (workout_ratio * 0.30)

        life_score = min(100, round((habit_ratio * 40) + (task_ratio * 30) + (health_score * 30)))
        letter_grade = "REST" if rest_mode["active"] else compute_letter_grade(life_score)

        bw_row = conn.execute(
            "SELECT date, weight_kg FROM body_weight_logs WHERE date <= ? ORDER BY date DESC LIMIT 1",
            (date_str,),
        ).fetchone()
        body_weight = dict(bw_row) if bw_row else None

        ci_hist_rows = conn.execute(
            """
            SELECT date, mood, energy, sleep_hours, sleep_quality, journal, updated_at
            FROM checkins
            ORDER BY date DESC
            LIMIT 20
            """
        ).fetchall()
        checkin_history = [dict(r) for r in ci_hist_rows]

        # Emergency Radar: all uncompleted tasks across dates sorted by escalated urgency_score
        pending_rows = conn.execute(
            """
            SELECT id, date, title, scheduled_time, duration_min, category, sort_order, completed,
                   importance, deadline_date, progress_pct
            FROM tasks
            WHERE completed = 0
            ORDER BY id ASC
            """
        ).fetchall()
        emergency_radar = [compute_task_urgency(dict(r), date_str) for r in pending_rows]
        emergency_radar = [item for item in emergency_radar if item["urgency_score"] > 0]
        emergency_radar.sort(key=lambda x: (-x["urgency_score"], -x["importance"], x["days_left"], x["id"]))
        emergency_radar = emergency_radar[:15]

        # Study & Skill Practice logs for date_str
        study_logs = [
            dict(r)
            for r in conn.execute(
                "SELECT id, date, subject, duration_min, focus_rating, notes, created_at FROM study_logs WHERE date = ? ORDER BY id DESC",
                (date_str,),
            ).fetchall()
        ]
        practice_skills = [
            dict(r)
            for r in conn.execute(
                "SELECT id, name, metric_unit, target_label FROM practice_skills ORDER BY name ASC"
            ).fetchall()
        ]
        practice_logs = [
            dict(r)
            for r in conn.execute(
                "SELECT id, skill_id, skill_name, date, duration_min, metric_value, metric_unit, notes, created_at FROM practice_logs WHERE date = ? ORDER BY id DESC",
                (date_str,),
            ).fetchall()
        ]
        study_min = sum(int(s["duration_min"]) for s in study_logs)
        practice_min = sum(int(p["duration_min"]) for p in practice_logs)

        mr_row = conn.execute(
            """
            SELECT month, headline, executive_summary, overall_grade, section_grades_json,
                   domain_highlights_json, recommendations_json, metrics_json, updated_at
            FROM monthly_reviews ORDER BY month DESC LIMIT 1
            """
        ).fetchone()
        monthly_review = None
        if mr_row:
            monthly_review = {
                "month": mr_row["month"],
                "headline": mr_row["headline"],
                "executive_summary": mr_row["executive_summary"],
                "overall_grade": mr_row["overall_grade"] or "B",
                "section_grades": json.loads(mr_row["section_grades_json"] or "{}"),
                "domain_highlights": json.loads(mr_row["domain_highlights_json"] or "{}"),
                "recommendations": json.loads(mr_row["recommendations_json"] or "[]"),
                "metrics": json.loads(mr_row["metrics_json"] or "{}"),
                "updated_at": mr_row["updated_at"],
            }
        monthly_metrics_preview = gather_monthly_review_metrics(
            conn,
            date_str,
            precomputed_streaks=precomputed_streaks,
            settings=settings,
        )
        monthly_benchmark = get_locked_monthly_benchmark(conn, date_str[:7])
        monthly_scorecard = compute_live_monthly_scorecard(
            conn,
            date_str,
            benchmark=monthly_benchmark,
            settings=settings,
            habit_dates_map=habit_dates_map,
            rest_mode=rest_mode,
        )

        start_7d = (date.fromisoformat(date_str) - timedelta(days=6)).isoformat()
        gym_7d = conn.execute(
            "SELECT COUNT(DISTINCT date) FROM workouts WHERE date BETWEEN ? AND ?", (start_7d, date_str)
        ).fetchone()[0]
        study_7d = conn.execute(
            "SELECT COUNT(DISTINCT date) FROM study_logs WHERE date BETWEEN ? AND ?", (start_7d, date_str)
        ).fetchone()[0]
        compound_percentile = compute_compound_percentile(habits, int(gym_7d or 0), int(study_7d or 0))
        lapsed_items = detect_lapsed_items(conn, date_str, rest_mode, habit_dates_map=habit_dates_map)
        early_warnings = detect_early_dropoffs(conn, date_str, rest_mode, habit_dates_map=habit_dates_map)
        lapse_lessons = search_lapse_lessons(conn, "")

        return {
            "date": date_str,
            "settings": settings,
            "rest_mode": rest_mode,
            "compound_percentile": compound_percentile,
            "lapsed_items": lapsed_items,
            "early_warnings": early_warnings,
            "lapse_lessons": lapse_lessons,
            "summary": {
                "life_score": life_score,
                "letter_grade": letter_grade,
                "rest_protected": rest_mode["active"],
                "tasks_done": tasks_done,
                "tasks_total": len(tasks),
                "habits_done": habits_done,
                "habits_total": habits_total,
                "calories": total_calories,
                "protein_g": total_protein,
                "carbs_g": total_carbs,
                "fat_g": total_fat,
                "water_ml": total_water_ml,
                "workout_volume_kg": round(total_volume, 1),
                "workout_sets": total_sets,
                "steps": int(checkin.get("steps") or 0),
                "active_kcal": int(checkin.get("active_kcal") or 0),
                "goals_active": len(goals),
                "body_weight_kg": body_weight["weight_kg"] if body_weight else None,
                "study_min": study_min,
                "practice_min": practice_min,
                "compound_percentile_label": compound_percentile["label"],
            },
            "tasks": tasks,
            "emergency_radar": emergency_radar,
            "habits": habits,
            "scheduled_routines": scheduled_routines,
            "heatmap": heatmap,
            "workouts": workouts,
            "workout_templates": templates,
            "exercise_targets": exercise_targets,
            "workout_insight": workout_insight,
            "nutrition": nutrition,
            "water": water_rows,
            "study_logs": study_logs,
            "practice_skills": practice_skills,
            "practice_logs": practice_logs,
            "checkin": checkin,
            "checkin_history": checkin_history,
            "wellbeing_trend": wellbeing_trend,
            "goals": goals,
            "daily_briefing": daily_briefing,
            "health_insight": health_insight,
            "reading_notes": reading_notes,
            "body_weight": body_weight,
            "monthly_review": monthly_review,
            "monthly_metrics": monthly_metrics_preview,
            "monthly_benchmark": monthly_benchmark,
            "monthly_scorecard": monthly_scorecard,
            "finance": get_finance_snapshot(conn, date_str),
            "sentinel": get_sentinel_state(conn),
            "email_alerts": get_active_email_alerts(conn),
            "watched_sites": get_watched_sites(conn),
            "auto_tick_rules": get_auto_tick_rules(conn),
            "latest_companion": get_latest_companion_capture(conn),
            "sync_version": get_sync_version(conn),
        }


def get_auto_tick_rules(conn: Any) -> list[dict[str, Any]]:
    rows = conn.execute(
        """
        SELECT r.id, r.metric, r.threshold, r.habit_id, r.enabled, r.last_notified_date, r.created_at,
               COALESCE(h.title, '') AS habit_title
        FROM auto_tick_rules r
        LEFT JOIN habits h ON h.id = r.habit_id
        ORDER BY r.id ASC
        """
    ).fetchall()
    out: list[dict[str, Any]] = []
    for row in rows:
        item = dict(row)
        item["enabled"] = bool(item.get("enabled"))
        out.append(item)
    return out


def set_habit_completion(
    conn: Any,
    habit_id: int,
    date_str: str,
    completed: bool = True,
    mode: str = "full",
    tier_achieved: int | None = None,
    metric_value: float = 0.0,
) -> None:
    """Insert/update or clear habit_logs completion record (shared by manual UI toggle and Auto-Tick)."""
    if completed:
        if tier_achieved is None:
            t_val = 0 if mode == "bare_minimum" else 1
        else:
            t_val = max(0, min(3, int(tier_achieved)))
        clean_mode = "bare_minimum" if t_val == 0 else (mode if mode in ("full", "bare_minimum") else "full")
        conn.execute(
            """
            INSERT INTO habit_logs (habit_id, date, completed, mode, tier_achieved, metric_value)
            VALUES (?, ?, 1, ?, ?, ?)
            ON CONFLICT(habit_id, date) DO UPDATE SET
                completed = 1,
                mode = excluded.mode,
                tier_achieved = excluded.tier_achieved,
                metric_value = excluded.metric_value
            """,
            (int(habit_id), date_str, clean_mode, t_val, round(float(metric_value or 0.0), 1)),
        )
    else:
        conn.execute("DELETE FROM habit_logs WHERE habit_id = ? AND date = ?", (int(habit_id), date_str))


def get_progress(range_key: str, end_date_str: str) -> dict[str, Any]:
    days = 30 if range_key == "30d" else 7
    end_d = date.fromisoformat(end_date_str)
    start_d = end_d - timedelta(days=days - 1)
    start_str = start_d.isoformat()

    with get_conn() as conn:
        settings = get_settings(conn)
        total_habits = conn.execute("SELECT COUNT(*) FROM habits WHERE active = 1").fetchone()[0]

        cal_map = {
            r["date"]: int(r["total_cal"])
            for r in conn.execute(
                "SELECT date, SUM(calories) AS total_cal FROM nutrition_logs WHERE date BETWEEN ? AND ? GROUP BY date",
                (start_str, end_date_str),
            ).fetchall()
        }
        water_map = {
            r["date"]: int(r["total_water"])
            for r in conn.execute(
                "SELECT date, SUM(amount_ml) AS total_water FROM water_logs WHERE date BETWEEN ? AND ? GROUP BY date",
                (start_str, end_date_str),
            ).fetchall()
        }
        vol_map = {
            r["date"]: round(float(r["total_vol"]), 1)
            for r in conn.execute(
                "SELECT date, SUM(sets * reps * weight_kg) AS total_vol FROM workouts WHERE date BETWEEN ? AND ? GROUP BY date",
                (start_str, end_date_str),
            ).fetchall()
        }
        hab_map = {
            r["date"]: int(r["done_cnt"])
            for r in conn.execute(
                """
                SELECT l.date, COUNT(*) AS done_cnt
                FROM habit_logs l
                JOIN habits h ON h.id = l.habit_id AND h.active = 1
                WHERE l.completed = 1 AND l.date BETWEEN ? AND ?
                GROUP BY l.date
                """,
                (start_str, end_date_str),
            ).fetchall()
        }
        ci_map = {
            r["date"]: dict(r)
            for r in conn.execute(
                "SELECT date, mood, energy, sleep_hours FROM checkins WHERE date BETWEEN ? AND ?",
                (start_str, end_date_str),
            ).fetchall()
        }

        series: list[dict[str, Any]] = []
        for i in range(days):
            cur = start_d + timedelta(days=i)
            ds = cur.isoformat()
            done_h = hab_map.get(ds, 0)
            rate = round((done_h / total_habits) * 100) if total_habits > 0 else 0
            ci = ci_map.get(ds)
            series.append(
                {
                    "date": ds,
                    "label": cur.strftime("%a") if days == 7 else cur.strftime("%m/%d"),
                    "calories": cal_map.get(ds, 0),
                    "water_ml": water_map.get(ds, 0),
                    "workout_volume_kg": vol_map.get(ds, 0.0),
                    "habit_rate": min(100, rate),
                    "habits_done": done_h,
                    "mood": ci["mood"] if ci else None,
                    "energy": ci["energy"] if ci else None,
                    "sleep_hours": ci["sleep_hours"] if ci else None,
                }
            )

        active_cal = [s["calories"] for s in series if s["calories"] > 0]
        active_vol = [s["workout_volume_kg"] for s in series if s["workout_volume_kg"] > 0]
        return {
            "range": "30d" if days == 30 else "7d",
            "end_date": end_date_str,
            "settings": settings,
            "kpis": {
                "avg_calories": round(sum(active_cal) / len(active_cal)) if active_cal else 0,
                "total_volume_kg": round(sum(active_vol)),
                "workout_days": len(active_vol),
                "avg_habit_rate": round(sum(s["habit_rate"] for s in series) / len(series)) if series else 0,
                "avg_water_ml": round(sum(s["water_ml"] for s in series) / len(series)) if series else 0,
            },
            "series": series,
        }


_CHAT_ROOMS = {"coach", "reader", "planner"}


def _norm_chat_room(room: str | None) -> str:
    r = (room or "coach").strip().lower()
    return r if r in _CHAT_ROOMS else "coach"


def get_chat_history(date_str: str, room: str = "coach", limit: int = 40) -> list[dict[str, Any]]:
    rname = _norm_chat_room(room)
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT id, date, room, role, content, actions_json, image_data, created_at FROM chat_messages WHERE date = ? AND room = ? ORDER BY id ASC LIMIT ?",
            (date_str, rname, limit),
        ).fetchall()
        out = []
        for r in rows:
            item = dict(r)
            try:
                item["actions"] = json.loads(item.pop("actions_json") or "[]")
            except json.JSONDecodeError:
                item["actions"] = []
            item["image_data"] = str(item.get("image_data") or "")
            out.append(item)
        return out


def save_chat_message(
    date_str: str,
    role: str,
    content: str,
    actions: list[dict[str, Any]] | None = None,
    room: str = "coach",
    image_data: str = "",
) -> dict[str, Any]:
    rname = _norm_chat_room(room)
    clean_img = (image_data or "").strip()
    if clean_img and not clean_img.startswith("data:image/"):
        clean_img = ""
    with get_conn() as conn:
        actions_list = actions or []
        cur = conn.execute(
            "INSERT INTO chat_messages (date, room, role, content, actions_json, image_data) VALUES (?, ?, ?, ?, ?, ?)",
            (date_str, rname, role, content, json.dumps(actions_list, ensure_ascii=False), clean_img),
        )
        msg_id = int(cur.lastrowid)
        row = conn.execute(
            "SELECT id, date, room, role, content, image_data, created_at FROM chat_messages WHERE id = ?",
            (msg_id,),
        ).fetchone()
        item = dict(row)
        item["actions"] = actions_list
        return item


def get_schedule_range(start_str: str, end_str: str) -> dict[str, Any]:
    """Fetch scheduled dated events, deadlines, and one-off tasks ONLY (routines stay in Routines)."""
    with get_conn() as conn:
        rows = conn.execute(
            """
            SELECT id, date, title, scheduled_time, duration_min, category, sort_order, completed,
                   importance, deadline_date, progress_pct
            FROM tasks
            WHERE (date BETWEEN ? AND ?)
               OR (deadline_date != '' AND deadline_date BETWEEN ? AND ?)
            ORDER BY date ASC,
                     CASE WHEN scheduled_time = '' THEN 1 ELSE 0 END ASC,
                     scheduled_time ASC,
                     sort_order ASC,
                     id ASC
            """,
            (start_str, end_str, start_str, end_str),
        ).fetchall()
        events = []
        by_date: dict[str, list[dict[str, Any]]] = {}
        seen_keys: set[tuple[int, str]] = set()
        for r in rows:
            raw = dict(r)
            target_dates = [raw["date"]]
            dl = (raw.get("deadline_date") or "").strip()
            if dl and dl != raw["date"] and start_str <= dl <= end_str:
                target_dates.append(dl)
            for ds in target_dates:
                if not (start_str <= ds <= end_str):
                    continue
                if (raw["id"], ds) in seen_keys:
                    continue
                seen_keys.add((raw["id"], ds))
                item = compute_task_urgency(raw, ds)
                item["display_date"] = ds
                item["is_deadline_marker"] = bool(dl and ds == dl and dl != raw["date"])
                item["kind"] = "task"
                events.append(item)
                by_date.setdefault(ds, []).append(item)

        for ds in by_date:
            by_date[ds].sort(key=lambda x: (1 if not x.get("scheduled_time") else 0, x.get("scheduled_time") or "", -x.get("urgency_score", 0), x["id"]))

        return {"start": start_str, "end": end_str, "events": events, "by_date": by_date}


def get_habit_detail(habit_id: int, end_date_str: str, days: int = 30) -> dict[str, Any] | None:
    """Return individual habit metadata, streaks, weekday stats, and 30-day calendar history."""
    with get_conn() as conn:
        hrow = conn.execute(
            "SELECT id, title, target_label, routine_period, recurrence, scheduled_time, bare_minimum FROM habits WHERE id = ? AND active = 1",
            (habit_id,),
        ).fetchone()
        if not hrow:
            return None
        cur_s, best_s = _compute_habit_streak(conn, habit_id, end_date_str)
        end_d = date.fromisoformat(end_date_str)
        start_d = end_d - timedelta(days=days - 1)
        done_rows = conn.execute(
            "SELECT date, mode FROM habit_logs WHERE habit_id = ? AND completed = 1 AND date BETWEEN ? AND ?",
            (habit_id, start_d.isoformat(), end_date_str),
        ).fetchall()
        done_map = {r["date"]: r["mode"] for r in done_rows}

        history = []
        weekday_stats: dict[str, dict[str, int]] = {}
        scheduled_days = 0
        for i in range(days):
            cur = start_d + timedelta(days=i)
            ds = cur.isoformat()
            wd = cur.strftime("%a")
            completed = ds in done_map
            applies = _habit_applies_to_date(hrow["recurrence"], ds)
            if applies:
                scheduled_days += 1
            history.append(
                {
                    "date": ds,
                    "day": cur.day,
                    "label": cur.strftime("%b %d"),
                    "weekday": wd,
                    "completed": completed,
                    "mode": done_map.get(ds, ""),
                    "scheduled": applies,
                }
            )
            st = weekday_stats.setdefault(wd, {"done": 0, "total": 0})
            if applies:
                st["total"] += 1
            if completed:
                st["done"] += 1

        done_cnt = sum(1 for h in history if h["completed"])
        denom = max(1, scheduled_days)
        rate = min(100, round((done_cnt / denom) * 100))
        return {
            "habit": dict(hrow),
            "streak": cur_s,
            "best_streak": best_s,
            "days": days,
            "days_done": done_cnt,
            "completion_rate": rate,
            "weekday_stats": weekday_stats,
            "history": history,
        }


def get_exercise_progression(exercise: str | None = None) -> dict[str, Any]:
    """Return distinct exercises, dated weight progression for selected exercise, smart target, and body weight history."""
    with get_conn() as conn:
        ex_rows = conn.execute(
            """
            SELECT exercise, COUNT(*) AS cnt, MAX(date) AS last_date
            FROM workouts
            GROUP BY exercise
            ORDER BY cnt DESC, last_date DESC, exercise ASC
            """
        ).fetchall()
        exercises = [r["exercise"] for r in ex_rows]
        selected = exercise if (exercise and exercise in exercises) else (exercises[0] if exercises else "")

        history: list[dict[str, Any]] = []
        if selected:
            rows = conn.execute(
                """
                SELECT id, date, exercise, sets, reps, weight_kg, notes
                FROM workouts
                WHERE lower(exercise) = lower(?)
                ORDER BY date ASC, id ASC
                """,
                (selected,),
            ).fetchall()
            for r in rows:
                d = dict(r)
                d["volume_kg"] = round(float(d["sets"]) * float(d["reps"]) * float(d["weight_kg"]), 1)
                history.append(d)

        targets = get_smart_exercise_targets(conn)
        smart_target = targets.get(selected.strip().lower()) if selected else None

        bw_rows = conn.execute(
            "SELECT date, weight_kg FROM body_weight_logs ORDER BY date ASC LIMIT 60"
        ).fetchall()
        body_weight_history = [dict(r) for r in bw_rows]

        return {
            "exercises": exercises,
            "selected": selected,
            "history": history,
            "smart_target": smart_target,
            "body_weight_history": body_weight_history,
        }


def get_practice_progression(skill: str | None = None) -> dict[str, Any]:
    """Return selectable practice skills, dated metric progression for selected skill, and recent study sessions."""
    with get_conn() as conn:
        sk_rows = conn.execute(
            "SELECT id, name, metric_unit, target_label FROM practice_skills ORDER BY name ASC"
        ).fetchall()
        skills = [dict(r) for r in sk_rows]
        names = [s["name"] for s in skills]
        selected = ""
        if skill:
            for n in names:
                if n.lower() == skill.strip().lower():
                    selected = n
                    break
        if not selected and names:
            selected = names[0]

        sel_meta = next((s for s in skills if s["name"] == selected), None)
        history: list[dict[str, Any]] = []
        if selected:
            history = [
                dict(r)
                for r in conn.execute(
                    """
                    SELECT id, skill_id, skill_name, date, duration_min, metric_value, metric_unit, notes
                    FROM practice_logs
                    WHERE lower(skill_name) = lower(?)
                    ORDER BY date ASC, id ASC
                    """,
                    (selected,),
                ).fetchall()
            ]

        study_recent = [
            dict(r)
            for r in conn.execute(
                "SELECT id, date, subject, duration_min, focus_rating, notes FROM study_logs ORDER BY date DESC, id DESC LIMIT 20"
            ).fetchall()
        ]
        return {
            "skills": skills,
            "selected": selected,
            "selected_meta": sel_meta,
            "history": history,
            "study_recent": study_recent,
        }


def gather_monthly_review_metrics(
    conn: sqlite3.Connection,
    date_str: str,
    precomputed_streaks: dict[int, int] | None = None,
    settings: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Aggregate 30-day metrics across Gym, Skill Practice, Study, Macros, Habits, and Mood/Sleep."""
    end_d = date.fromisoformat(date_str)
    start_d = end_d - timedelta(days=29)
    start_str = start_d.isoformat()
    if settings is None:
        settings = get_settings(conn)

    # 1. Gym PPL progression & volume
    wo_rows = conn.execute(
        "SELECT date, exercise, sets, reps, weight_kg FROM workouts WHERE date BETWEEN ? AND ? ORDER BY date ASC, id ASC",
        (start_str, date_str),
    ).fetchall()
    total_vol = round(sum(float(r["sets"]) * float(r["reps"]) * (float(r["weight_kg"]) or 1.0) for r in wo_rows), 1)
    wo_days = len({r["date"] for r in wo_rows})
    ex_prog: dict[str, dict[str, Any]] = {}
    for r in wo_rows:
        ex = r["exercise"]
        w = float(r["weight_kg"] or 0)
        if ex not in ex_prog:
            ex_prog[ex] = {"exercise": ex, "first_kg": w, "latest_kg": w, "sessions": 1}
        else:
            ex_prog[ex]["latest_kg"] = w
            ex_prog[ex]["sessions"] += 1
    lift_deltas = [
        {**v, "delta_kg": round(v["latest_kg"] - v["first_kg"], 1)}
        for v in ex_prog.values()
    ]
    lift_deltas.sort(key=lambda x: (-x["sessions"], -abs(x["delta_kg"])))

    # 2. Skill Practice curves
    pr_rows = conn.execute(
        "SELECT skill_name, date, duration_min, metric_value, metric_unit FROM practice_logs WHERE date BETWEEN ? AND ? ORDER BY date ASC, id ASC",
        (start_str, date_str),
    ).fetchall()
    pr_map: dict[str, dict[str, Any]] = {}
    for r in pr_rows:
        sk = r["skill_name"]
        val = float(r["metric_value"] or 0)
        dur = int(r["duration_min"] or 0)
        if sk not in pr_map:
            pr_map[sk] = {"skill": sk, "unit": r["metric_unit"], "first_val": val, "latest_val": val, "sessions": 1, "total_min": dur}
        else:
            pr_map[sk]["latest_val"] = val
            pr_map[sk]["sessions"] += 1
            pr_map[sk]["total_min"] += dur
    practice_summary = [
        {**v, "delta": round(v["latest_val"] - v["first_val"], 2)}
        for v in pr_map.values()
    ]

    # 3. Study Hours
    st_rows = conn.execute(
        "SELECT subject, duration_min, focus_rating FROM study_logs WHERE date BETWEEN ? AND ?",
        (start_str, date_str),
    ).fetchall()
    study_total_min = sum(int(r["duration_min"] or 0) for r in st_rows)
    study_avg_focus = round(sum(float(r["focus_rating"] or 0) for r in st_rows) / len(st_rows), 1) if st_rows else 0.0
    study_subjects = list({r["subject"] for r in st_rows})[:6]

    # 4. Daily Macros & Protein
    nut_rows = conn.execute(
        """
        SELECT date, SUM(calories) AS cal, SUM(protein_g) AS p, SUM(carbs_g) AS c, SUM(fat_g) AS f
        FROM nutrition_logs WHERE date BETWEEN ? AND ? GROUP BY date
        """,
        (start_str, date_str),
    ).fetchall()
    n_days = len(nut_rows)
    avg_cal = round(sum(float(r["cal"] or 0) for r in nut_rows) / n_days) if n_days else 0
    avg_pro = round(sum(float(r["p"] or 0) for r in nut_rows) / n_days, 1) if n_days else 0.0
    avg_carb = round(sum(float(r["c"] or 0) for r in nut_rows) / n_days, 1) if n_days else 0.0
    avg_fat = round(sum(float(r["f"] or 0) for r in nut_rows) / n_days, 1) if n_days else 0.0

    # 5. Habit Consistency & Level-Up Candidates
    h_rows = conn.execute(
        "SELECT id, title, recurrence, difficulty_tier, difficulty_tiers_json FROM habits WHERE active = 1 ORDER BY sort_order, id"
    ).fetchall()
    done_rows = conn.execute(
        "SELECT habit_id, COUNT(DISTINCT date) AS cnt FROM habit_logs WHERE completed = 1 AND date BETWEEN ? AND ? GROUP BY habit_id",
        (start_str, date_str),
    ).fetchall()
    done_map = {int(r["habit_id"]): int(r["cnt"]) for r in done_rows}
    if precomputed_streaks is None:
        all_hd = _fetch_all_habit_dates(conn, date_str)
        rm = _get_rest_status(conn, date_str)
        r_on = bool(rm.get("active") and rm.get("start_date") and rm.get("end_date"))
        r_st = rm.get("start_date") or ""
        r_en = rm.get("end_date") or ""
    habit_stats = []
    for h in h_rows:
        hid = int(h["id"])
        if precomputed_streaks is not None:
            cur_s = precomputed_streaks.get(hid, 0)
        else:
            cur_s, _ = _calc_streak_from_dates(all_hd.get(hid, set()), (h["recurrence"] or "daily") or "daily", date_str, r_on, r_st, r_en)
        cnt = done_map.get(hid, 0)
        rate = min(100, round((cnt / 30) * 100))
        try:
            tiers = json.loads(h["difficulty_tiers_json"] or "[]")
        except json.JSONDecodeError:
            tiers = []
        habit_stats.append({
            "id": hid,
            "title": h["title"],
            "days_done_30d": cnt,
            "rate_pct": rate,
            "streak": cur_s,
            "tier": int(h["difficulty_tier"] or 1),
            "tiers": tiers,
        })
    avg_habit_rate = round(sum(h["rate_pct"] for h in habit_stats) / len(habit_stats)) if habit_stats else 0

    # 6. Mood & Sleep Trends
    ci_rows = conn.execute(
        "SELECT mood, energy, sleep_hours, sleep_quality FROM checkins WHERE date BETWEEN ? AND ?",
        (start_str, date_str),
    ).fetchall()
    c_cnt = len(ci_rows)
    avg_mood = round(sum(float(r["mood"]) for r in ci_rows) / c_cnt, 1) if c_cnt else 0.0
    avg_energy = round(sum(float(r["energy"]) for r in ci_rows) / c_cnt, 1) if c_cnt else 0.0
    avg_sleep = round(sum(float(r["sleep_hours"]) for r in ci_rows) / c_cnt, 1) if c_cnt else 0.0

    return {
        "month": date_str[:7],
        "window": f"{start_str} ~ {date_str}",
        "gym": {"sessions": wo_days, "volume_kg": total_vol, "lifts": lift_deltas[:6]},
        "practice": {"sessions": len(pr_rows), "total_min": sum(int(r["duration_min"] or 0) for r in pr_rows), "skills": practice_summary},
        "study": {"sessions": len(st_rows), "total_hours": round(study_total_min / 60.0, 1), "total_min": study_total_min, "avg_focus": study_avg_focus, "subjects": study_subjects},
        "nutrition": {"days_logged": n_days, "avg_calories": avg_cal, "avg_protein_g": avg_pro, "avg_carbs_g": avg_carb, "avg_fat_g": avg_fat, "protein_goal": settings["protein_goal"], "calorie_goal": settings["calorie_goal"]},
        "habits": {"avg_rate_pct": avg_habit_rate, "items": habit_stats},
        "wellbeing": {"days_logged": c_cnt, "avg_mood": avg_mood, "avg_energy": avg_energy, "avg_sleep_hours": avg_sleep},
    }


def get_finance_snapshot(
    conn: sqlite3.Connection, date_str: str, month_str: str | None = None
) -> dict[str, Any]:
    """Return Finance categories, balance/savings summary, transactions, donut breakdown, and 14d/6m spending series."""
    month_key = month_str or date_str[:7]

    categories = [
        dict(r)
        for r in conn.execute(
            "SELECT id, name, kind, color, is_default, created_at FROM finance_categories ORDER BY kind DESC, is_default DESC, id ASC"
        ).fetchall()
    ]
    transactions = [
        dict(r)
        for r in conn.execute(
            """
            SELECT id, date, tx_type, category_id, category_name, category_color, amount, note, created_at
            FROM finance_transactions
            ORDER BY date DESC, id DESC
            LIMIT 80
            """
        ).fetchall()
    ]

    totals_row = conn.execute(
        """
        SELECT
            COALESCE(SUM(CASE WHEN tx_type = 'income' THEN amount ELSE 0 END), 0) AS total_inc,
            COALESCE(SUM(CASE WHEN tx_type = 'expense' THEN amount ELSE 0 END), 0) AS total_exp,
            COALESCE(SUM(CASE WHEN tx_type = 'savings' THEN amount ELSE 0 END), 0) AS total_sav
        FROM finance_transactions
        """
    ).fetchone()
    total_inc = float(totals_row["total_inc"] or 0)
    total_exp = float(totals_row["total_exp"] or 0)
    total_sav = float(totals_row["total_sav"] or 0)
    current_balance = round(total_inc - total_exp - total_sav, 2)

    m_row = conn.execute(
        """
        SELECT
            COALESCE(SUM(CASE WHEN tx_type = 'income' THEN amount ELSE 0 END), 0) AS m_inc,
            COALESCE(SUM(CASE WHEN tx_type = 'expense' THEN amount ELSE 0 END), 0) AS m_exp,
            COALESCE(SUM(CASE WHEN tx_type = 'savings' THEN amount ELSE 0 END), 0) AS m_sav
        FROM finance_transactions
        WHERE substr(date, 1, 7) = ?
        """,
        (month_key,),
    ).fetchone()

    today_exp_row = conn.execute(
        "SELECT COALESCE(SUM(amount), 0) AS d_exp FROM finance_transactions WHERE date = ? AND tx_type = 'expense'",
        (date_str,),
    ).fetchone()

    # Expense breakdown for Donut/Pie chart (current month)
    bd_rows = conn.execute(
        """
        SELECT category_name, category_color, SUM(amount) AS total_amt
        FROM finance_transactions
        WHERE tx_type = 'expense' AND substr(date, 1, 7) = ?
        GROUP BY category_name, category_color
        ORDER BY total_amt DESC
        """,
        (month_key,),
    ).fetchall()
    m_exp_total = sum(float(r["total_amt"] or 0) for r in bd_rows)
    expense_breakdown = [
        {
            "category_name": r["category_name"] or "Other",
            "color": r["category_color"] or "#7A98B3",
            "amount": round(float(r["total_amt"] or 0), 2),
            "pct": round((float(r["total_amt"] or 0) / m_exp_total) * 100, 1) if m_exp_total > 0 else 0.0,
        }
        for r in bd_rows
    ]

    # 14-day daily spending series
    end_d = date.fromisoformat(date_str)
    start_d = end_d - timedelta(days=13)
    d_rows = conn.execute(
        """
        SELECT date,
               COALESCE(SUM(CASE WHEN tx_type = 'expense' THEN amount ELSE 0 END), 0) AS exp,
               COALESCE(SUM(CASE WHEN tx_type = 'income' THEN amount ELSE 0 END), 0) AS inc
        FROM finance_transactions
        WHERE date BETWEEN ? AND ?
        GROUP BY date
        """,
        (start_d.isoformat(), date_str),
    ).fetchall()
    d_map = {r["date"]: (float(r["exp"] or 0), float(r["inc"] or 0)) for r in d_rows}
    daily_14d = []
    for i in range(14):
        cur = start_d + timedelta(days=i)
        ds = cur.isoformat()
        exp_v, inc_v = d_map.get(ds, (0.0, 0.0))
        daily_14d.append({
            "date": ds,
            "label": cur.strftime("%m/%d"),
            "expense": round(exp_v, 2),
            "income": round(inc_v, 2),
        })

    # 6-month rollup
    y, m = int(month_key[:4]), int(month_key[5:7])
    months_keys = []
    for back in range(5, -1, -1):
        mm = m - back
        yy = y
        while mm <= 0:
            mm += 12
            yy -= 1
        months_keys.append(f"{yy:04d}-{mm:02d}")
    m6_rows = conn.execute(
        """
        SELECT substr(date, 1, 7) AS ym,
               COALESCE(SUM(CASE WHEN tx_type = 'expense' THEN amount ELSE 0 END), 0) AS exp,
               COALESCE(SUM(CASE WHEN tx_type = 'income' THEN amount ELSE 0 END), 0) AS inc,
               COALESCE(SUM(CASE WHEN tx_type = 'savings' THEN amount ELSE 0 END), 0) AS sav
        FROM finance_transactions
        WHERE substr(date, 1, 7) >= ?
        GROUP BY ym
        """,
        (months_keys[0],),
    ).fetchall()
    m6_map = {r["ym"]: r for r in m6_rows}
    monthly_6m = []
    for ym in months_keys:
        rr = m6_map.get(ym)
        monthly_6m.append({
            "month": ym,
            "label": ym[5:],
            "expense": round(float(rr["exp"] or 0), 2) if rr else 0.0,
            "income": round(float(rr["inc"] or 0), 2) if rr else 0.0,
            "savings": round(float(rr["sav"] or 0), 2) if rr else 0.0,
        })

    return {
        "summary": {
            "month": month_key,
            "current_balance": current_balance,
            "total_saved": round(total_sav, 2),
            "today_expense": round(float(today_exp_row["d_exp"] or 0), 2),
            "month_income": round(float(m_row["m_inc"] or 0), 2),
            "month_expense": round(float(m_row["m_exp"] or 0), 2),
            "month_savings": round(float(m_row["m_sav"] or 0), 2),
        },
        "categories": categories,
        "transactions": transactions,
        "expense_breakdown": expense_breakdown,
        "daily_spending_14d": daily_14d,
        "monthly_spending_6m": monthly_6m,
    }


def ensure_vapid_keys(conn: sqlite3.Connection) -> tuple[str, str, str]:
    rows = {
        r["key"]: r["value"]
        for r in conn.execute(
            "SELECT key, value FROM settings WHERE key IN ('vapid_public_key', 'vapid_private_key', 'vapid_subject')"
        ).fetchall()
    }
    pub = (rows.get("vapid_public_key") or "").strip()
    priv = (rows.get("vapid_private_key") or "").strip()
    subj = (rows.get("vapid_subject") or "mailto:jarvis@liferebuild.local").strip()
    if pub and priv:
        return pub, priv, subj

    import base64
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ec

    key = ec.generate_private_key(ec.SECP256R1())
    priv_pem = key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode("utf-8")
    pub_bytes = key.public_key().public_bytes(
        encoding=serialization.Encoding.X962,
        format=serialization.PublicFormat.UncompressedPoint,
    )
    pub_b64 = base64.urlsafe_b64encode(pub_bytes).rstrip(b"=").decode("ascii")

    for k, v in (("vapid_public_key", pub_b64), ("vapid_private_key", priv_pem), ("vapid_subject", subj)):
        conn.execute(
            "INSERT INTO settings (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (k, v),
        )
    return pub_b64, priv_pem, subj


def list_push_subscriptions(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    return [
        dict(r)
        for r in conn.execute(
            "SELECT id, endpoint, p256dh, auth, user_agent, created_at FROM push_subscriptions ORDER BY id DESC"
        ).fetchall()
    ]


def get_sentinel_config_raw(conn: sqlite3.Connection) -> dict[str, str]:
    keys = (
        "sentinel_enabled",
        "sentinel_last_run",
        "sentinel_last_status",
        "ms_graph_access_token",
        "ms_graph_refresh_token",
        "ms_graph_client_id",
        "ms_graph_client_secret",
        "ms_graph_tenant_id",
        "ms_graph_user_email",
        "ms_graph_user_name",
        "personal_writing_style",
        "personal_sample_replies",
        "companion_token",
        "watcher_last_run",
        "watcher_last_status",
        "vapid_public_key",
        "vapid_private_key",
        "vapid_subject",
    )
    rows = conn.execute(
        f"SELECT key, value FROM settings WHERE key IN ({','.join('?' for _ in keys)})",
        keys,
    ).fetchall()
    out = {k: "" for k in keys}
    for r in rows:
        out[r["key"]] = r["value"] or ""
    if not out["ms_graph_tenant_id"]:
        out["ms_graph_tenant_id"] = "common"
    if not out["companion_token"]:
        out["companion_token"] = (os.environ.get("COMPANION_TOKEN") or "你的專屬密鑰").strip()
    return out


def get_sentinel_state(conn: sqlite3.Connection) -> dict[str, Any]:
    raw = get_sentinel_config_raw(conn)
    pub, _, _ = ensure_vapid_keys(conn)
    has_graph = bool(raw["ms_graph_access_token"].strip() or (raw["ms_graph_refresh_token"].strip() and raw["ms_graph_client_id"].strip()))
    sub_cnt = conn.execute("SELECT COUNT(*) FROM push_subscriptions").fetchone()[0]
    return {
        "enabled": raw["sentinel_enabled"] == "1",
        "poll_interval_min": 15,
        "ms_graph_connected": has_graph,
        "ms_graph_client_id": raw["ms_graph_client_id"],
        "ms_graph_has_secret": bool(raw["ms_graph_client_secret"].strip()),
        "ms_graph_tenant_id": raw["ms_graph_tenant_id"] or "common",
        "ms_graph_user_email": raw["ms_graph_user_email"],
        "ms_graph_user_name": raw["ms_graph_user_name"],
        "personal_writing_style": raw["personal_writing_style"],
        "personal_sample_replies": raw["personal_sample_replies"],
        "companion_token": raw["companion_token"],
        "watcher_last_run": raw["watcher_last_run"],
        "watcher_last_status": raw["watcher_last_status"] or "Idle",
        "push_subscriptions_count": int(sub_cnt or 0),
        "vapid_public_key": pub,
        "last_run": raw["sentinel_last_run"],
        "last_status": raw["sentinel_last_status"] or "Idle",
    }


def get_active_email_alerts(conn: sqlite3.Connection, include_dismissed: bool = False) -> list[dict[str, Any]]:
    sql = (
        "SELECT id, message_id, subject, sender, received_at, category, summary, "
        "action_title, action_date, action_time, dismissed, added_to_plan, push_sent, created_at "
        "FROM email_alerts "
    )
    if not include_dismissed:
        sql += "WHERE dismissed = 0 "
    sql += "ORDER BY id DESC LIMIT 12"
    return [dict(r) for r in conn.execute(sql).fetchall()]


def get_watched_sites(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT id, name, url, enabled, last_hash, last_excerpt, last_summary, "
        "last_checked_at, last_changed_at, last_status, created_at "
        "FROM watched_sites ORDER BY id DESC"
    ).fetchall()
    out: list[dict[str, Any]] = []
    for r in rows:
        d = dict(r)
        d["enabled"] = bool(d.get("enabled"))
        out.append(d)
    return out


def get_latest_companion_capture(conn: sqlite3.Connection) -> dict[str, Any] | None:
    row = conn.execute(
        "SELECT id, title, url, page_text, ai_advice, created_at "
        "FROM companion_captures ORDER BY id DESC LIMIT 1"
    ).fetchone()
    return dict(row) if row is not None else None


def save_companion_capture(title: str, url: str, page_text: str) -> dict[str, Any]:
    t = (title or "").strip()[:240] or "Shared Page"
    u = (url or "").strip()[:1500]
    txt = (page_text or "").strip()[:25000]
    with get_conn() as conn:
        cur = conn.execute(
            "INSERT INTO companion_captures (title, url, page_text, ai_advice) VALUES (?, ?, ?, '')",
            (t, u, txt),
        )
        cid = int(cur.lastrowid) if cur.lastrowid else 0
        row = conn.execute(
            "SELECT id, title, url, page_text, ai_advice, created_at FROM companion_captures WHERE id = ?",
            (cid,),
        ).fetchone()
        # Keep only the latest 30 captures so table stays compact
        conn.execute(
            "DELETE FROM companion_captures WHERE id NOT IN (SELECT id FROM companion_captures ORDER BY id DESC LIMIT 30)"
        )
    return dict(row) if row is not None else {"id": cid, "title": t, "url": u, "page_text": txt, "ai_advice": "", "created_at": ""}


# ---- Autonomous AI Monthly Benchmarks & Live Objective Scorecard ----

_SCORECARD_GRADE_SCORES = {
    "A+": 12, "A": 11, "A-": 10,
    "B+": 9, "B": 8, "B-": 7,
    "C+": 6, "C": 5, "C-": 4,
    "D": 2, "F": 1,
}


def _scorecard_avg_to_grade(avg_score: float) -> str:
    best = "B"
    best_diff = 99.0
    for g, s in _SCORECARD_GRADE_SCORES.items():
        diff = abs(s - avg_score)
        if diff < best_diff:
            best_diff = diff
            best = g
    return best


def _grade_cumulative_mtd(cur: float, target_a: float, days_elapsed: int, days_in_month: int) -> str:
    if cur <= 0 or target_a <= 0:
        return "F"
    full_ratio = cur / target_a
    if full_ratio >= 1.15:
        return "A+"
    if full_ratio >= 1.00:
        return "A"
    expected_mtd = target_a * (max(1, days_elapsed) / max(1, days_in_month))
    pace_ratio = cur / max(0.01, expected_mtd)
    if pace_ratio >= 1.00:
        return "A-"
    if pace_ratio >= 0.90:
        return "B+"
    if pace_ratio >= 0.80:
        return "B"
    if pace_ratio >= 0.70:
        return "B-"
    if pace_ratio >= 0.58:
        return "C+"
    if pace_ratio >= 0.45:
        return "C"
    if pace_ratio >= 0.32:
        return "C-"
    if pace_ratio >= 0.15:
        return "D"
    return "F"


def _grade_rate_ratio(ratio: float, has_data: bool, allow_a: bool = True) -> str:
    if not has_data or ratio <= 0:
        return "F"
    if ratio >= 1.12 and allow_a:
        return "A+"
    if ratio >= 1.00 and allow_a:
        return "A"
    if ratio >= 0.93:
        return "A-"
    if ratio >= 0.85:
        return "B+"
    if ratio >= 0.77:
        return "B"
    if ratio >= 0.68:
        return "B-"
    if ratio >= 0.58:
        return "C+"
    if ratio >= 0.46:
        return "C"
    if ratio >= 0.34:
        return "C-"
    if ratio >= 0.18:
        return "D"
    return "F"


def get_locked_monthly_benchmark(conn: sqlite3.Connection, month_key: str) -> dict[str, Any] | None:
    row = conn.execute(
        """
        SELECT month, locked, study_hours_a, gym_sessions_a, habits_rate_a,
               nutrition_days_a, savings_rate_a, sleep_hours_a, mood_score_a,
               calibration_note, basis_json, locked_at
        FROM monthly_benchmarks
        WHERE month = ?
        """,
        (month_key,),
    ).fetchone()
    if row is None:
        return None
    try:
        basis = json.loads(row["basis_json"] or "{}")
    except json.JSONDecodeError:
        basis = {}
    return {
        "month": row["month"],
        "locked": bool(row["locked"]),
        "study_hours_a": round(float(row["study_hours_a"] or 45.0), 1),
        "gym_sessions_a": int(row["gym_sessions_a"] or 12),
        "habits_rate_a": round(float(row["habits_rate_a"] or 85.0), 1),
        "nutrition_days_a": int(row["nutrition_days_a"] or 18),
        "savings_rate_a": round(float(row["savings_rate_a"] or 25.0), 1),
        "sleep_hours_a": round(float(row["sleep_hours_a"] or 7.5), 1),
        "mood_score_a": round(float(row["mood_score_a"] or 7.5), 1),
        "calibration_note": row["calibration_note"] or "",
        "basis": basis,
        "locked_at": row["locked_at"] or "",
    }


def save_locked_monthly_benchmark(conn: sqlite3.Connection, month_key: str, data: dict[str, Any]) -> dict[str, Any]:
    """Persist and permanently lock AI-calibrated monthly benchmarks (idempotent, never overwrites)."""
    existing = get_locked_monthly_benchmark(conn, month_key)
    if existing is not None:
        return existing
    conn.execute(
        """
        INSERT INTO monthly_benchmarks (
            month, locked, study_hours_a, gym_sessions_a, habits_rate_a,
            nutrition_days_a, savings_rate_a, sleep_hours_a, mood_score_a,
            calibration_note, basis_json, locked_at
        )
        VALUES (?, 1, ?, ?, ?, ?, ?, ?, ?, ?, ?, datetime('now'))
        ON CONFLICT(month) DO NOTHING
        """,
        (
            month_key,
            round(float(data.get("study_hours_a") or 45.0), 1),
            int(data.get("gym_sessions_a") or 12),
            round(float(data.get("habits_rate_a") or 85.0), 1),
            int(data.get("nutrition_days_a") or 18),
            round(float(data.get("savings_rate_a") or 25.0), 1),
            round(float(data.get("sleep_hours_a") or 7.5), 1),
            round(float(data.get("mood_score_a") or 7.5), 1),
            str(data.get("calibration_note") or "").strip(),
            json.dumps(data.get("basis") or {}, ensure_ascii=False),
        ),
    )
    return get_locked_monthly_benchmark(conn, month_key) or {}


def gather_calendar_month_metrics(
    conn: sqlite3.Connection,
    date_str: str,
    settings: dict[str, Any] | None = None,
    habit_dates_map: dict[int, set[str]] | None = None,
    rest_mode: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Aggregate current calendar month-to-date metrics across all 6 objective scorecard domains."""
    anchor = date.fromisoformat(date_str)
    month_key = date_str[:7]
    month_start = anchor.replace(day=1)
    days_in_month = calendar.monthrange(anchor.year, anchor.month)[1]
    days_elapsed = anchor.day
    days_remaining = max(0, days_in_month - days_elapsed)
    start_str = month_start.isoformat()

    if settings is None:
        settings = get_settings(conn)
    if rest_mode is None:
        rest_mode = _get_rest_status(conn, date_str)
    r_on = bool(rest_mode.get("active") and rest_mode.get("start_date") and rest_mode.get("end_date"))
    r_st = rest_mode.get("start_date") or ""
    r_en = rest_mode.get("end_date") or ""

    # 1. Study Hours
    st_rows = conn.execute(
        "SELECT duration_min, focus_rating FROM study_logs WHERE date BETWEEN ? AND ?",
        (start_str, date_str),
    ).fetchall()
    study_min = sum(int(r["duration_min"] or 0) for r in st_rows)
    study_hours = round(study_min / 60.0, 1)
    study_focus = round(sum(float(r["focus_rating"] or 0) for r in st_rows) / len(st_rows), 1) if st_rows else 0.0

    # 2. Gym Sessions
    wo_rows = conn.execute(
        "SELECT date, sets, reps, weight_kg FROM workouts WHERE date BETWEEN ? AND ?",
        (start_str, date_str),
    ).fetchall()
    gym_sessions = len({r["date"] for r in wo_rows})
    gym_volume_kg = round(sum(float(r["sets"]) * float(r["reps"]) * (float(r["weight_kg"]) or 1.0) for r in wo_rows), 1)

    # 3. Routines Consistency (scaled by Dummy 0.6x, Tier 1 1.0x, Tier 2 1.2x, Tier 3 1.4x)
    h_rows = conn.execute("SELECT id, recurrence FROM habits WHERE active = 1").fetchall()
    hlog_tier_rows = conn.execute(
        """
        SELECT habit_id, date, COALESCE(tier_achieved, 1) AS tier_achieved, COALESCE(mode, 'full') AS mode
        FROM habit_logs
        WHERE completed = 1 AND date BETWEEN ? AND ?
        """,
        (start_str, date_str),
    ).fetchall()
    hd_weights: dict[tuple[int, str], float] = {}
    if habit_dates_map is None:
        hd_map: dict[int, set[str]] = {}
    else:
        hd_map = habit_dates_map
    for r in hlog_tier_rows:
        hid_r = int(r["habit_id"])
        ds_r = str(r["date"])
        if habit_dates_map is None:
            hd_map.setdefault(hid_r, set()).add(ds_r)
        t_ach = 0 if (str(r["mode"] or "") == "bare_minimum" and int(r["tier_achieved"] or 0) <= 0) else int(r["tier_achieved"] or 1)
        hd_weights[(hid_r, ds_r)] = tier_score_weight(t_ach)

    expected_mtd = 0
    done_mtd = 0.0
    done_checks_count = 0
    remaining_expected = 0
    for h in h_rows:
        hid = int(h["id"])
        rec = (h["recurrence"] or "daily") or "daily"
        done_set = hd_map.get(hid, set())
        for d_off in range(days_in_month):
            cds = (month_start + timedelta(days=d_off)).isoformat()
            if not _habit_applies_to_date(rec, cds):
                continue
            is_rest_freeze = r_on and (r_st <= cds <= r_en) and rest_mode.get("strategy") == "freeze"
            if cds <= date_str:
                if cds in done_set:
                    done_mtd += hd_weights.get((hid, cds), 1.0)
                    done_checks_count += 1
                    expected_mtd += 1
                elif not is_rest_freeze:
                    expected_mtd += 1
            else:
                if not is_rest_freeze:
                    remaining_expected += 1
    habit_rate_pct = min(125.0, round((done_mtd / expected_mtd) * 100.0, 1)) if expected_mtd > 0 else 0.0

    # 4. Nutrition / Protein Goal Days
    protein_goal = float(settings.get("protein_goal") or 140)
    calorie_goal = float(settings.get("calorie_goal") or 2100)
    nut_rows = conn.execute(
        """
        SELECT date, SUM(calories) AS cal, SUM(protein_g) AS p
        FROM nutrition_logs
        WHERE date BETWEEN ? AND ?
        GROUP BY date
        """,
        (start_str, date_str),
    ).fetchall()
    nut_days_logged = len(nut_rows)
    protein_goal_days = sum(1 for r in nut_rows if float(r["p"] or 0) >= protein_goal)
    avg_protein_g = round(sum(float(r["p"] or 0) for r in nut_rows) / nut_days_logged, 1) if nut_days_logged else 0.0
    avg_calories = round(sum(float(r["cal"] or 0) for r in nut_rows) / nut_days_logged) if nut_days_logged else 0

    # 5. Savings Rate
    fin_row = conn.execute(
        """
        SELECT
            COALESCE(SUM(CASE WHEN tx_type = 'income' THEN amount ELSE 0 END), 0) AS inc,
            COALESCE(SUM(CASE WHEN tx_type = 'expense' THEN amount ELSE 0 END), 0) AS exp,
            COALESCE(SUM(CASE WHEN tx_type = 'savings' THEN amount ELSE 0 END), 0) AS sav
        FROM finance_transactions
        WHERE substr(date, 1, 7) = ?
        """,
        (month_key,),
    ).fetchone()
    m_inc = round(float(fin_row["inc"] or 0), 2)
    m_exp = round(float(fin_row["exp"] or 0), 2)
    m_sav = round(float(fin_row["sav"] or 0), 2)
    savings_rate_pct = round((m_sav / m_inc) * 100.0, 1) if m_inc > 0 else 0.0

    # 6. Sleep & Mood
    ci_rows = conn.execute(
        "SELECT mood, energy, sleep_hours FROM checkins WHERE date BETWEEN ? AND ?",
        (start_str, date_str),
    ).fetchall()
    ci_days = len(ci_rows)
    avg_sleep = round(sum(float(r["sleep_hours"] or 0) for r in ci_rows) / ci_days, 1) if ci_days else 0.0
    avg_mood = round(sum(float(r["mood"] or 0) for r in ci_rows) / ci_days, 1) if ci_days else 0.0
    avg_energy = round(sum(float(r["energy"] or 0) for r in ci_rows) / ci_days, 1) if ci_days else 0.0

    return {
        "month": month_key,
        "month_start": start_str,
        "anchor_date": date_str,
        "days_in_month": days_in_month,
        "days_elapsed": days_elapsed,
        "days_remaining": days_remaining,
        "study": {"hours": study_hours, "sessions": len(st_rows), "avg_focus": study_focus},
        "gym": {"sessions": gym_sessions, "volume_kg": gym_volume_kg},
        "habits": {
            "rate_pct": habit_rate_pct,
            "done_checks": done_checks_count,
            "weighted_points": round(done_mtd, 2),
            "expected_checks": expected_mtd,
            "remaining_expected_checks": remaining_expected,
            "active_count": len(h_rows),
        },
        "nutrition": {
            "protein_goal_days": protein_goal_days,
            "days_logged": nut_days_logged,
            "protein_goal": round(protein_goal, 1),
            "calorie_goal": round(calorie_goal),
            "avg_protein_g": avg_protein_g,
            "avg_calories": avg_calories,
        },
        "finance": {
            "savings_rate_pct": savings_rate_pct,
            "month_income": m_inc,
            "month_savings": m_sav,
            "month_expense": m_exp,
        },
        "wellbeing": {
            "days_logged": ci_days,
            "avg_sleep_hours": avg_sleep,
            "avg_mood": avg_mood,
            "avg_energy": avg_energy,
        },
    }


def gather_calibration_context(
    conn: sqlite3.Connection,
    date_str: str,
    settings: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Gather previous month actuals, active Annual/Quarterly goals, habit difficulty tiers, and sleep/energy baseline."""
    anchor = date.fromisoformat(date_str)
    first_of_cur = anchor.replace(day=1)
    prev_end = first_of_cur - timedelta(days=1)
    prev_month_metrics = gather_calendar_month_metrics(conn, prev_end.isoformat(), settings=settings)

    # Also inspect rolling 14-day sleep & energy baseline right before anchor
    start_14d = (anchor - timedelta(days=14)).isoformat()
    end_prev = (anchor - timedelta(days=1)).isoformat() if anchor > date(2000, 1, 1) else date_str
    ci_14 = conn.execute(
        "SELECT mood, energy, sleep_hours FROM checkins WHERE date BETWEEN ? AND ?",
        (start_14d, date_str),
    ).fetchall()
    n14 = len(ci_14)
    baseline_14d = {
        "days_logged": n14,
        "avg_sleep_hours": round(sum(float(r["sleep_hours"] or 0) for r in ci_14) / n14, 1) if n14 else 0.0,
        "avg_energy": round(sum(float(r["energy"] or 0) for r in ci_14) / n14, 1) if n14 else 0.0,
        "avg_mood": round(sum(float(r["mood"] or 0) for r in ci_14) / n14, 1) if n14 else 0.0,
    }

    # Active Annual / Quarterly / Monthly goals
    g_rows = conn.execute(
        """
        SELECT id, title, category, timeframe, due_date
        FROM goals
        WHERE archived = 0
        ORDER BY CASE timeframe WHEN 'annual' THEN 1 WHEN 'quarterly' THEN 2 WHEN 'monthly' THEN 3 ELSE 4 END, id DESC
        LIMIT 12
        """
    ).fetchall()
    active_goals = [dict(r) for r in g_rows]

    # Current habit difficulty tiers
    h_rows = conn.execute(
        "SELECT title, recurrence, difficulty_tier, difficulty_tiers_json, bare_minimum FROM habits WHERE active = 1 ORDER BY sort_order, id"
    ).fetchall()
    habit_tiers = []
    for h in h_rows[:12]:
        try:
            tiers = json.loads(h["difficulty_tiers_json"] or "[]")
        except json.JSONDecodeError:
            tiers = []
        t_idx = max(1, int(h["difficulty_tier"] or 1))
        t_lbl = tiers[t_idx - 1] if tiers and t_idx <= len(tiers) else ""
        habit_tiers.append({
            "title": h["title"],
            "tier": t_idx,
            "tiers_total": len(tiers),
            "tier_label": t_lbl,
            "recurrence": h["recurrence"],
        })

    if settings is None:
        settings = get_settings(conn)

    # Also compute prior 30-day rolling snapshot up to yesterday in case prev calendar month was empty
    prev_30_metrics = gather_monthly_review_metrics(conn, end_prev, settings=settings)

    return {
        "target_month": date_str[:7],
        "previous_month": prev_month_metrics,
        "prior_30d_summary": {
            "study_hours": prev_30_metrics["study"]["total_hours"],
            "gym_sessions": prev_30_metrics["gym"]["sessions"],
            "habits_rate_pct": prev_30_metrics["habits"]["avg_rate_pct"],
            "nutrition_days_logged": prev_30_metrics["nutrition"]["days_logged"],
            "avg_protein_g": prev_30_metrics["nutrition"]["avg_protein_g"],
            "avg_sleep_hours": prev_30_metrics["wellbeing"]["avg_sleep_hours"],
            "avg_energy": prev_30_metrics["wellbeing"]["avg_energy"],
        },
        "recent_14d_baseline": baseline_14d,
        "active_goals": active_goals,
        "habit_tiers": habit_tiers,
        "daily_targets": {
            "calorie_goal": settings.get("calorie_goal"),
            "protein_goal": settings.get("protein_goal"),
        },
    }


def compute_live_monthly_scorecard(
    conn: sqlite3.Connection,
    date_str: str,
    benchmark: dict[str, Any] | None = None,
    settings: dict[str, Any] | None = None,
    habit_dates_map: dict[int, set[str]] | None = None,
    rest_mode: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Compute live real-time grades (A+ to F), progress vs locked A-minimum, and remaining gaps."""
    m = gather_calendar_month_metrics(
        conn,
        date_str,
        settings=settings,
        habit_dates_map=habit_dates_map,
        rest_mode=rest_mode,
    )
    bm = benchmark or {
        "month": date_str[:7],
        "locked": False,
        "study_hours_a": 45.0,
        "gym_sessions_a": 12,
        "habits_rate_a": 85.0,
        "nutrition_days_a": 18,
        "savings_rate_a": 25.0,
        "sleep_hours_a": 7.5,
        "mood_score_a": 7.5,
        "calibration_note": "",
        "locked_at": "",
    }
    days_in_month = m["days_in_month"]
    days_elapsed = m["days_elapsed"]
    days_rem = m["days_remaining"]
    pace_days = max(1, days_rem)

    # 1. Study Hours
    st_cur = float(m["study"]["hours"])
    st_tar = max(1.0, float(bm["study_hours_a"]))
    st_grade = _grade_cumulative_mtd(st_cur, st_tar, days_elapsed, days_in_month)
    st_gap = round(max(0.0, st_tar - st_cur), 1)
    if st_gap <= 0:
        st_gap_text = f"A-grade standard met ✓ (+{round(st_cur - st_tar, 1):g} hrs buffer)"
    elif days_rem > 0:
        per_day = round(st_gap / pace_days, 2)
        per_day_s = f"{per_day:.2f}".rstrip("0").rstrip(".")
        st_gap_text = f"{st_gap:.1f} hrs away from A (~{per_day_s} hrs/day needed)"
    else:
        st_gap_text = f"{st_gap:.1f} hrs away from A (final day today)"

    # 2. Gym Sessions
    gym_cur = int(m["gym"]["sessions"])
    gym_tar = max(1, int(bm["gym_sessions_a"]))
    gym_grade = _grade_cumulative_mtd(float(gym_cur), float(gym_tar), days_elapsed, days_in_month)
    gym_gap = max(0, gym_tar - gym_cur)
    if gym_gap <= 0:
        gym_gap_text = f"A-grade standard met ✓ (+{gym_cur - gym_tar} sessions buffer)"
    elif days_rem > 0:
        per_wk = round(gym_gap / max(0.25, days_rem / 7.0), 1)
        gym_gap_text = f"{gym_gap} session{'s' if gym_gap != 1 else ''} away from A (~{per_wk:g}/week needed)"
    else:
        gym_gap_text = f"{gym_gap} session{'s' if gym_gap != 1 else ''} away from A (final day today)"

    # 3. Routines Consistency
    hab_cur = float(m["habits"]["rate_pct"])
    hab_tar = max(1.0, float(bm["habits_rate_a"]))
    hab_has = m["habits"]["done_checks"] > 0
    hab_grade = _grade_rate_ratio(hab_cur / hab_tar, hab_has, allow_a=True)
    hab_gap = round(max(0.0, hab_tar - hab_cur), 1)
    if hab_gap <= 0 and hab_has:
        hab_gap_text = f"A-grade standard met ✓ (+{round(hab_cur - hab_tar, 1):g}% buffer)"
    else:
        tot_exp = m["habits"]["expected_checks"] + m["habits"]["remaining_expected_checks"]
        needed_total = math.ceil((hab_tar / 100.0) * tot_exp)
        needed_rem = max(0, needed_total - m["habits"]["done_checks"])
        rem_exp = m["habits"]["remaining_expected_checks"]
        if rem_exp > 0 and needed_rem <= rem_exp:
            req_pct = round((needed_rem / rem_exp) * 100.0, 1)
            hab_gap_text = f"{hab_gap:.1f}% away from A (need ~{req_pct:g}% over remaining {days_rem}d)"
        elif rem_exp > 0:
            hab_gap_text = f"{hab_gap:.1f}% away from A (hit 100% of remaining {days_rem}d to recover)"
        else:
            hab_gap_text = f"{hab_gap:.1f}% away from A ({needed_rem} check-ins short)"

    # 4. Nutrition / Protein Goal Days
    nut_cur = int(m["nutrition"]["protein_goal_days"])
    nut_tar = max(1, int(bm["nutrition_days_a"]))
    nut_grade = _grade_cumulative_mtd(float(nut_cur), float(nut_tar), days_elapsed, days_in_month)
    nut_gap = max(0, nut_tar - nut_cur)
    p_goal = int(round(m["nutrition"]["protein_goal"]))
    if nut_gap <= 0:
        nut_gap_text = f"A-grade standard met ✓ (+{nut_cur - nut_tar} days buffer)"
    elif days_rem > 0:
        if nut_gap <= days_rem:
            nut_gap_text = f"{nut_gap} day{'s' if nut_gap != 1 else ''} away from A (hit {p_goal}g protein on {nut_gap}/{days_rem} remaining days)"
        else:
            nut_gap_text = f"{nut_gap} days away from A (hit {p_goal}g protein daily · {days_rem}d left)"
    else:
        nut_gap_text = f"{nut_gap} day{'s' if nut_gap != 1 else ''} away from A (final day today)"

    # 5. Savings Rate
    fin_cur = float(m["finance"]["savings_rate_pct"])
    fin_tar = max(1.0, float(bm["savings_rate_a"]))
    fin_inc = float(m["finance"]["month_income"])
    fin_sav = float(m["finance"]["month_savings"])
    fin_has = fin_inc > 0 and fin_sav > 0
    fin_grade = _grade_rate_ratio(fin_cur / fin_tar, fin_has, allow_a=True)
    fin_gap = round(max(0.0, fin_tar - fin_cur), 1)
    if fin_inc <= 0:
        fin_gap_text = f"{fin_tar:g}% away from A (log monthly income & savings transfers)"
    elif fin_gap <= 0:
        fin_gap_text = f"A-grade standard met ✓ (+{round(fin_cur - fin_tar, 1):g}% above A)"
    else:
        needed_sav = max(0.0, round((fin_tar / 100.0) * fin_inc - fin_sav, 0))
        fin_gap_text = f"{fin_gap:.1f}% away from A (transfer ~${needed_sav:,.0f} more to savings)"

    # 6. Sleep & Mood
    wb_days = int(m["wellbeing"]["days_logged"])
    sl_cur = float(m["wellbeing"]["avg_sleep_hours"])
    mo_cur = float(m["wellbeing"]["avg_mood"])
    sl_tar = max(4.0, float(bm["sleep_hours_a"]))
    mo_tar = max(4.0, float(bm["mood_score_a"]))
    wb_has = wb_days > 0
    wb_ratio = (0.55 * min(1.2, sl_cur / sl_tar) + 0.45 * min(1.2, mo_cur / mo_tar)) if wb_has else 0.0
    wb_both_met = wb_has and sl_cur >= sl_tar and mo_cur >= mo_tar
    wb_grade = _grade_rate_ratio(wb_ratio, wb_has, allow_a=wb_both_met)
    sl_gap = round(max(0.0, sl_tar - sl_cur), 1)
    mo_gap = round(max(0.0, mo_tar - mo_cur), 1)
    if not wb_has:
        wb_gap_text = f"Log Sleep & Mood check-in (A min: {sl_tar:g}h sleep · {mo_tar:g}/10 mood)"
    elif sl_gap <= 0 and mo_gap <= 0:
        wb_gap_text = f"A-grade standard met ✓ ({sl_cur:g}h sleep · {mo_cur:g}/10 mood)"
    else:
        gap_parts = []
        if sl_gap > 0:
            gap_parts.append(f"{sl_gap:.1f}h avg sleep")
        if mo_gap > 0:
            gap_parts.append(f"{mo_gap:.1f} mood")
        wb_gap_text = " & ".join(gap_parts) + " away from A"
        if sl_gap > 0 and days_rem > 0:
            needed_nightly = min(9.5, round(sl_tar + (sl_gap * days_elapsed / pace_days), 1))
            wb_gap_text += f" (aim ~{needed_nightly:g}h/night)"

    categories = [
        {
            "key": "study",
            "title": "Study Hours",
            "grade": st_grade,
            "current": st_cur,
            "target_a": st_tar,
            "unit": "hrs",
            "progress_text": f"{st_cur:.1f} / {st_tar:.1f} hrs",
            "target_label": f"A ≥ {st_tar:.1f} hrs",
            "pct": min(100, round((st_cur / st_tar) * 100)) if st_tar > 0 else 0,
            "gap_text": st_gap_text,
            "sub_meta": f"{m['study']['sessions']} sessions · avg focus {m['study']['avg_focus']}/10",
        },
        {
            "key": "gym",
            "title": "Gym Sessions",
            "grade": gym_grade,
            "current": gym_cur,
            "target_a": gym_tar,
            "unit": "sessions",
            "progress_text": f"{gym_cur} / {gym_tar} sessions",
            "target_label": f"A ≥ {gym_tar} sessions",
            "pct": min(100, round((gym_cur / gym_tar) * 100)) if gym_tar > 0 else 0,
            "gap_text": gym_gap_text,
            "sub_meta": f"{round(m['gym']['volume_kg']):,} kg total volume this month",
        },
        {
            "key": "habits",
            "title": "Routines Consistency",
            "grade": hab_grade,
            "current": hab_cur,
            "target_a": hab_tar,
            "unit": "%",
            "progress_text": f"{hab_cur:.1f}% / {hab_tar:.1f}%",
            "target_label": f"A ≥ {hab_tar:.1f}%",
            "pct": min(100, round((hab_cur / hab_tar) * 100)) if hab_tar > 0 else 0,
            "gap_text": hab_gap_text,
            "sub_meta": f"{m['habits']['done_checks']}/{m['habits']['expected_checks']} scheduled check-ins",
        },
        {
            "key": "nutrition",
            "title": "Protein Goal Days",
            "grade": nut_grade,
            "current": nut_cur,
            "target_a": nut_tar,
            "unit": "days",
            "progress_text": f"{nut_cur} / {nut_tar} days",
            "target_label": f"A ≥ {nut_tar} days (≥{p_goal}g/d)",
            "pct": min(100, round((nut_cur / nut_tar) * 100)) if nut_tar > 0 else 0,
            "gap_text": nut_gap_text,
            "sub_meta": f"Avg {m['nutrition']['avg_protein_g']}g P · {m['nutrition']['avg_calories']} kcal ({m['nutrition']['days_logged']}d logged)",
        },
        {
            "key": "finance",
            "title": "Savings Rate",
            "grade": fin_grade,
            "current": fin_cur,
            "target_a": fin_tar,
            "unit": "%",
            "progress_text": f"{fin_cur:.1f}% / {fin_tar:.1f}%",
            "target_label": f"A ≥ {fin_tar:.1f}%",
            "pct": min(100, round((fin_cur / fin_tar) * 100)) if fin_tar > 0 else 0,
            "gap_text": fin_gap_text,
            "sub_meta": f"Saved ${fin_sav:,.0f} of ${fin_inc:,.0f} income this month",
        },
        {
            "key": "wellbeing",
            "title": "Sleep & Mood",
            "grade": wb_grade,
            "current": sl_cur,
            "target_a": sl_tar,
            "unit": "h / pts",
            "progress_text": f"{sl_cur:.1f}h · {mo_cur:.1f}/10 vs {sl_tar:.1f}h · {mo_tar:.1f}/10",
            "target_label": f"A ≥ {sl_tar:.1f}h & {mo_tar:.1f}/10",
            "pct": min(100, round(wb_ratio * 100)) if wb_has else 0,
            "gap_text": wb_gap_text,
            "sub_meta": f"{wb_days} check-in days · avg energy {m['wellbeing']['avg_energy']}/10",
        },
    ]

    overall_grade = _scorecard_avg_to_grade(
        sum(_SCORECARD_GRADE_SCORES[c["grade"]] for c in categories) / len(categories)
    )

    return {
        "month": m["month"],
        "anchor_date": date_str,
        "days_elapsed": days_elapsed,
        "days_in_month": days_in_month,
        "days_remaining": days_rem,
        "locked": bool(bm.get("locked")),
        "calibrated": bool(benchmark is not None),
        "overall_grade": overall_grade,
        "categories": categories,
        "metrics": m,
    }


# ---- WebAuthn / Passkey Biometric Credentials ----

def list_webauthn_credentials(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = conn.execute(
        """
        SELECT id, credential_id, alg, sign_count, device_label, created_at
        FROM webauthn_credentials
        ORDER BY id DESC
        """
    ).fetchall()
    return [dict(r) for r in rows]


def get_webauthn_credential(conn: sqlite3.Connection, credential_id: str) -> dict[str, Any] | None:
    row = conn.execute(
        """
        SELECT id, credential_id, public_key_pem, alg, sign_count, device_label, created_at
        FROM webauthn_credentials
        WHERE credential_id = ?
        """,
        (credential_id,),
    ).fetchone()
    return dict(row) if row is not None else None


def save_webauthn_credential(
    conn: sqlite3.Connection,
    credential_id: str,
    public_key_pem: str,
    alg: int = -7,
    sign_count: int = 0,
    device_label: str = "iPhone / iPad Passkey",
) -> dict[str, Any]:
    conn.execute(
        """
        INSERT INTO webauthn_credentials (credential_id, public_key_pem, alg, sign_count, device_label)
        VALUES (?, ?, ?, ?, ?)
        ON CONFLICT(credential_id) DO UPDATE SET
            public_key_pem = excluded.public_key_pem,
            alg = excluded.alg,
            sign_count = excluded.sign_count,
            device_label = excluded.device_label
        """,
        (credential_id, public_key_pem, int(alg), int(sign_count), (device_label or "Passkey")[:80]),
    )
    row = conn.execute(
        "SELECT id, credential_id, alg, sign_count, device_label, created_at FROM webauthn_credentials WHERE credential_id = ?",
        (credential_id,),
    ).fetchone()
    return dict(row) if row is not None else {}


def update_webauthn_sign_count(conn: sqlite3.Connection, credential_id: str, sign_count: int) -> None:
    conn.execute(
        "UPDATE webauthn_credentials SET sign_count = ? WHERE credential_id = ?",
        (int(sign_count), credential_id),
    )


def delete_webauthn_credential(conn: sqlite3.Connection, cred_row_id: int) -> None:
    conn.execute("DELETE FROM webauthn_credentials WHERE id = ?", (int(cred_row_id),))


# ---- Cross-Device Real-Time Sync & Clean-Slate Wipe ----

_SYNC_VER_LOCK = threading.Lock()
_LAST_SYNC_MS = 0


def get_sync_version(conn: Any) -> str:
    global _LAST_SYNC_MS
    row = conn.execute("SELECT value FROM settings WHERE key = 'sync_version'").fetchone()
    if row and row["value"]:
        val = str(row["value"])
        if val.isdigit():
            with _SYNC_VER_LOCK:
                _LAST_SYNC_MS = max(_LAST_SYNC_MS, int(val))
        return val
    ver = str(int(time.time() * 1000))
    conn.execute(
        "INSERT INTO settings (key, value) VALUES ('sync_version', ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (ver,),
    )
    with _SYNC_VER_LOCK:
        _LAST_SYNC_MS = max(_LAST_SYNC_MS, int(ver))
    return ver


def bump_sync_version(conn: Any) -> str:
    global _LAST_SYNC_MS
    with _SYNC_VER_LOCK:
        if _LAST_SYNC_MS == 0:
            row = conn.execute("SELECT value FROM settings WHERE key = 'sync_version'").fetchone()
            if row and str(row["value"]).isdigit():
                _LAST_SYNC_MS = int(row["value"])
        _LAST_SYNC_MS = max(int(time.time() * 1000), _LAST_SYNC_MS + 1)
        ver = str(_LAST_SYNC_MS)
    conn.execute(
        "INSERT INTO settings (key, value) VALUES ('sync_version', ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (ver,),
    )
    return ver


def wipe_all_user_data(conn: Any) -> str:
    """Clear all user/sample records across all tracker, plan, health, finance, and chat tables cleanly."""
    tables = (
        "habit_logs",
        "habits",
        "tasks",
        "workouts",
        "workout_insights",
        "body_weight_logs",
        "nutrition_logs",
        "water_logs",
        "checkins",
        "goal_steps",
        "goals",
        "chat_messages",
        "daily_briefings",
        "health_insights",
        "reading_notes",
        "study_logs",
        "practice_logs",
        "practice_skills",
        "monthly_reviews",
        "monthly_benchmarks",
        "lapse_lessons",
        "finance_transactions",
        "email_alerts",
        "seen_emails",
        "watched_sites",
        "companion_captures",
        "auto_tick_rules",
    )
    for tbl in tables:
        conn.execute(f"DELETE FROM {tbl}")
    conn.execute("DELETE FROM finance_categories WHERE is_default = 0")
    for k, v in (
        ("low_energy_mode", "0"),
        ("rest_mode_active", "0"),
        ("rest_mode_start", ""),
        ("rest_mode_end", ""),
        ("rest_gradual_applied", ""),
        ("sentinel_last_run", ""),
        ("watcher_last_run", ""),
    ):
        conn.execute(
            "INSERT INTO settings (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (k, v),
        )
    return bump_sync_version(conn)


def save_webauthn_challenge(
    conn: Any,
    token: str,
    kind: str,
    rp_id: str,
    challenge_b64: str,
    expires_at: int,
) -> None:
    """Persist a single-use WebAuthn challenge token in DB and prune expired rows."""
    now_ts = int(time.time())
    conn.execute("DELETE FROM webauthn_challenges WHERE expires_at < ?", (now_ts,))
    conn.execute(
        """
        INSERT INTO webauthn_challenges (token, kind, rp_id, challenge_b64, expires_at)
        VALUES (?, ?, ?, ?, ?)
        ON CONFLICT(token) DO UPDATE SET
            kind = excluded.kind,
            rp_id = excluded.rp_id,
            challenge_b64 = excluded.challenge_b64,
            expires_at = excluded.expires_at
        """,
        (token, kind, rp_id, challenge_b64, int(expires_at)),
    )


def consume_webauthn_challenge(conn: Any, token: str, expected_kind: str) -> dict[str, Any] | None:
    """Atomically look up, validate expiration/kind, and delete a single-use WebAuthn challenge."""
    clean = (token or "").strip()
    if not clean:
        return None
    row = conn.execute(
        "SELECT token, kind, rp_id, challenge_b64, expires_at FROM webauthn_challenges WHERE token = ?",
        (clean,),
    ).fetchone()
    if row is None:
        return None
    rec = dict(row)
    conn.execute("DELETE FROM webauthn_challenges WHERE token = ?", (clean,))
    if rec.get("kind") != expected_kind:
        return {"_error": "mismatch"}
    if int(rec.get("expires_at") or 0) < int(time.time()):
        return {"_error": "expired"}
    return rec










