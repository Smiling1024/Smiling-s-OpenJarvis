"""FastAPI backend for LifeRebuild Personal Life OS."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import os
import re
import secrets
import time
import urllib.parse
from datetime import date, timedelta
from pathlib import Path
from typing import Any, Literal

from fastapi import FastAPI, HTTPException, Query, Request, Response
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from coach import (
    MS_GRAPH_SCOPES,
    advise_on_companion_capture,
    analyze_reading_page,
    calibrate_and_lock_monthly_benchmarks,
    call_openjarvis_coach,
    check_and_evolve_habits,
    check_watched_site,
    exchange_ms_graph_oauth_code,
    generate_habit_advice,
    generate_habit_levelup_suggestion,
    generate_health_insight,
    generate_lapse_solution,
    generate_monthly_review,
    generate_smart_day_plan,
    generate_workout_progression_advice,
    get_openjarvis_status,
    polish_email_with_openjarvis,
    process_email_record,
    run_email_sentinel_cycle,
    run_web_watcher_cycle,
    send_ms_graph_email,
    send_web_push_to_all,
)
from db import (
    DEFAULT_METRIC_LADDERS,
    bump_sync_version,
    compute_live_monthly_scorecard,
    consume_webauthn_challenge,
    delete_webauthn_credential,
    ensure_vapid_keys,
    format_metric_target,
    get_active_email_alerts,
    get_auto_tick_rules,
    get_chat_history,
    get_conn,
    get_exercise_progression,
    get_finance_snapshot,
    get_habit_detail,
    get_latest_companion_capture,
    get_locked_monthly_benchmark,
    get_logical_today_hkt,
    get_practice_progression,
    get_progress,
    get_schedule_range,
    get_sentinel_config_raw,
    get_sentinel_state,
    get_sync_version,
    get_today_snapshot as _raw_get_today_snapshot,
    get_watched_sites,
    get_webauthn_credential,
    infer_habit_log_category,
    infer_habit_metric_type,
    init_db,
    list_webauthn_credentials,
    save_chat_message,
    save_companion_capture,
    save_webauthn_challenge,
    save_webauthn_credential,
    search_lapse_lessons,
    set_habit_completion,
    update_webauthn_sign_count,
    wipe_all_user_data,
)

_PACE_GRADE_SCORES = {
    "A+": 12, "A": 11, "A-": 10,
    "B+": 9, "B": 8, "B-": 7,
    "C+": 6, "C": 5, "C-": 4,
    "D": 2, "F": 1,
}


def _pace_ratio_to_grade(ratio: float, has_data: bool, a_plus_cutoff: float = 1.00) -> str:
    if not has_data or ratio <= 0:
        return "F"
    if ratio >= a_plus_cutoff:
        return "A+"
    if ratio >= 0.92:
        return "A"
    if ratio >= 0.85:
        return "A-"
    if ratio >= 0.80:
        return "B+"
    if ratio >= 0.74:
        return "B"
    if ratio >= 0.68:
        return "B-"
    if ratio >= 0.60:
        return "C+"
    if ratio >= 0.50:
        return "C"
    if ratio >= 0.40:
        return "C-"
    if ratio >= 0.20:
        return "D"
    return "F"


def _apply_pace_adjusted_grading(sc: dict[str, Any] | None) -> dict[str, Any] | None:
    """Evaluate pace-to-date (actual_logged / pro_rata_target_so_far) while keeping full-month A targets & gaps."""
    if not isinstance(sc, dict):
        return sc
    cats = sc.get("categories")
    if not isinstance(cats, list) or not cats:
        return sc

    days_elapsed = max(1, int(sc.get("days_elapsed") or 1))
    days_in_month = max(1, int(sc.get("days_in_month") or 30))
    metrics = sc.get("metrics") or {}

    for cat in cats:
        key = cat.get("key")
        actual = float(cat.get("current") or 0.0)
        target_a = max(0.1, float(cat.get("target_a") or 1.0))

        if key in ("study", "gym", "nutrition"):
            pro_rata = target_a * (days_elapsed / days_in_month)
            pace_ratio = actual / max(0.001, pro_rata)
            cat["pro_rata_target"] = round(pro_rata, 2)
            cat["pace_pct"] = min(200, round(pace_ratio * 100))
            cat["grade"] = _pace_ratio_to_grade(pace_ratio, actual > 0, a_plus_cutoff=1.00)
        elif key == "habits":
            hab_m = metrics.get("habits") or {}
            has_data = int(hab_m.get("done_checks") or 0) > 0
            ratio = actual / target_a
            cat["pace_pct"] = min(200, round(ratio * 100)) if has_data else 0
            cat["grade"] = _pace_ratio_to_grade(ratio, has_data, a_plus_cutoff=1.05)
        elif key == "finance":
            fin_m = metrics.get("finance") or {}
            has_data = float(fin_m.get("month_income") or 0.0) > 0 and float(fin_m.get("month_savings") or 0.0) > 0
            ratio = actual / target_a
            cat["pace_pct"] = min(200, round(ratio * 100)) if has_data else 0
            cat["grade"] = _pace_ratio_to_grade(ratio, has_data, a_plus_cutoff=1.05)
        elif key == "wellbeing":
            wb_m = metrics.get("wellbeing") or {}
            has_data = int(wb_m.get("days_logged") or 0) > 0
            sl = float(wb_m.get("avg_sleep_hours") or 0.0)
            mo = float(wb_m.get("avg_mood") or 0.0)
            mo_a = 7.5
            try:
                prog = str(cat.get("progress_text") or "")
                if "vs" in prog and "/" in prog:
                    mo_a = max(4.0, float(prog.split("vs")[-1].split("·")[-1].split("/")[0].strip()))
            except (ValueError, IndexError):
                mo_a = 7.5
            wb_ratio = (0.55 * (sl / max(4.0, target_a)) + 0.45 * (mo / mo_a)) if has_data else 0.0
            cat["pace_pct"] = min(200, round(wb_ratio * 100)) if has_data else 0
            cat["grade"] = _pace_ratio_to_grade(wb_ratio, has_data, a_plus_cutoff=1.04)

    avg_score = sum(_PACE_GRADE_SCORES.get(c.get("grade", "F"), 1) for c in cats) / len(cats)
    sc["overall_grade"] = min(_PACE_GRADE_SCORES.items(), key=lambda kv: abs(kv[1] - avg_score))[0]
    return sc


def get_today_snapshot(date_str: str) -> dict[str, Any]:
    snap = _raw_get_today_snapshot(date_str)
    if isinstance(snap, dict) and snap.get("monthly_scorecard"):
        _apply_pace_adjusted_grading(snap["monthly_scorecard"])
    return snap


BASE_DIR = Path(__file__).resolve().parent
STATIC_DIR = BASE_DIR / "static"
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

APP_PASSWORD = os.environ.get("LIFEREBUILD_PASSWORD", "SMiLing1024")
JARVIS_TOKEN = (os.environ.get("JARVIS_TOKEN") or "").strip()
SESSION_SECRET = hashlib.sha256(f"liferebuild:{APP_PASSWORD}:gate".encode("utf-8")).digest()
COOKIE_NAME = "lr_session"


def _make_session_token() -> str:
    exp = int(time.time()) + 60 * 60 * 24 * 30
    nonce = secrets.token_hex(8)
    payload = f"{exp}.{nonce}"
    sig = hmac.new(SESSION_SECRET, payload.encode("utf-8"), hashlib.sha256).hexdigest()
    return f"{payload}.{sig}"


def _verify_session_token(token: str | None) -> bool:
    if not token:
        return False
    parts = token.split(".")
    if len(parts) != 3:
        return False
    exp_s, nonce, sig = parts
    try:
        if int(exp_s) < int(time.time()):
            return False
    except ValueError:
        return False
    expected = hmac.new(SESSION_SECRET, f"{exp_s}.{nonce}".encode("utf-8"), hashlib.sha256).hexdigest()
    return hmac.compare_digest(sig, expected)


def validate_date(date_str: str | None) -> str:
    if not date_str:
        return get_logical_today_hkt()
    if not DATE_RE.match(date_str):
        raise HTTPException(status_code=400, detail="Invalid date format; expected YYYY-MM-DD")
    try:
        date.fromisoformat(date_str)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="Invalid calendar date") from exc
    return date_str


app = FastAPI(title="LifeRebuild Jarvis OS", version="3.0.0")
app.add_middleware(GZipMiddleware, minimum_size=500)


@app.middleware("http")
async def auth_gate(request: Request, call_next):
    path = request.url.path
    public_api_paths = {
        "/api/health",
        "/api/auth/login",
        "/api/auth/logout",
        "/api/auth/me",
        "/api/auth/webauthn/status",
        "/api/auth/webauthn/login/options",
        "/api/auth/webauthn/login/verify",
        "/api/companion-text",
        "/api/integrations/ingest",
        "/api/ms-graph/oauth/callback",
        "/api/widget-summary",
    }
    if path.startswith("/api/") and path not in public_api_paths:
        token = request.cookies.get(COOKIE_NAME)
        if not token:
            auth_hdr = request.headers.get("authorization", "")
            if auth_hdr.lower().startswith("bearer "):
                token = auth_hdr[7:].strip()
        if not _verify_session_token(token):
            return JSONResponse({"detail": "Authentication required"}, status_code=401)

    response = await call_next(request)
    if (
        path.startswith("/api/")
        and not path.startswith("/api/auth/")
        and request.method in ("POST", "PUT", "PATCH", "DELETE")
        and response.status_code < 400
        and "x-sync-version" not in response.headers
    ):
        try:
            with get_conn() as conn:
                ver = bump_sync_version(conn)
            response.headers["X-Sync-Version"] = ver
        except Exception:
            pass
    return response


_sentinel_task: asyncio.Task[Any] | None = None


async def _sentinel_loop() -> None:
    last_email_poll = 0.0
    last_web_poll = 0.0
    while True:
        try:
            with get_conn() as conn:
                st = get_sentinel_state(conn)
                has_watched = bool(
                    conn.execute("SELECT 1 FROM watched_sites WHERE enabled = 1 LIMIT 1").fetchone()
                )
            now_mono = time.monotonic()
            changed = False
            if st["enabled"] and st["ms_graph_connected"] and (now_mono - last_email_poll >= 900 or last_email_poll == 0.0):
                last_email_poll = now_mono
                res = await asyncio.to_thread(run_email_sentinel_cycle)
                if isinstance(res, dict) and (res.get("alerts_created") or res.get("created")):
                    changed = True
            if has_watched and (now_mono - last_web_poll >= 7200 or last_web_poll == 0.0):
                last_web_poll = now_mono
                res = await asyncio.to_thread(run_web_watcher_cycle)
                if isinstance(res, dict) and res.get("changed"):
                    changed = True
            if changed:
                with get_conn() as conn:
                    bump_sync_version(conn)
        except Exception:
            pass
        await asyncio.sleep(60)


@app.on_event("startup")
async def _startup() -> None:
    global _sentinel_task
    init_db()
    if _sentinel_task is None or _sentinel_task.done():
        _sentinel_task = asyncio.create_task(_sentinel_loop())


# ---- Request Models ----

class TaskCreate(BaseModel):
    date: str | None = None
    title: str = Field(min_length=1, max_length=140)
    scheduled_time: str = Field(default="", max_length=16)
    duration_min: int = Field(default=30, ge=5, le=480)
    category: Literal["focus", "fitness", "nutrition", "wellness", "personal"] = "focus"
    importance: int = Field(default=5, ge=1, le=10)
    deadline_date: str = Field(default="", max_length=10)
    progress_pct: int = Field(default=0, ge=0, le=100)


class TaskUpdate(BaseModel):
    title: str | None = Field(default=None, min_length=1, max_length=140)
    scheduled_time: str | None = Field(default=None, max_length=16)
    duration_min: int | None = Field(default=None, ge=5, le=480)
    category: Literal["focus", "fitness", "nutrition", "wellness", "personal"] | None = None
    completed: bool | None = None
    importance: int | None = Field(default=None, ge=1, le=10)
    deadline_date: str | None = Field(default=None, max_length=10)
    progress_pct: int | None = Field(default=None, ge=0, le=100)


class StudyCreate(BaseModel):
    date: str | None = None
    subject: str = Field(min_length=1, max_length=100)
    duration_min: int = Field(ge=1, le=720)
    focus_rating: int = Field(default=7, ge=1, le=10)
    notes: str = Field(default="", max_length=240)


class PracticeSkillCreate(BaseModel):
    name: str = Field(min_length=1, max_length=60)
    metric_unit: str = Field(default="score", max_length=24)
    target_label: str = Field(default="", max_length=60)


class PracticeLogCreate(BaseModel):
    date: str | None = None
    skill_name: str = Field(min_length=1, max_length=60)
    duration_min: int = Field(ge=1, le=720)
    metric_value: float = Field(ge=0, le=100000)
    metric_unit: str = Field(default="score", max_length=24)
    notes: str = Field(default="", max_length=240)


class TaskReorder(BaseModel):
    date: str | None = None
    task_ids: list[int] = Field(min_length=1, max_length=200)


LOG_CATEGORY_TYPE = Literal["none", "gym", "nutrition", "sleep", "mood", "study", "practice", "finance"]


HABIT_METRIC_TYPE = Literal["manual", "steps", "study_minutes", "protein_g", "screen_time"]


class HabitCreate(BaseModel):
    title: str = Field(min_length=1, max_length=80)
    icon: str = Field(default="check", max_length=24)
    color: Literal["sage", "teal", "amber", "slate", "blue", "rose"] = "sage"
    target_label: str = Field(default="Daily", max_length=32)
    routine_period: Literal["morning", "afternoon", "evening"] = "morning"
    recurrence: str = Field(default="daily", max_length=40)
    scheduled_time: str = Field(default="", max_length=16)
    bare_minimum: str = Field(default="", max_length=120)
    difficulty_tier: int = Field(default=1, ge=1, le=5)
    difficulty_tiers: list[str] = Field(default_factory=list, max_length=5)
    log_category: LOG_CATEGORY_TYPE | None = None
    metric_type: HABIT_METRIC_TYPE | None = None
    dummy_target: float = Field(default=0, ge=0, le=500000)
    tier1_target: float = Field(default=0, ge=0, le=500000)
    tier2_target: float = Field(default=0, ge=0, le=500000)
    tier3_target: float = Field(default=0, ge=0, le=500000)


class HabitUpdate(BaseModel):
    title: str | None = Field(default=None, min_length=1, max_length=80)
    target_label: str | None = Field(default=None, max_length=32)
    routine_period: Literal["morning", "afternoon", "evening"] | None = None
    recurrence: str | None = Field(default=None, max_length=40)
    scheduled_time: str | None = Field(default=None, max_length=16)
    bare_minimum: str | None = Field(default=None, max_length=120)
    difficulty_tier: int | None = Field(default=None, ge=1, le=5)
    difficulty_tiers: list[str] | None = Field(default=None, max_length=5)
    log_category: LOG_CATEGORY_TYPE | None = None
    metric_type: HABIT_METRIC_TYPE | None = None
    dummy_target: float | None = Field(default=None, ge=0, le=500000)
    tier1_target: float | None = Field(default=None, ge=0, le=500000)
    tier2_target: float | None = Field(default=None, ge=0, le=500000)
    tier3_target: float | None = Field(default=None, ge=0, le=500000)
    evolution_notice: str | None = Field(default=None, max_length=300)


class HabitToggle(BaseModel):
    date: str | None = None
    completed: bool | None = None
    mode: Literal["full", "bare_minimum"] | None = None
    tier_achieved: int | None = Field(default=None, ge=0, le=3)


class RoutineComplete(BaseModel):
    date: str | None = None
    period: Literal["morning", "afternoon", "evening"]
    completed: bool = True
    mode: Literal["full", "bare_minimum"] | None = None


class LowEnergyUpdate(BaseModel):
    enabled: bool
    date: str | None = None


class RestModeUpdate(BaseModel):
    active: bool
    days: int = Field(default=3, ge=1, le=30)
    strategy: Literal["freeze", "gradual_reset"] = "freeze"
    date: str | None = None


class WorkoutCreate(BaseModel):
    date: str | None = None
    exercise: str = Field(min_length=1, max_length=80)
    sets: int = Field(ge=1, le=50)
    reps: int = Field(ge=1, le=500)
    weight_kg: float = Field(ge=0, le=1000)
    notes: str = Field(default="", max_length=160)


class TemplateExerciseItem(BaseModel):
    exercise: str = Field(min_length=1, max_length=80)
    sets: int = Field(ge=1, le=50)
    reps: int = Field(ge=1, le=500)
    weight_kg: float = Field(ge=0, le=1000)
    notes: str = Field(default="", max_length=160)


class TemplateApply(BaseModel):
    date: str | None = None
    exercises: list[TemplateExerciseItem] | None = None


class TemplateUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=80)
    exercises: list[TemplateExerciseItem] = Field(min_length=1, max_length=40)


class BulkWorkoutCreate(BaseModel):
    date: str | None = None
    split_name: str = Field(default="", max_length=80)
    exercises: list[TemplateExerciseItem] = Field(min_length=1, max_length=40)


class NutritionCreate(BaseModel):
    date: str | None = None
    name: str = Field(min_length=1, max_length=80)
    meal: Literal["breakfast", "lunch", "dinner", "snack"] = "snack"
    calories: int = Field(ge=0, le=8000)
    protein_g: float = Field(default=0, ge=0, le=500)
    carbs_g: float = Field(default=0, ge=0, le=1000)
    fat_g: float = Field(default=0, ge=0, le=500)


class WaterCreate(BaseModel):
    date: str | None = None
    amount_ml: int = Field(ge=10, le=10000)


class CheckinUpdate(BaseModel):
    date: str | None = None
    mood: int = Field(ge=1, le=10)
    energy: int = Field(ge=1, le=10)
    sleep_hours: float = Field(ge=0, le=16)
    sleep_quality: int = Field(ge=1, le=10)
    journal: str = Field(default="", max_length=2000)


class GoalCreate(BaseModel):
    title: str = Field(min_length=1, max_length=120)
    category: Literal["fitness", "wellness", "learning", "career", "personal"] = "personal"
    timeframe: Literal["weekly", "monthly", "quarterly", "annual"] = "monthly"
    due_date: str = Field(default="", max_length=10)
    notes: str = Field(default="", max_length=500)
    steps: list[str] = Field(default_factory=list, max_length=20)


class GoalStepCreate(BaseModel):
    title: str = Field(min_length=1, max_length=140)


class GoalStepUpdate(BaseModel):
    completed: bool | None = None
    title: str | None = Field(default=None, min_length=1, max_length=140)


class GoalsSettingsUpdate(BaseModel):
    calorie_goal: int | None = Field(default=None, ge=800, le=8000)
    protein_goal: int | None = Field(default=None, ge=20, le=500)
    carbs_goal: int | None = Field(default=None, ge=20, le=1000)
    fat_goal: int | None = Field(default=None, ge=10, le=400)
    water_goal_ml: int | None = Field(default=None, ge=500, le=10000)
    workout_goal_volume: int | None = Field(default=None, ge=500, le=50000)


class ChatRequest(BaseModel):
    date: str | None = None
    message: str = Field(default="", max_length=12000)
    room: Literal["coach", "reader", "planner"] = "coach"
    image_data: str = Field(default="", max_length=2500000)


class LoginRequest(BaseModel):
    password: str = Field(min_length=1, max_length=200)


class SmartPlanRequest(BaseModel):
    date: str | None = None
    apply_schedule: bool = True


class HealthInsightRequest(BaseModel):
    date: str | None = None


class AnalyzePageRequest(BaseModel):
    date: str | None = None
    url: str = Field(default="", max_length=1000)
    text: str = Field(default="", max_length=20000)
    question: str = Field(default="", max_length=500)


# ---- Auth Routes ----

@app.get("/api/auth/me")
def auth_me(request: Request) -> dict[str, Any]:
    token = request.cookies.get(COOKIE_NAME)
    if not token:
        auth_hdr = request.headers.get("authorization", "")
        if auth_hdr.lower().startswith("bearer "):
            token = auth_hdr[7:].strip()
    return {"authenticated": _verify_session_token(token)}


def _issue_session_response(payload: dict[str, Any] | None = None) -> JSONResponse:
    token = _make_session_token()
    body = {"ok": True, "authenticated": True, "token": token}
    if payload:
        body.update(payload)
    resp = JSONResponse(body)
    resp.set_cookie(
        key=COOKIE_NAME,
        value=token,
        httponly=True,
        samesite="lax",
        path="/",
    )
    return resp


@app.post("/api/auth/login")
def auth_login(payload: LoginRequest) -> JSONResponse:
    if not hmac.compare_digest(payload.password.strip().encode("utf-8"), APP_PASSWORD.encode("utf-8")):
        raise HTTPException(status_code=401, detail="密碼錯誤，請再試一次")
    return _issue_session_response()


@app.post("/api/auth/logout")
def auth_logout() -> JSONResponse:
    resp = JSONResponse({"ok": True, "authenticated": False})
    resp.delete_cookie(COOKIE_NAME, path="/")
    return resp


# ---- WebAuthn / Passkey Biometric Lock (Face ID / Touch ID) ----

def _b64u_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _b64u_decode(val: str) -> bytes:
    s = (val or "").strip()
    pad = "=" * ((4 - len(s) % 4) % 4)
    return base64.urlsafe_b64decode(s + pad)


def _get_webauthn_rp_id(request: Request) -> str:
    raw_host = (request.headers.get("x-forwarded-host") or request.headers.get("host") or "localhost").split(",")[0].strip()
    if "://" in raw_host:
        raw_host = raw_host.split("://", 1)[1]
    raw_host = raw_host.split("/", 1)[0]
    return raw_host.split(":")[0].strip().lower() or "localhost"


def _make_webauthn_challenge(conn: Any, kind: str, rp_id: str) -> tuple[str, str]:
    challenge_b64 = _b64u_encode(secrets.token_bytes(32))
    challenge_token = secrets.token_urlsafe(32)
    expires_at = int(time.time()) + 300
    save_webauthn_challenge(conn, challenge_token, kind, rp_id, challenge_b64, expires_at)
    return challenge_b64, challenge_token


def _verify_webauthn_challenge(conn: Any, token: str, expected_kind: str) -> tuple[str, str]:
    rec = consume_webauthn_challenge(conn, token, expected_kind)
    if rec is None:
        raise HTTPException(status_code=400, detail="Invalid biometric challenge token")
    err = rec.get("_error")
    if err == "mismatch":
        raise HTTPException(status_code=400, detail="Challenge type mismatch")
    if err == "expired":
        raise HTTPException(status_code=401, detail="Biometric challenge expired; tap again")
    return str(rec["rp_id"]), str(rec["challenge_b64"])


def _cbor_decode(data: bytes, offset: int = 0) -> tuple[Any, int]:
    """Minimal RFC 8949 CBOR decoder for WebAuthn attestationObject & COSE public keys."""
    if offset >= len(data):
        raise ValueError("Unexpected end of CBOR")
    initial = data[offset]
    offset += 1
    major = initial >> 5
    addl = initial & 0x1F

    def _read_len(a: int, off: int) -> tuple[int, int]:
        if a < 24:
            return a, off
        if a == 24:
            return data[off], off + 1
        if a == 25:
            return int.from_bytes(data[off : off + 2], "big"), off + 2
        if a == 26:
            return int.from_bytes(data[off : off + 4], "big"), off + 4
        if a == 27:
            return int.from_bytes(data[off : off + 8], "big"), off + 8
        raise ValueError("Unsupported CBOR length")

    if major == 0:
        val, offset = _read_len(addl, offset)
        return val, offset
    if major == 1:
        val, offset = _read_len(addl, offset)
        return -1 - val, offset
    if major == 2:
        ln, offset = _read_len(addl, offset)
        return data[offset : offset + ln], offset + ln
    if major == 3:
        ln, offset = _read_len(addl, offset)
        return data[offset : offset + ln].decode("utf-8", errors="replace"), offset + ln
    if major == 4:
        ln, offset = _read_len(addl, offset)
        arr = []
        for _ in range(ln):
            item, offset = _cbor_decode(data, offset)
            arr.append(item)
        return arr, offset
    if major == 5:
        ln, offset = _read_len(addl, offset)
        mp: dict[Any, Any] = {}
        for _ in range(ln):
            k, offset = _cbor_decode(data, offset)
            v, offset = _cbor_decode(data, offset)
            mp[k] = v
        return mp, offset
    if major == 6:
        _, offset = _read_len(addl, offset)
        return _cbor_decode(data, offset)
    if major == 7:
        if addl == 20:
            return False, offset
        if addl == 21:
            return True, offset
        if addl in (22, 23):
            return None, offset
    raise ValueError(f"Unsupported CBOR major type {major}")


def _cose_to_pem(cose: dict[Any, Any]) -> tuple[str, int]:
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ec, rsa

    kty = cose.get(1)
    alg = int(cose.get(3) or -7)
    if kty == 2:  # EC2
        crv = cose.get(-1)
        x = int.from_bytes(cose[-2], "big")
        y = int.from_bytes(cose[-3], "big")
        curve_map = {1: ec.SECP256R1(), 2: ec.SECP384R1(), 3: ec.SECP521R1()}
        curve = curve_map.get(crv)
        if curve is None:
            raise ValueError(f"Unsupported EC curve {crv}")
        pub = ec.EllipticCurvePublicNumbers(x, y, curve).public_key()
        pem = pub.public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo).decode("ascii")
        return pem, alg
    if kty == 3:  # RSA
        n = int.from_bytes(cose[-1], "big")
        e = int.from_bytes(cose[-2], "big")
        pub = rsa.RSAPublicNumbers(e, n).public_key()
        pem = pub.public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo).decode("ascii")
        return pem, alg
    raise ValueError(f"Unsupported COSE key type {kty}")


def _verify_client_data(client_data_b64: str, expected_type: str, expected_challenge_b64: str, rp_id: str) -> bytes:
    raw = _b64u_decode(client_data_b64)
    cd = json.loads(raw.decode("utf-8"))
    if cd.get("type") != expected_type:
        raise HTTPException(status_code=400, detail="WebAuthn type mismatch")
    if not hmac.compare_digest(str(cd.get("challenge") or ""), expected_challenge_b64):
        raise HTTPException(status_code=401, detail="WebAuthn challenge mismatch")
    origin_host = (urllib.parse.urlparse(str(cd.get("origin") or "")).hostname or "").lower()
    if origin_host != rp_id:
        raise HTTPException(status_code=401, detail=f"WebAuthn origin host mismatch ({origin_host} != {rp_id})")
    return raw


class WebAuthnRegVerifyRequest(BaseModel):
    challenge_token: str = Field(min_length=10, max_length=600)
    credential_id: str = Field(min_length=4, max_length=512)
    client_data_json: str = Field(min_length=10, max_length=4000)
    attestation_object: str = Field(default="", max_length=16000)
    public_key_spki: str = Field(default="", max_length=4000)
    alg: int = -7
    device_label: str = Field(default="iPhone / iPad Passkey", max_length=80)


class WebAuthnAuthVerifyRequest(BaseModel):
    challenge_token: str = Field(min_length=10, max_length=600)
    credential_id: str = Field(min_length=4, max_length=512)
    authenticator_data: str = Field(min_length=10, max_length=4000)
    client_data_json: str = Field(min_length=10, max_length=4000)
    signature: str = Field(min_length=10, max_length=4000)


@app.get("/api/auth/webauthn/status")
def webauthn_status() -> dict[str, Any]:
    with get_conn() as conn:
        creds = list_webauthn_credentials(conn)
    return {"has_passkey": len(creds) > 0, "count": len(creds)}


@app.get("/api/auth/webauthn/credentials")
def webauthn_list_credentials() -> dict[str, Any]:
    with get_conn() as conn:
        creds = list_webauthn_credentials(conn)
    return {"credentials": creds}


@app.delete("/api/auth/webauthn/credentials/{cred_id}")
def webauthn_remove_credential(cred_id: int) -> dict[str, Any]:
    with get_conn() as conn:
        delete_webauthn_credential(conn, cred_id)
        creds = list_webauthn_credentials(conn)
    return {"ok": True, "credentials": creds}


@app.post("/api/auth/webauthn/register/options")
def webauthn_register_options(request: Request) -> dict[str, Any]:
    rp_id = _get_webauthn_rp_id(request)
    with get_conn() as conn:
        existing = list_webauthn_credentials(conn)
        challenge_b64, challenge_token = _make_webauthn_challenge(conn, "reg", rp_id)
    return {
        "challenge_token": challenge_token,
        "publicKey": {
            "challenge": challenge_b64,
            "rp": {"name": "Jarvis Life OS", "id": rp_id},
            "user": {
                "id": _b64u_encode(b"jarvis-owner-primary"),
                "name": "jarvis-owner",
                "displayName": "Jarvis Owner",
            },
            "pubKeyCredParams": [
                {"type": "public-key", "alg": -7},
                {"type": "public-key", "alg": -257},
            ],
            "timeout": 60000,
            "attestation": "none",
            "authenticatorSelection": {
                "authenticatorAttachment": "platform",
                "residentKey": "preferred",
                "userVerification": "preferred",
            },
            "excludeCredentials": [
                {"type": "public-key", "id": c["credential_id"]} for c in existing
            ],
        },
    }


@app.post("/api/auth/webauthn/register/verify")
def webauthn_register_verify(payload: WebAuthnRegVerifyRequest) -> dict[str, Any]:
    from cryptography.hazmat.primitives import serialization

    with get_conn() as conn:
        rp_id, expected_chal = _verify_webauthn_challenge(conn, payload.challenge_token, "reg")
    _verify_client_data(payload.client_data_json, "webauthn.create", expected_chal, rp_id)

    pem_str = ""
    alg = int(payload.alg or -7)
    sign_count = 0
    cred_id_final = payload.credential_id.strip()

    if payload.attestation_object.strip():
        att_obj, _ = _cbor_decode(_b64u_decode(payload.attestation_object))
        auth_data = att_obj.get("authData") if isinstance(att_obj, dict) else None
        if not isinstance(auth_data, (bytes, bytearray)) or len(auth_data) < 55:
            raise HTTPException(status_code=400, detail="Invalid authenticator authData")
        if not hmac.compare_digest(bytes(auth_data[:32]), hashlib.sha256(rp_id.encode("utf-8")).digest()):
            raise HTTPException(status_code=401, detail="RP ID hash mismatch")
        flags = auth_data[32]
        if not (flags & 0x01):
            raise HTTPException(status_code=401, detail="User presence check failed")
        sign_count = int.from_bytes(auth_data[33:37], "big")
        if flags & 0x40:
            cred_len = int.from_bytes(auth_data[53:55], "big")
            raw_cid = bytes(auth_data[55 : 55 + cred_len])
            if raw_cid:
                cred_id_final = _b64u_encode(raw_cid)
            cose_bytes = bytes(auth_data[55 + cred_len :])
            if cose_bytes and not payload.public_key_spki.strip():
                cose_map, _ = _cbor_decode(cose_bytes)
                pem_str, alg = _cose_to_pem(cose_map)

    if payload.public_key_spki.strip() and not pem_str:
        pub = serialization.load_der_public_key(_b64u_decode(payload.public_key_spki))
        pem_str = pub.public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo).decode("ascii")

    if not pem_str:
        raise HTTPException(status_code=400, detail="Could not extract WebAuthn public key")

    with get_conn() as conn:
        saved = save_webauthn_credential(
            conn,
            credential_id=cred_id_final,
            public_key_pem=pem_str,
            alg=alg,
            sign_count=sign_count,
            device_label=payload.device_label,
        )
        creds = list_webauthn_credentials(conn)
    return {"ok": True, "credential": saved, "credentials": creds}


@app.post("/api/auth/webauthn/login/options")
def webauthn_login_options(request: Request) -> dict[str, Any]:
    rp_id = _get_webauthn_rp_id(request)
    with get_conn() as conn:
        creds = list_webauthn_credentials(conn)
        if not creds:
            raise HTTPException(status_code=404, detail="No Face ID / Passkey registered on this server yet")
        challenge_b64, challenge_token = _make_webauthn_challenge(conn, "auth", rp_id)
    return {
        "challenge_token": challenge_token,
        "publicKey": {
            "challenge": challenge_b64,
            "rpId": rp_id,
            "timeout": 60000,
            "userVerification": "preferred",
            "allowCredentials": [
                {"type": "public-key", "id": c["credential_id"]} for c in creds
            ],
        },
    }


@app.post("/api/auth/webauthn/login/verify")
def webauthn_login_verify(payload: WebAuthnAuthVerifyRequest) -> JSONResponse:
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec, padding, rsa

    with get_conn() as conn:
        rp_id, expected_chal = _verify_webauthn_challenge(conn, payload.challenge_token, "auth")
    client_data_raw = _verify_client_data(payload.client_data_json, "webauthn.get", expected_chal, rp_id)

    with get_conn() as conn:
        cred = get_webauthn_credential(conn, payload.credential_id.strip())
    if cred is None:
        raise HTTPException(status_code=401, detail="Passkey not recognized — please unlock with Master Password")

    auth_data = _b64u_decode(payload.authenticator_data)
    if len(auth_data) < 37:
        raise HTTPException(status_code=400, detail="Malformed authenticatorData")
    if not hmac.compare_digest(auth_data[:32], hashlib.sha256(rp_id.encode("utf-8")).digest()):
        raise HTTPException(status_code=401, detail="RP ID mismatch")
    if not (auth_data[32] & 0x01):
        raise HTTPException(status_code=401, detail="User presence required")

    signed_bytes = auth_data + hashlib.sha256(client_data_raw).digest()
    sig_bytes = _b64u_decode(payload.signature)
    pub = serialization.load_pem_public_key(cred["public_key_pem"].encode("ascii"))

    try:
        if isinstance(pub, ec.EllipticCurvePublicKey):
            pub.verify(sig_bytes, signed_bytes, ec.ECDSA(hashes.SHA256()))
        elif isinstance(pub, rsa.RSAPublicKey):
            pub.verify(sig_bytes, signed_bytes, padding.PKCS1v15(), hashes.SHA256())
        else:
            raise HTTPException(status_code=400, detail="Unsupported key type")
    except InvalidSignature as exc:
        raise HTTPException(status_code=401, detail="Biometric signature verification failed") from exc

    new_cnt = int.from_bytes(auth_data[33:37], "big")
    with get_conn() as conn:
        update_webauthn_sign_count(conn, cred["credential_id"], new_cnt)
    return _issue_session_response({"method": "webauthn"})


# ---- Core Routes ----

@app.get("/health")
def health_ping() -> dict[str, str]:
    return {"status": "ok"}


@app.get("/api/health")
def health() -> dict[str, Any]:
    return {"ok": True, "openjarvis": get_openjarvis_status()}


@app.get("/api/sync-version")
def sync_version() -> dict[str, str]:
    with get_conn() as conn:
        ver = get_sync_version(conn)
    return {"version": ver}


@app.post("/api/admin/wipe-data")
def admin_wipe_data(date_param: str | None = Query(default=None, alias="date")) -> dict[str, Any]:
    ds = validate_date(date_param)
    with get_conn() as conn:
        ver = wipe_all_user_data(conn)
    return {"ok": True, "version": ver, "today": get_today_snapshot(ds)}


# ---- Proactive Jarvis Assistant Routes ----

@app.post("/api/smart-plan")
async def smart_plan(payload: SmartPlanRequest) -> dict[str, Any]:
    ds = validate_date(payload.date)
    try:
        plan = await asyncio.to_thread(generate_smart_day_plan, ds, payload.apply_schedule)
    except RuntimeError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    return {"ok": True, "plan": plan, "today": get_today_snapshot(ds)}


@app.post("/api/health-insight")
async def health_insight(payload: HealthInsightRequest) -> dict[str, Any]:
    ds = validate_date(payload.date)
    try:
        insight = await asyncio.to_thread(generate_health_insight, ds)
    except RuntimeError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    return {"ok": True, "insight": insight, "today": get_today_snapshot(ds)}


@app.post("/api/analyze-page")
async def analyze_page(payload: AnalyzePageRequest) -> dict[str, Any]:
    ds = validate_date(payload.date)
    try:
        result = await asyncio.to_thread(
            analyze_reading_page, ds, payload.url, payload.text, payload.question
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=f"無法分析內容: {exc}") from exc
    return {"ok": True, "analysis": result, "today": get_today_snapshot(ds)}


@app.delete("/api/reading-notes/{note_id}")
def delete_reading_note(
    note_id: int,
    response: Response,
    date_param: str | None = Query(default=None, alias="date"),
    lite: bool = Query(default=False),
) -> dict[str, Any]:
    ds = validate_date(date_param)
    with get_conn() as conn:
        conn.execute("DELETE FROM reading_notes WHERE id = ?", (note_id,))
        ver = bump_sync_version(conn)
    response.headers["X-Sync-Version"] = ver
    if lite:
        return {"ok": True, "id": note_id, "version": ver}
    return get_today_snapshot(ds)


@app.get("/api/today")
def today_view(date_param: str | None = Query(default=None, alias="date")) -> dict[str, Any]:
    ds = validate_date(date_param)
    return get_today_snapshot(ds)


@app.get("/api/schedule")
def schedule_view(
    start: str = Query(...),
    end: str = Query(...),
) -> dict[str, Any]:
    s = validate_date(start)
    e = validate_date(end)
    return get_schedule_range(s, e)


@app.get("/api/progress")
def progress_view(
    range_key: Literal["7d", "30d"] = Query(default="7d", alias="range"),
    end_date: str | None = Query(default=None),
) -> dict[str, Any]:
    ds = validate_date(end_date)
    return get_progress(range_key, ds)


@app.patch("/api/goals")
def update_goals_settings(payload: GoalsSettingsUpdate, response: Response) -> dict[str, Any]:
    updates = payload.model_dump(exclude_none=True)
    if not updates:
        raise HTTPException(status_code=400, detail="No goal fields provided")
    with get_conn() as conn:
        for k, v in updates.items():
            conn.execute(
                "INSERT INTO settings (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (k, str(int(v))),
            )
        ver = bump_sync_version(conn)
    response.headers["X-Sync-Version"] = ver
    return {"ok": True, "updated": updates, "version": ver}


# ---- Tasks & Reordering ----

@app.post("/api/tasks")
def create_task(payload: TaskCreate, response: Response, lite: bool = Query(default=False)) -> dict[str, Any]:
    ds = validate_date(payload.date)
    dl = validate_date(payload.deadline_date) if payload.deadline_date.strip() else ""
    prog = 100 if payload.progress_pct >= 100 else payload.progress_pct
    done = 1 if prog >= 100 else 0
    with get_conn() as conn:
        max_order = conn.execute("SELECT COALESCE(MAX(sort_order), 0) FROM tasks WHERE date = ?", (ds,)).fetchone()[0]
        cur = conn.execute(
            """
            INSERT INTO tasks (date, title, scheduled_time, duration_min, category, importance, deadline_date, progress_pct, sort_order, completed)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (ds, payload.title.strip(), payload.scheduled_time.strip(), payload.duration_min, payload.category, payload.importance, dl, prog, max_order + 1, done),
        )
        new_id = int(cur.lastrowid) if cur.lastrowid else 0
        ver = bump_sync_version(conn)
    response.headers["X-Sync-Version"] = ver
    if lite:
        return {"ok": True, "id": new_id, "version": ver}
    return get_today_snapshot(ds)


@app.post("/api/tasks/reorder")
def reorder_tasks(payload: TaskReorder, response: Response) -> dict[str, Any]:
    ds = validate_date(payload.date)
    with get_conn() as conn:
        for idx, tid in enumerate(payload.task_ids, start=1):
            conn.execute("UPDATE tasks SET sort_order = ? WHERE id = ? AND date = ?", (idx, int(tid), ds))
        ver = bump_sync_version(conn)
    response.headers["X-Sync-Version"] = ver
    return get_today_snapshot(ds)


@app.patch("/api/tasks/{task_id}")
def update_task(
    task_id: int,
    payload: TaskUpdate,
    response: Response,
    date_param: str | None = Query(default=None, alias="date"),
    lite: bool = Query(default=False),
) -> dict[str, Any]:
    with get_conn() as conn:
        row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="Task not found")
        fields: list[str] = []
        values: list[Any] = []
        if payload.title is not None:
            fields.append("title = ?")
            values.append(payload.title.strip())
        if payload.scheduled_time is not None:
            fields.append("scheduled_time = ?")
            values.append(payload.scheduled_time.strip())
        if payload.duration_min is not None:
            fields.append("duration_min = ?")
            values.append(int(payload.duration_min))
        if payload.category is not None:
            fields.append("category = ?")
            values.append(payload.category)
        if payload.importance is not None:
            fields.append("importance = ?")
            values.append(int(payload.importance))
        if payload.deadline_date is not None:
            dl = validate_date(payload.deadline_date) if payload.deadline_date.strip() else ""
            fields.append("deadline_date = ?")
            values.append(dl)
        if payload.progress_pct is not None:
            prog = max(0, min(100, int(payload.progress_pct)))
            fields.append("progress_pct = ?")
            values.append(prog)
            if payload.completed is None:
                fields.append("completed = ?")
                values.append(1 if prog >= 100 else 0)
        if payload.completed is not None:
            fields.append("completed = ?")
            values.append(1 if payload.completed else 0)
            if payload.progress_pct is None and payload.completed:
                fields.append("progress_pct = ?")
                values.append(100)
        if fields:
            values.append(task_id)
            conn.execute(f"UPDATE tasks SET {', '.join(fields)} WHERE id = ?", values)
        ver = bump_sync_version(conn)
        ds = validate_date(date_param) if date_param else row["date"]
    response.headers["X-Sync-Version"] = ver
    if lite:
        return {"ok": True, "id": task_id, "version": ver}
    return get_today_snapshot(ds)


@app.delete("/api/tasks/{task_id}")
def delete_task(
    task_id: int,
    response: Response,
    date_param: str | None = Query(default=None, alias="date"),
    lite: bool = Query(default=False),
) -> dict[str, Any]:
    with get_conn() as conn:
        row = conn.execute("SELECT date FROM tasks WHERE id = ?", (task_id,)).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="Task not found")
        conn.execute("DELETE FROM tasks WHERE id = ?", (task_id,))
        ver = bump_sync_version(conn)
        ds = validate_date(date_param) if date_param else row["date"]
    response.headers["X-Sync-Version"] = ver
    if lite:
        return {"ok": True, "id": task_id, "version": ver}
    return get_today_snapshot(ds)


# ---- Routines & Habits ----

def _normalize_recurrence(value: str | None) -> str:
    if not value:
        return "daily"
    raw = value.strip().lower()
    if raw in ("daily", "everyday", "all"):
        return "daily"
    valid = {"mon", "tue", "wed", "thu", "fri", "sat", "sun"}
    days = [d.strip()[:3] for d in raw.split(",") if d.strip()[:3] in valid]
    seen: list[str] = []
    for d in days:
        if d not in seen:
            seen.append(d)
    return ",".join(seen) if seen else "daily"


@app.put("/api/settings/low-energy")
def update_low_energy(
    payload: LowEnergyUpdate,
    response: Response,
    lite: bool = Query(default=False),
) -> dict[str, Any]:
    ds = validate_date(payload.date)
    with get_conn() as conn:
        conn.execute(
            "INSERT INTO settings (key, value) VALUES ('low_energy_mode', ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            ("1" if payload.enabled else "0",),
        )
        ver = bump_sync_version(conn)
    response.headers["X-Sync-Version"] = ver
    if lite:
        return {"ok": True, "enabled": payload.enabled, "version": ver}
    return get_today_snapshot(ds)


@app.put("/api/settings/rest-mode")
def update_rest_mode(
    payload: RestModeUpdate,
    response: Response,
    lite: bool = Query(default=False),
) -> dict[str, Any]:
    ds = validate_date(payload.date)
    with get_conn() as conn:
        if payload.active:
            end_ds = (date.fromisoformat(ds) + timedelta(days=payload.days - 1)).isoformat()
            pairs = (
                ("rest_mode_active", "1"),
                ("rest_mode_strategy", payload.strategy),
                ("rest_mode_start", ds),
                ("rest_mode_end", end_ds),
                ("rest_mode_days", str(payload.days)),
                ("rest_gradual_applied", ""),
            )
        else:
            pairs = (
                ("rest_mode_active", "0"),
                ("rest_mode_strategy", payload.strategy),
            )
            if payload.strategy == "gradual_reset":
                conn.execute("UPDATE habits SET difficulty_tier = 1 WHERE active = 1")
                conn.execute(
                    "INSERT INTO settings (key, value) VALUES ('low_energy_mode', '1') ON CONFLICT(key) DO UPDATE SET value = '1'"
                )
        for k, v in pairs:
            conn.execute(
                "INSERT INTO settings (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (k, v),
            )
        ver = bump_sync_version(conn)
    response.headers["X-Sync-Version"] = ver
    if lite:
        return {"ok": True, "active": payload.active, "version": ver}
    return get_today_snapshot(ds)


@app.post("/api/habits")
def create_habit(
    payload: HabitCreate,
    response: Response,
    date_param: str | None = Query(default=None, alias="date"),
    lite: bool = Query(default=False),
) -> dict[str, Any]:
    ds = validate_date(date_param)
    rec = _normalize_recurrence(payload.recurrence)
    mtype = payload.metric_type if payload.metric_type is not None else infer_habit_metric_type(payload.title)
    d_t = round(float(payload.dummy_target or 0.0), 1)
    t1_t = round(float(payload.tier1_target or 0.0), 1)
    t2_t = round(float(payload.tier2_target or 0.0), 1)
    t3_t = round(float(payload.tier3_target or 0.0), 1)
    if mtype in DEFAULT_METRIC_LADDERS and not any(v > 0 for v in (d_t, t1_t, t2_t, t3_t)):
        d_t, t1_t, t2_t, t3_t = DEFAULT_METRIC_LADDERS[mtype]
    tiers = [t.strip()[:80] for t in payload.difficulty_tiers if t.strip()][:5]
    if not tiers and any(v > 0 for v in (t1_t, t2_t, t3_t)):
        tiers = [x for x in (format_metric_target(t1_t, mtype), format_metric_target(t2_t, mtype), format_metric_target(t3_t, mtype)) if x]
    bare_min = payload.bare_minimum.strip()
    if not bare_min and d_t > 0:
        bare_min = format_metric_target(d_t, mtype)
    tier_num = min(payload.difficulty_tier, len(tiers)) if tiers else payload.difficulty_tier
    log_cat = payload.log_category if payload.log_category is not None else infer_habit_log_category(payload.title)
    with get_conn() as conn:
        max_order = conn.execute("SELECT COALESCE(MAX(sort_order), 0) FROM habits").fetchone()[0]
        cur = conn.execute(
            """
            INSERT INTO habits (
                title, icon, color, target_label, routine_period, recurrence, scheduled_time,
                bare_minimum, difficulty_tier, difficulty_tiers_json, log_category,
                metric_type, dummy_target, tier1_target, tier2_target, tier3_target, sort_order
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                payload.title.strip(),
                payload.icon.strip(),
                payload.color,
                payload.target_label.strip(),
                payload.routine_period,
                rec,
                payload.scheduled_time.strip(),
                bare_min,
                tier_num,
                json.dumps(tiers, ensure_ascii=False),
                log_cat,
                mtype,
                d_t,
                t1_t,
                t2_t,
                t3_t,
                max_order + 1,
            ),
        )
        new_id = int(cur.lastrowid) if cur.lastrowid else 0
        ver = bump_sync_version(conn)
    response.headers["X-Sync-Version"] = ver
    if lite:
        return {"ok": True, "id": new_id, "log_category": log_cat, "metric_type": mtype, "version": ver}
    return get_today_snapshot(ds)


@app.patch("/api/habits/{habit_id}")
def update_habit(
    habit_id: int,
    payload: HabitUpdate,
    response: Response,
    date_param: str | None = Query(default=None, alias="date"),
    lite: bool = Query(default=False),
) -> dict[str, Any]:
    ds = validate_date(date_param)
    with get_conn() as conn:
        row = conn.execute("SELECT * FROM habits WHERE id = ? AND active = 1", (habit_id,)).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="Habit not found")
        title = payload.title.strip() if payload.title is not None else row["title"]
        target_label = payload.target_label.strip() if payload.target_label is not None else row["target_label"]
        routine_period = payload.routine_period if payload.routine_period is not None else row["routine_period"]
        recurrence = _normalize_recurrence(payload.recurrence) if payload.recurrence is not None else (row["recurrence"] or "daily")
        scheduled_time = payload.scheduled_time.strip() if payload.scheduled_time is not None else (row["scheduled_time"] or "")
        bare_minimum = payload.bare_minimum.strip() if payload.bare_minimum is not None else (row["bare_minimum"] or "")
        log_cat = payload.log_category if payload.log_category is not None else (row["log_category"] or "none")
        mtype = payload.metric_type if payload.metric_type is not None else (row["metric_type"] or "manual")
        d_t = round(float(payload.dummy_target), 1) if payload.dummy_target is not None else float(row["dummy_target"] or 0.0)
        t1_t = round(float(payload.tier1_target), 1) if payload.tier1_target is not None else float(row["tier1_target"] or 0.0)
        t2_t = round(float(payload.tier2_target), 1) if payload.tier2_target is not None else float(row["tier2_target"] or 0.0)
        t3_t = round(float(payload.tier3_target), 1) if payload.tier3_target is not None else float(row["tier3_target"] or 0.0)
        evo_notice = payload.evolution_notice.strip() if payload.evolution_notice is not None else str(row["evolution_notice"] or "")
        if payload.difficulty_tiers is not None:
            tiers = [t.strip()[:80] for t in payload.difficulty_tiers if t.strip()][:5]
            tiers_json = json.dumps(tiers, ensure_ascii=False)
        else:
            tiers_json = row["difficulty_tiers_json"] or "[]"
            try:
                tiers = json.loads(tiers_json)
            except json.JSONDecodeError:
                tiers = []
        tier_num = payload.difficulty_tier if payload.difficulty_tier is not None else int(row["difficulty_tier"] or 1)
        if tiers:
            tier_num = max(1, min(tier_num, len(tiers)))
        conn.execute(
            """
            UPDATE habits
            SET title = ?, target_label = ?, routine_period = ?, recurrence = ?, scheduled_time = ?, bare_minimum = ?,
                difficulty_tier = ?, difficulty_tiers_json = ?, log_category = ?,
                metric_type = ?, dummy_target = ?, tier1_target = ?, tier2_target = ?, tier3_target = ?, evolution_notice = ?
            WHERE id = ?
            """,
            (
                title, target_label, routine_period, recurrence, scheduled_time, bare_minimum,
                tier_num, tiers_json, log_cat, mtype, d_t, t1_t, t2_t, t3_t, evo_notice, habit_id,
            ),
        )
        ver = bump_sync_version(conn)
    response.headers["X-Sync-Version"] = ver
    if lite:
        return {"ok": True, "id": habit_id, "version": ver}
    return get_today_snapshot(ds)


@app.post("/api/habits/evolve-check")
async def evolve_habits_endpoint(date_param: str | None = Query(default=None, alias="date")) -> dict[str, Any]:
    ds = validate_date(date_param)
    evolved = await asyncio.to_thread(check_and_evolve_habits, ds)
    if evolved:
        with get_conn() as conn:
            bump_sync_version(conn)
    return {"ok": True, "date": ds, "evolved": evolved, "today": get_today_snapshot(ds)}


@app.post("/api/habits/routine-complete")
def complete_routine(payload: RoutineComplete, response: Response) -> dict[str, Any]:
    ds = validate_date(payload.date)
    with get_conn() as conn:
        low_row = conn.execute("SELECT value FROM settings WHERE key = 'low_energy_mode'").fetchone()
        low_on = bool(low_row and str(low_row["value"]) == "1")
        mode = payload.mode or ("bare_minimum" if low_on else "full")
        t_ach = 0 if mode == "bare_minimum" else 1
        hrows = conn.execute(
            "SELECT id FROM habits WHERE active = 1 AND routine_period = ?", (payload.period,)
        ).fetchall()
        for hr in hrows:
            set_habit_completion(conn, int(hr["id"]), ds, payload.completed, mode, tier_achieved=t_ach)
        ver = bump_sync_version(conn)
    response.headers["X-Sync-Version"] = ver
    return get_today_snapshot(ds)


@app.post("/api/habits/{habit_id}/toggle")
def toggle_habit(habit_id: int, payload: HabitToggle, response: Response, lite: bool = Query(default=False)) -> dict[str, Any]:
    ds = validate_date(payload.date)
    with get_conn() as conn:
        exists = conn.execute(
            "SELECT id, title, log_category, difficulty_tier FROM habits WHERE id = ? AND active = 1", (habit_id,)
        ).fetchone()
        if exists is None:
            raise HTTPException(status_code=404, detail="Habit not found")
        cur_row = conn.execute(
            "SELECT completed FROM habit_logs WHERE habit_id = ? AND date = ?", (habit_id, ds)
        ).fetchone()
        cur_done = bool(cur_row and cur_row["completed"])
        target = (not cur_done) if payload.completed is None else payload.completed
        t_ach = 0
        if target:
            low_row = conn.execute("SELECT value FROM settings WHERE key = 'low_energy_mode'").fetchone()
            low_on = bool(low_row and str(low_row["value"]) == "1")
            mode = payload.mode or ("bare_minimum" if low_on else "full")
            t_ach = payload.tier_achieved if payload.tier_achieved is not None else (0 if mode == "bare_minimum" else max(1, min(3, int(exists["difficulty_tier"] or 1))))
            set_habit_completion(conn, habit_id, ds, True, mode, tier_achieved=t_ach)
        else:
            set_habit_completion(conn, habit_id, ds, False)
        ver = bump_sync_version(conn)
    response.headers["X-Sync-Version"] = ver
    toggled = {
        "id": habit_id,
        "title": exists["title"],
        "completed": bool(target),
        "tier_achieved": int(t_ach) if target else 0,
        "log_category": (exists["log_category"] or "none").lower(),
    }
    if lite:
        return {"ok": True, "toggled_habit": toggled, "version": ver}
    snap = get_today_snapshot(ds)
    snap["toggled_habit"] = toggled
    return snap


@app.delete("/api/habits/{habit_id}")
def delete_habit(
    habit_id: int,
    response: Response,
    date_param: str | None = Query(default=None, alias="date"),
    lite: bool = Query(default=False),
) -> dict[str, Any]:
    ds = validate_date(date_param)
    with get_conn() as conn:
        conn.execute("DELETE FROM habits WHERE id = ?", (habit_id,))
        ver = bump_sync_version(conn)
    response.headers["X-Sync-Version"] = ver
    if lite:
        return {"ok": True, "id": habit_id, "version": ver}
    return get_today_snapshot(ds)


@app.get("/api/habits/{habit_id}/detail")
def habit_detail(habit_id: int, end_date: str | None = Query(default=None)) -> dict[str, Any]:
    ds = validate_date(end_date)
    detail = get_habit_detail(habit_id, ds, 30)
    if detail is None:
        raise HTTPException(status_code=404, detail="Habit not found")
    return detail


@app.post("/api/habits/{habit_id}/advice")
async def habit_advice(habit_id: int, end_date: str | None = Query(default=None)) -> dict[str, Any]:
    ds = validate_date(end_date)
    try:
        advice = await asyncio.to_thread(generate_habit_advice, habit_id, ds)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    return {"ok": True, **advice}


@app.post("/api/habits/{habit_id}/level-up-suggest")
async def habit_level_up_suggest(habit_id: int, end_date: str | None = Query(default=None)) -> dict[str, Any]:
    ds = validate_date(end_date)
    try:
        suggestion = await asyncio.to_thread(generate_habit_levelup_suggestion, habit_id, ds)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    return {"ok": True, **suggestion}


_CALIBRATION_LOCK = asyncio.Lock()


@app.get("/api/monthly-scorecard")
def monthly_scorecard_live(date_param: str | None = Query(default=None, alias="date")) -> dict[str, Any]:
    ds = validate_date(date_param)
    with get_conn() as conn:
        bm = get_locked_monthly_benchmark(conn, ds[:7])
        sc = compute_live_monthly_scorecard(conn, ds, benchmark=bm)
    _apply_pace_adjusted_grading(sc)
    return {"ok": True, "monthly_benchmark": bm, "monthly_scorecard": sc}


@app.post("/api/monthly-benchmarks/calibrate")
async def monthly_benchmarks_calibrate(date_param: str | None = Query(default=None, alias="date")) -> dict[str, Any]:
    ds = validate_date(date_param)
    async with _CALIBRATION_LOCK:
        bm = await asyncio.to_thread(calibrate_and_lock_monthly_benchmarks, ds)
    with get_conn() as conn:
        sc = compute_live_monthly_scorecard(conn, ds, benchmark=bm)
    _apply_pace_adjusted_grading(sc)
    return {"ok": True, "monthly_benchmark": bm, "monthly_scorecard": sc}


@app.post("/api/monthly-review")
async def monthly_review_generate(date_param: str | None = Query(default=None, alias="date")) -> dict[str, Any]:
    ds = validate_date(date_param)
    try:
        async with _CALIBRATION_LOCK:
            review = await asyncio.to_thread(generate_monthly_review, ds)
    except RuntimeError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    if isinstance(review, dict) and review.get("scorecard"):
        sc = _apply_pace_adjusted_grading(review["scorecard"])
        if sc:
            review["overall_grade"] = sc["overall_grade"]
            cmap = {c["key"]: c["grade"] for c in sc["categories"]}
            review["section_grades"] = {
                "gym": cmap.get("gym", "B"),
                "nutrition": cmap.get("nutrition", "B"),
                "habits": cmap.get("habits", "B"),
                "study_practice": cmap.get("study", "B"),
                "wellbeing": cmap.get("wellbeing", "B"),
                "finance": cmap.get("finance", "B"),
            }
    return {"ok": True, "monthly_review": review, "today": get_today_snapshot(ds)}


# ---- 14-Day Lapse Reflection & Experience Vault ----

class LapseLessonCreate(BaseModel):
    target_name: str = Field(min_length=1, max_length=120)
    target_type: str = Field(default="habit", max_length=24)
    habit_id: int | None = None
    days_lapsed: int = Field(default=14, ge=0, le=3650)
    reason: str = Field(min_length=1, max_length=1000)
    date: str | None = None


@app.get("/api/lessons")
def list_lessons(q: str = Query(default="")) -> dict[str, Any]:
    with get_conn() as conn:
        lessons = search_lapse_lessons(conn, q)
    return {"lessons": lessons}


@app.post("/api/lessons")
async def create_lesson(payload: LapseLessonCreate) -> dict[str, Any]:
    ds = validate_date(payload.date)
    lesson = await asyncio.to_thread(
        generate_lapse_solution,
        payload.target_name,
        payload.target_type,
        payload.habit_id,
        payload.days_lapsed,
        payload.reason,
        ds,
    )
    return {"ok": True, "lesson": lesson, "today": get_today_snapshot(ds)}


@app.delete("/api/lessons/{lesson_id}")
def delete_lesson(
    lesson_id: int,
    response: Response,
    date_param: str | None = Query(default=None, alias="date"),
    lite: bool = Query(default=False),
) -> dict[str, Any]:
    ds = validate_date(date_param)
    with get_conn() as conn:
        conn.execute("DELETE FROM lapse_lessons WHERE id = ?", (lesson_id,))
        ver = bump_sync_version(conn)
    response.headers["X-Sync-Version"] = ver
    if lite:
        return {"ok": True, "id": lesson_id, "version": ver}
    return {"ok": True, "today": get_today_snapshot(ds)}


# ---- Personal Finance (Income, Savings & Expenses + Custom Categories) ----

COLOR_HEX_RE = re.compile(r"^#[0-9a-fA-F]{6}$")


class FinanceCategoryCreate(BaseModel):
    name: str = Field(min_length=1, max_length=40)
    kind: Literal["expense", "income"] = "expense"
    color: str = Field(default="#7A98B3", max_length=16)


class FinanceTxCreate(BaseModel):
    date: str | None = None
    tx_type: Literal["income", "expense", "savings"] = "expense"
    category_id: int | None = None
    amount: float = Field(gt=0, le=100000000)
    note: str = Field(default="", max_length=200)


class FinanceTxUpdate(BaseModel):
    date: str | None = None
    tx_type: Literal["income", "expense", "savings"] | None = None
    category_id: int | None = None
    amount: float | None = Field(default=None, gt=0, le=100000000)
    note: str | None = Field(default=None, max_length=200)


def _resolve_fin_cat(conn: Any, tx_type: str, category_id: int | None) -> tuple[int | None, str, str]:
    if tx_type == "savings":
        return None, "Savings Transfer", "#5E8B7E"
    if category_id is not None:
        row = conn.execute(
            "SELECT id, name, color FROM finance_categories WHERE id = ?", (category_id,)
        ).fetchone()
        if row:
            return int(row["id"]), row["name"], row["color"]
    kind = "income" if tx_type == "income" else "expense"
    fallback = conn.execute(
        "SELECT id, name, color FROM finance_categories WHERE kind = ? ORDER BY is_default DESC, id ASC LIMIT 1",
        (kind,),
    ).fetchone()
    if fallback:
        return int(fallback["id"]), fallback["name"], fallback["color"]
    return None, ("Income" if tx_type == "income" else "Expense"), "#7A98B3"


@app.get("/api/finance")
def finance_get(
    date_param: str | None = Query(default=None, alias="date"),
    month: str | None = Query(default=None),
) -> dict[str, Any]:
    ds = validate_date(date_param)
    m_key = month if (month and re.match(r"^\d{4}-\d{2}$", month)) else None
    with get_conn() as conn:
        return get_finance_snapshot(conn, ds, m_key)


@app.post("/api/finance/categories")
def finance_create_category(
    payload: FinanceCategoryCreate,
    response: Response,
    date_param: str | None = Query(default=None, alias="date"),
    lite: bool = Query(default=False),
) -> dict[str, Any]:
    ds = validate_date(date_param)
    color = payload.color.strip()
    if not COLOR_HEX_RE.match(color):
        color = "#7A98B3"
    with get_conn() as conn:
        cur = conn.execute(
            "INSERT INTO finance_categories (name, kind, color, is_default) VALUES (?, ?, ?, 0)",
            (payload.name.strip(), payload.kind, color),
        )
        row = dict(conn.execute("SELECT * FROM finance_categories WHERE id = ?", (cur.lastrowid,)).fetchone())
        ver = bump_sync_version(conn)
        fin = None if lite else get_finance_snapshot(conn, ds)
    response.headers["X-Sync-Version"] = ver
    if lite:
        return {"ok": True, "category": row, "version": ver}
    return {"ok": True, "category": row, "finance": fin, "today": get_today_snapshot(ds)}


@app.delete("/api/finance/categories/{cat_id}")
def finance_delete_category(
    cat_id: int,
    response: Response,
    date_param: str | None = Query(default=None, alias="date"),
    lite: bool = Query(default=False),
) -> dict[str, Any]:
    ds = validate_date(date_param)
    with get_conn() as conn:
        conn.execute("DELETE FROM finance_categories WHERE id = ?", (cat_id,))
        ver = bump_sync_version(conn)
        fin = None if lite else get_finance_snapshot(conn, ds)
    response.headers["X-Sync-Version"] = ver
    if lite:
        return {"ok": True, "id": cat_id, "version": ver}
    return {"ok": True, "finance": fin, "today": get_today_snapshot(ds)}


@app.post("/api/finance/transactions")
def finance_create_tx(
    payload: FinanceTxCreate,
    response: Response,
    lite: bool = Query(default=False),
) -> dict[str, Any]:
    ds = validate_date(payload.date)
    with get_conn() as conn:
        cid, cname, ccolor = _resolve_fin_cat(conn, payload.tx_type, payload.category_id)
        cur = conn.execute(
            """
            INSERT INTO finance_transactions (date, tx_type, category_id, category_name, category_color, amount, note)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (ds, payload.tx_type, cid, cname, ccolor, round(float(payload.amount), 2), payload.note.strip()),
        )
        tx = dict(conn.execute("SELECT * FROM finance_transactions WHERE id = ?", (cur.lastrowid,)).fetchone())
        ver = bump_sync_version(conn)
        fin = None if lite else get_finance_snapshot(conn, ds)
    response.headers["X-Sync-Version"] = ver
    if lite:
        return {"ok": True, "transaction": tx, "version": ver}
    return {"ok": True, "transaction": tx, "finance": fin, "today": get_today_snapshot(ds)}


@app.patch("/api/finance/transactions/{tx_id}")
def finance_update_tx(
    tx_id: int,
    payload: FinanceTxUpdate,
    response: Response,
    date_param: str | None = Query(default=None, alias="date"),
    lite: bool = Query(default=False),
) -> dict[str, Any]:
    snap_ds = validate_date(date_param)
    with get_conn() as conn:
        row = conn.execute("SELECT * FROM finance_transactions WHERE id = ?", (tx_id,)).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="Transaction not found")
        tx_date = validate_date(payload.date) if payload.date is not None else row["date"]
        tx_type = payload.tx_type if payload.tx_type is not None else row["tx_type"]
        amount = round(float(payload.amount), 2) if payload.amount is not None else float(row["amount"])
        note = payload.note.strip() if payload.note is not None else (row["note"] or "")
        cat_arg = payload.category_id if payload.category_id is not None else row["category_id"]
        if payload.category_id is not None or payload.tx_type is not None:
            cid, cname, ccolor = _resolve_fin_cat(conn, tx_type, cat_arg)
        else:
            cid, cname, ccolor = row["category_id"], row["category_name"], row["category_color"]
        conn.execute(
            """
            UPDATE finance_transactions
            SET date = ?, tx_type = ?, category_id = ?, category_name = ?, category_color = ?, amount = ?, note = ?
            WHERE id = ?
            """,
            (tx_date, tx_type, cid, cname, ccolor, amount, note, tx_id),
        )
        tx = dict(conn.execute("SELECT * FROM finance_transactions WHERE id = ?", (tx_id,)).fetchone())
        ver = bump_sync_version(conn)
        fin = None if lite else get_finance_snapshot(conn, snap_ds)
    response.headers["X-Sync-Version"] = ver
    if lite:
        return {"ok": True, "transaction": tx, "version": ver}
    return {"ok": True, "transaction": tx, "finance": fin, "today": get_today_snapshot(snap_ds)}


@app.delete("/api/finance/transactions/{tx_id}")
def finance_delete_tx(
    tx_id: int,
    response: Response,
    date_param: str | None = Query(default=None, alias="date"),
    lite: bool = Query(default=False),
) -> dict[str, Any]:
    ds = validate_date(date_param)
    with get_conn() as conn:
        conn.execute("DELETE FROM finance_transactions WHERE id = ?", (tx_id,))
        ver = bump_sync_version(conn)
        fin = None if lite else get_finance_snapshot(conn, ds)
    response.headers["X-Sync-Version"] = ver
    if lite:
        return {"ok": True, "id": tx_id, "version": ver}
    return {"ok": True, "finance": fin, "today": get_today_snapshot(ds)}


# ---- Smart Email Sentinel (MS Graph 15m Poller + OpenJarvis Filter + Native Web Push) ----

class SentinelConfigUpdate(BaseModel):
    enabled: bool = False
    ms_graph_access_token: str | None = None
    ms_graph_refresh_token: str | None = None
    ms_graph_client_id: str | None = None
    ms_graph_client_secret: str | None = None
    ms_graph_tenant_id: str | None = None
    companion_token: str | None = None
    date: str | None = None


class PolishEmailRequest(BaseModel):
    context: str = Field(default="", max_length=6000)
    draft: str = Field(default="", max_length=6000)
    tone: Literal[
        "formal_academic",
        "professional",
        "professional_business",
        "semi_formal",
        "polite_semiformal",
        "casual",
        "concise_friendly",
    ] = "formal_academic"
    recipient: str = Field(default="", max_length=200)
    subject: str = Field(default="", max_length=240)
    style_profile: str = Field(default="", max_length=1200)
    sample_replies: str = Field(default="", max_length=3000)


class AssistantStyleUpdate(BaseModel):
    personal_writing_style: str = Field(default="", max_length=1200)
    personal_sample_replies: str = Field(default="", max_length=3000)
    date: str | None = None


class SendEmailRequest(BaseModel):
    to: str = Field(min_length=3, max_length=500)
    subject: str = Field(min_length=1, max_length=240)
    body: str = Field(min_length=1, max_length=20000)


class CompanionAdviseRequest(BaseModel):
    date: str | None = None
    save_to_chat: bool = True


class WatchedSiteCreate(BaseModel):
    name: str = Field(default="", max_length=140)
    url: str = Field(min_length=8, max_length=1500)
    date: str | None = None


class PushSubscriptionKeys(BaseModel):
    p256dh: str = Field(min_length=10, max_length=512)
    auth: str = Field(min_length=6, max_length=256)


class PushSubscribePayload(BaseModel):
    endpoint: str = Field(min_length=10, max_length=2000)
    keys: PushSubscriptionKeys
    date: str | None = None


class PushUnsubscribePayload(BaseModel):
    endpoint: str = Field(min_length=10, max_length=2000)
    date: str | None = None


class SampleEmailTest(BaseModel):
    subject: str = Field(min_length=1, max_length=200)
    sender: str = Field(default="Academic Registry <noreply@university.edu>", max_length=160)
    body_preview: str = Field(min_length=1, max_length=2000)
    date: str | None = None


def _resolve_oauth_redirect_uri(request: Request) -> str:
    proto = (request.headers.get("x-forwarded-proto") or request.url.scheme or "https").split(",")[0].strip()
    host = (request.headers.get("x-forwarded-host") or request.headers.get("host") or request.url.netloc).split(",")[0].strip()
    if "trycloudflare.com" in host or "onrender.com" in host:
        proto = "https"
    return f"{proto}://{host}/api/ms-graph/oauth/callback"


def _make_oauth_state(redirect_uri: str) -> str:
    exp = int(time.time()) + 600
    nonce = secrets.token_hex(8)
    raw = json.dumps({"exp": exp, "nonce": nonce, "r": redirect_uri}, separators=(",", ":"))
    b64 = urllib.parse.quote(raw, safe="")
    sig = hmac.new(SESSION_SECRET, b64.encode("utf-8"), hashlib.sha256).hexdigest()
    return f"{b64}.{sig}"


def _verify_oauth_state(state_str: str) -> str | None:
    if not state_str or "." not in state_str:
        return None
    b64, sig = state_str.rsplit(".", 1)
    expected = hmac.new(SESSION_SECRET, b64.encode("utf-8"), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(sig, expected):
        return None
    try:
        data = json.loads(urllib.parse.unquote(b64))
        if int(data.get("exp", 0)) < int(time.time()):
            return None
        return str(data.get("r") or "")
    except Exception:
        return None


@app.get("/api/push/vapid-public-key")
def push_vapid_public_key() -> dict[str, Any]:
    with get_conn() as conn:
        pub, _, _ = ensure_vapid_keys(conn)
    return {"public_key": pub}


@app.post("/api/push/subscribe")
def push_subscribe(payload: PushSubscribePayload, request: Request) -> dict[str, Any]:
    ds = validate_date(payload.date)
    ua = (request.headers.get("user-agent") or "")[:200]
    with get_conn() as conn:
        conn.execute(
            """
            INSERT INTO push_subscriptions (endpoint, p256dh, auth, user_agent)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(endpoint) DO UPDATE SET
                p256dh = excluded.p256dh,
                auth = excluded.auth,
                user_agent = excluded.user_agent
            """,
            (payload.endpoint.strip(), payload.keys.p256dh.strip(), payload.keys.auth.strip(), ua),
        )
    return {"ok": True, "today": get_today_snapshot(ds)}


@app.post("/api/push/unsubscribe")
def push_unsubscribe(payload: PushUnsubscribePayload) -> dict[str, Any]:
    ds = validate_date(payload.date)
    with get_conn() as conn:
        conn.execute("DELETE FROM push_subscriptions WHERE endpoint = ?", (payload.endpoint.strip(),))
    return {"ok": True, "today": get_today_snapshot(ds)}


@app.get("/api/sentinel")
def sentinel_status() -> dict[str, Any]:
    with get_conn() as conn:
        return {
            "sentinel": get_sentinel_state(conn),
            "email_alerts": get_active_email_alerts(conn, include_dismissed=True),
        }


@app.put("/api/sentinel/config")
def sentinel_save_config(
    payload: SentinelConfigUpdate,
    response: Response,
    lite: bool = Query(default=False),
) -> dict[str, Any]:
    ds = validate_date(payload.date)
    with get_conn() as conn:
        conn.execute(
            "INSERT INTO settings (key, value) VALUES ('sentinel_enabled', ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            ("1" if payload.enabled else "0",),
        )
        for key, val in (
            ("ms_graph_client_id", payload.ms_graph_client_id),
            ("ms_graph_tenant_id", payload.ms_graph_tenant_id),
            ("companion_token", payload.companion_token),
        ):
            if val is not None:
                cleaned = val.strip()
                if key == "ms_graph_tenant_id" and not cleaned:
                    cleaned = "common"
                if key == "companion_token" and not cleaned:
                    continue
                conn.execute(
                    "INSERT INTO settings (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                    (key, cleaned),
                )
        for secret_key, val in (
            ("ms_graph_access_token", payload.ms_graph_access_token),
            ("ms_graph_refresh_token", payload.ms_graph_refresh_token),
            ("ms_graph_client_secret", payload.ms_graph_client_secret),
        ):
            if val is not None and val.strip() and not val.strip().startswith("••"):
                conn.execute(
                    "INSERT INTO settings (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                    (secret_key, val.strip()),
                )
        ver = bump_sync_version(conn)
    response.headers["X-Sync-Version"] = ver
    if lite:
        return {"ok": True, "version": ver}
    return {"ok": True, "today": get_today_snapshot(ds)}


@app.put("/api/assistant/style")
def assistant_save_style(
    payload: AssistantStyleUpdate,
    response: Response,
    lite: bool = Query(default=False),
) -> dict[str, Any]:
    ds = validate_date(payload.date)
    with get_conn() as conn:
        for k, v in (
            ("personal_writing_style", payload.personal_writing_style.strip()),
            ("personal_sample_replies", payload.personal_sample_replies.strip()),
        ):
            conn.execute(
                "INSERT INTO settings (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (k, v),
            )
        ver = bump_sync_version(conn)
    response.headers["X-Sync-Version"] = ver
    if lite:
        return {"ok": True, "version": ver}
    return {"ok": True, "today": get_today_snapshot(ds)}


@app.get("/api/ms-graph/oauth/start")
def ms_graph_oauth_start(request: Request) -> dict[str, Any]:
    with get_conn() as conn:
        raw = get_sentinel_config_raw(conn)
    client_id = (raw.get("ms_graph_client_id") or "").strip()
    tenant = (raw.get("ms_graph_tenant_id") or "common").strip() or "common"
    if not client_id:
        raise HTTPException(status_code=400, detail="Please enter and save your Azure Client ID first.")
    redirect_uri = _resolve_oauth_redirect_uri(request)
    state = _make_oauth_state(redirect_uri)
    extra_scopes = MS_GRAPH_SCOPES if isinstance(MS_GRAPH_SCOPES, (list, tuple)) else str(MS_GRAPH_SCOPES).split()
    scope_str = " ".join(dict.fromkeys(["openid", "profile", "offline_access", *extra_scopes]))
    params = urllib.parse.urlencode({
        "client_id": client_id,
        "response_type": "code",
        "redirect_uri": redirect_uri,
        "response_mode": "query",
        "scope": scope_str,
        "state": state,
        "prompt": "select_account",
    })
    auth_url = f"https://login.microsoftonline.com/{urllib.parse.quote(tenant)}/oauth2/v2.0/authorize?{params}"
    return {"ok": True, "auth_url": auth_url, "redirect_uri": redirect_uri}


@app.get("/api/ms-graph/oauth/callback")
async def ms_graph_oauth_callback(
    code: str = Query(default=""),
    state: str = Query(default=""),
    error: str = Query(default=""),
    error_description: str = Query(default=""),
):
    if error:
        msg = urllib.parse.quote(f"{error}: {error_description}"[:160])
        return RedirectResponse(url=f"/?tab=assistant&sub=email&oauth=error&msg={msg}", status_code=302)
    redirect_uri = _verify_oauth_state(state)
    if not redirect_uri or not code.strip():
        msg = urllib.parse.quote("Invalid or expired OAuth state.")
        return RedirectResponse(url=f"/?tab=assistant&sub=email&oauth=error&msg={msg}", status_code=302)
    try:
        res = await asyncio.to_thread(exchange_ms_graph_oauth_code, code.strip(), redirect_uri)
        who = urllib.parse.quote(res.get("user_email") or res.get("user_name") or "Connected")
        return RedirectResponse(url=f"/?tab=assistant&sub=email&oauth=success&who={who}", status_code=302)
    except Exception as exc:  # noqa: BLE001
        msg = urllib.parse.quote(str(exc)[:160])
        return RedirectResponse(url=f"/?tab=assistant&sub=email&oauth=error&msg={msg}", status_code=302)


@app.post("/api/ms-graph/disconnect")
def ms_graph_disconnect(date_param: str | None = Query(default=None, alias="date")) -> dict[str, Any]:
    ds = validate_date(date_param)
    with get_conn() as conn:
        for k in ("ms_graph_access_token", "ms_graph_refresh_token", "ms_graph_user_email", "ms_graph_user_name"):
            conn.execute(
                "INSERT INTO settings (key, value) VALUES (?, '') ON CONFLICT(key) DO UPDATE SET value = ''",
                (k,),
            )
    return {"ok": True, "today": get_today_snapshot(ds)}


@app.post("/api/polish-email")
async def api_polish_email(payload: PolishEmailRequest) -> dict[str, Any]:
    try:
        res = await asyncio.to_thread(
            polish_email_with_openjarvis,
            payload.context,
            payload.draft,
            payload.tone,
            payload.recipient,
            payload.subject,
            payload.style_profile,
            payload.sample_replies,
        )
        return {"ok": True, **res}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=500, detail=f"Polisher error: {exc}") from exc


@app.post("/api/send-email")
async def api_send_email(payload: SendEmailRequest) -> dict[str, Any]:
    try:
        res = await asyncio.to_thread(send_ms_graph_email, payload.to, payload.subject, payload.body)
        return res
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/companion-text")
async def api_companion_text(
    request: Request,
    token: str = Query(default=""),
) -> dict[str, Any]:
    supplied = (token or request.headers.get("x-companion-token") or "").strip()
    cookie_tok = request.cookies.get(COOKIE_NAME)
    with get_conn() as conn:
        raw_cfg = get_sentinel_config_raw(conn)
    expected_tok = (raw_cfg.get("companion_token") or os.environ.get("COMPANION_TOKEN") or "你的專屬密鑰").strip()
    valid_token = bool(supplied) and (
        hmac.compare_digest(supplied.encode("utf-8"), expected_tok.encode("utf-8"))
        or hmac.compare_digest(supplied.encode("utf-8"), APP_PASSWORD.encode("utf-8"))
    )
    if not valid_token and not _verify_session_token(cookie_tok):
        raise HTTPException(status_code=401, detail="Invalid companion token")

    ctype = (request.headers.get("content-type") or "").lower()
    data: dict[str, Any] = {}
    if "application/json" in ctype:
        try:
            parsed = await request.json()
            if isinstance(parsed, dict):
                data = parsed
        except Exception as exc:
            raise HTTPException(status_code=400, detail="Invalid JSON payload") from exc
    else:
        try:
            form = await request.form()
            data = dict(form)
        except Exception:
            raw_bytes = await request.body()
            raw_str = raw_bytes.decode("utf-8", errors="replace")
            try:
                parsed = json.loads(raw_str)
                if isinstance(parsed, dict):
                    data = parsed
            except Exception:
                data = {"page_text": raw_str}

    title = str(data.get("title") or data.get("page_title") or "Shared Page")
    url = str(data.get("url") or data.get("page_url") or "")
    page_text = str(data.get("page_text") or data.get("text") or data.get("content") or "")
    if not page_text.strip() and not url.strip() and not title.strip():
        raise HTTPException(status_code=400, detail="Empty companion capture")
    cap = save_companion_capture(title, url, page_text)
    return {"ok": True, "capture": cap}


@app.post("/api/integrations/ingest")
async def api_integrations_ingest(
    request: Request,
    response: Response,
    token: str = Query(default=""),
) -> dict[str, Any]:
    """Universal Apple Shortcuts / Automation JSON ingest webhook (02:00 AM HKT rollover)."""
    supplied = (token or request.headers.get("x-companion-token") or request.headers.get("x-jarvis-token") or "").strip()
    cookie_tok = request.cookies.get(COOKIE_NAME)
    with get_conn() as conn:
        raw_cfg = get_sentinel_config_raw(conn)
    expected_tok = (raw_cfg.get("companion_token") or os.environ.get("COMPANION_TOKEN") or "你的專屬密鑰").strip()
    valid_token = bool(supplied) and (
        hmac.compare_digest(supplied.encode("utf-8"), expected_tok.encode("utf-8"))
        or hmac.compare_digest(supplied.encode("utf-8"), APP_PASSWORD.encode("utf-8"))
        or (bool(JARVIS_TOKEN) and hmac.compare_digest(supplied.encode("utf-8"), JARVIS_TOKEN.encode("utf-8")))
    )
    if not valid_token and not _verify_session_token(cookie_tok):
        raise HTTPException(status_code=401, detail="Invalid ingest token")

    try:
        data = await request.json()
    except Exception as exc:
        raise HTTPException(status_code=400, detail="Invalid JSON payload") from exc
    if not isinstance(data, dict):
        raise HTTPException(status_code=400, detail="Expected JSON object payload")

    ingest_type = str(data.get("type") or "").strip().lower()
    if not ingest_type:
        raise HTTPException(status_code=400, detail="Missing 'type' field (expense, health, study, habit)")

    ds = validate_date(str(data.get("date") or "").strip() or None)
    applied: list[str] = []

    with get_conn() as conn:
        if ingest_type in ("expense", "income", "savings"):
            try:
                amount = round(float(data.get("amount") or 0), 2)
            except (TypeError, ValueError) as exc:
                raise HTTPException(status_code=400, detail="Invalid numeric amount") from exc
            if amount <= 0:
                raise HTTPException(status_code=400, detail="Amount must be greater than 0")
            note = str(data.get("note") or data.get("merchant") or "Shortcut Log").strip()
            cat_name_in = str(data.get("category") or data.get("category_name") or "").strip()
            cat_id_in = data.get("category_id")
            cat_kind = "income" if ingest_type == "income" else "expense"
            cid, cname, ccolor = None, "", "#7A98B3"
            if cat_id_in is not None:
                cid, cname, ccolor = _resolve_fin_cat(conn, ingest_type, int(cat_id_in))
            elif cat_name_in:
                crow = conn.execute(
                    "SELECT id, name, color FROM finance_categories WHERE kind = ? AND LOWER(TRIM(name)) = LOWER(?) LIMIT 1",
                    (cat_kind, cat_name_in),
                ).fetchone()
                if not crow:
                    crow = conn.execute(
                        "SELECT id, name, color FROM finance_categories WHERE kind = ? AND LOWER(name) LIKE ? ORDER BY id ASC LIMIT 1",
                        (cat_kind, f"%{cat_name_in.lower()}%"),
                    ).fetchone()
                if crow:
                    cid, cname, ccolor = int(crow["id"]), crow["name"], crow["color"]
            if not cname:
                cid, cname, ccolor = _resolve_fin_cat(conn, ingest_type, None)
            conn.execute(
                """
                INSERT INTO finance_transactions (date, tx_type, category_id, category_name, category_color, amount, note)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (ds, ingest_type, cid, cname, ccolor, amount, note),
            )
            applied.append(f"{ingest_type}: {cname} ${amount:.2f} ({note})")

        elif ingest_type == "health":
            has_checkin_fields = any(
                data.get(k) is not None for k in ("steps", "active_kcal", "sleep_hours", "sleep_quality", "mood", "energy")
            )
            if has_checkin_fields:
                cur_ci = conn.execute(
                    "SELECT mood, energy, sleep_hours, sleep_quality, journal, steps, active_kcal FROM checkins WHERE date = ?",
                    (ds,),
                ).fetchone()
                mood = int(data["mood"]) if data.get("mood") is not None else int(cur_ci["mood"] if cur_ci else 7)
                energy = int(data["energy"]) if data.get("energy") is not None else int(cur_ci["energy"] if cur_ci else 7)
                sleep_h = round(float(data["sleep_hours"]), 1) if data.get("sleep_hours") is not None else float(cur_ci["sleep_hours"] if cur_ci else 7.5)
                sleep_q = int(data["sleep_quality"]) if data.get("sleep_quality") is not None else int(cur_ci["sleep_quality"] if cur_ci else 7)
                steps = max(0, int(float(data["steps"]))) if data.get("steps") is not None else int(cur_ci["steps"] if cur_ci else 0)
                active_kcal = max(0, int(float(data["active_kcal"]))) if data.get("active_kcal") is not None else int(cur_ci["active_kcal"] if cur_ci else 0)
                scr_in = data.get("screen_time_min") if data.get("screen_time_min") is not None else data.get("screen_time")
                cur_scr = int(cur_ci["screen_time_min"] or 0) if (cur_ci and "screen_time_min" in cur_ci.keys()) else 0
                screen_time_min = max(0, int(float(scr_in))) if scr_in is not None else cur_scr
                journal = str(data.get("journal") if data.get("journal") is not None else (cur_ci["journal"] if cur_ci else "")).strip()
                conn.execute(
                    """
                    INSERT INTO checkins (date, mood, energy, sleep_hours, sleep_quality, journal, steps, active_kcal, screen_time_min, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, datetime('now'))
                    ON CONFLICT(date) DO UPDATE SET
                        mood = excluded.mood,
                        energy = excluded.energy,
                        sleep_hours = excluded.sleep_hours,
                        sleep_quality = excluded.sleep_quality,
                        journal = excluded.journal,
                        steps = excluded.steps,
                        active_kcal = excluded.active_kcal,
                        screen_time_min = excluded.screen_time_min,
                        updated_at = datetime('now')
                    """,
                    (ds, max(1, min(10, mood)), max(1, min(10, energy)), max(0.0, min(24.0, sleep_h)), max(1, min(10, sleep_q)), journal, steps, active_kcal, screen_time_min),
                )
                applied.append(f"health checkin ({steps} steps, {active_kcal} active kcal, {sleep_h}h sleep)")

            has_macros = any(data.get(k) is not None for k in ("calories", "protein_g", "carbs_g", "fat_g"))
            if has_macros:
                cals = max(0, int(float(data.get("calories") or 0)))
                prot = round(max(0.0, float(data.get("protein_g") or 0.0)), 1)
                carbs = round(max(0.0, float(data.get("carbs_g") or 0.0)), 1)
                fat = round(max(0.0, float(data.get("fat_g") or 0.0)), 1)
                custom_food = str(data.get("food_name") or data.get("name") or "").strip()
                sync_label = custom_food or "Apple Health / CaloMei Sync"
                meal = str(data.get("meal") or "snack").strip().lower()
                if meal not in ("breakfast", "lunch", "dinner", "snack"):
                    meal = "snack"
                append_mode = bool(data.get("append")) or bool(custom_food)
                existing_sync = None if append_mode else conn.execute(
                    "SELECT id FROM nutrition_logs WHERE date = ? AND name = ? ORDER BY id DESC LIMIT 1",
                    (ds, sync_label),
                ).fetchone()
                if existing_sync:
                    conn.execute(
                        "UPDATE nutrition_logs SET calories = ?, protein_g = ?, carbs_g = ?, fat_g = ? WHERE id = ?",
                        (cals, prot, carbs, fat, int(existing_sync["id"])),
                    )
                else:
                    conn.execute(
                        "INSERT INTO nutrition_logs (date, name, meal, calories, protein_g, carbs_g, fat_g) VALUES (?, ?, ?, ?, ?, ?, ?)",
                        (ds, sync_label, meal, cals, prot, carbs, fat),
                    )
                applied.append(f"macros ({cals} kcal, {prot}g protein)")

            if data.get("water_ml") is not None and int(float(data.get("water_ml") or 0)) > 0:
                wml = int(float(data["water_ml"]))
                conn.execute("INSERT INTO water_logs (date, amount_ml) VALUES (?, ?)", (ds, wml))
                applied.append(f"water +{wml}ml")

            if data.get("weight_kg") is not None and float(data.get("weight_kg") or 0) > 20:
                wkg = round(float(data["weight_kg"]), 1)
                conn.execute(
                    """
                    INSERT INTO body_weight_logs (date, weight_kg, updated_at) VALUES (?, ?, datetime('now'))
                    ON CONFLICT(date) DO UPDATE SET weight_kg = excluded.weight_kg, updated_at = datetime('now')
                    """,
                    (ds, wkg),
                )
                applied.append(f"weight {wkg}kg")

        elif ingest_type == "screen_time":
            mins = data.get("minutes") if data.get("minutes") is not None else data.get("screen_time_min")
            screen_time_min = max(0, int(round(float(mins or 0))))
            cur_ci = conn.execute(
                "SELECT mood, energy, sleep_hours, sleep_quality, journal, steps, active_kcal FROM checkins WHERE date = ?",
                (ds,),
            ).fetchone()
            conn.execute(
                """
                INSERT INTO checkins (date, mood, energy, sleep_hours, sleep_quality, journal, steps, active_kcal, screen_time_min, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, datetime('now'))
                ON CONFLICT(date) DO UPDATE SET screen_time_min = excluded.screen_time_min, updated_at = datetime('now')
                """,
                (
                    ds,
                    int(cur_ci["mood"] if cur_ci else 7),
                    int(cur_ci["energy"] if cur_ci else 7),
                    float(cur_ci["sleep_hours"] if cur_ci else 7.5),
                    int(cur_ci["sleep_quality"] if cur_ci else 7),
                    str(cur_ci["journal"] if cur_ci else ""),
                    int(cur_ci["steps"] if cur_ci else 0),
                    int(cur_ci["active_kcal"] if cur_ci else 0),
                    screen_time_min,
                ),
            )
            applied.append(f"screen time ({screen_time_min} min)")

        elif ingest_type == "study":
            mins = data.get("minutes") if data.get("minutes") is not None else data.get("duration_min")
            if mins is None and data.get("hours") is not None:
                mins = float(data["hours"]) * 60.0
            duration_min = max(1, int(round(float(mins or 0))))
            subject = str(data.get("subject") or "LearnKata").strip() or "LearnKata"
            focus = max(1, min(10, int(data.get("focus_rating") or 8)))
            notes = str(data.get("notes") or "Automated Shortcut log").strip()
            conn.execute(
                "INSERT INTO study_logs (date, subject, duration_min, focus_rating, notes) VALUES (?, ?, ?, ?, ?)",
                (ds, subject, duration_min, focus, notes),
            )
            applied.append(f"study {subject} ({duration_min} min)")

        elif ingest_type == "habit":
            h_id = data.get("habit_id")
            h_name = str(data.get("name") or data.get("title") or data.get("habit") or "").strip()
            row = None
            if h_id is not None:
                row = conn.execute("SELECT id, title FROM habits WHERE id = ? AND active = 1", (int(h_id),)).fetchone()
            elif h_name:
                row = conn.execute(
                    "SELECT id, title FROM habits WHERE active = 1 AND LOWER(TRIM(title)) = LOWER(?) LIMIT 1",
                    (h_name,),
                ).fetchone()
                if not row:
                    row = conn.execute(
                        "SELECT id, title FROM habits WHERE active = 1 AND LOWER(title) LIKE ? ORDER BY sort_order ASC, id ASC LIMIT 1",
                        (f"%{h_name.lower()}%",),
                    ).fetchone()
            if not row:
                raise HTTPException(status_code=404, detail=f"Matching active routine not found for '{h_name or h_id}'")
            completed = True if data.get("completed") is None else bool(data.get("completed"))
            mode = str(data.get("mode") or "full").strip().lower()
            if mode not in ("full", "bare_minimum"):
                mode = "full"
            t_ach = 0 if mode == "bare_minimum" else 1
            if data.get("tier") is not None:
                t_ach = max(0, min(3, int(data["tier"])))
            set_habit_completion(conn, int(row["id"]), ds, completed, mode, tier_achieved=t_ach)
            applied.append(f"habit '{row['title']}' -> {'done' if completed else 'unchecked'}")

        else:
            raise HTTPException(status_code=400, detail=f"Unsupported ingest type '{ingest_type}'")

        matched_routines, auto_ticked, push_jobs = _evaluate_auto_tick_rules(conn, ds)
        sub_count = int(conn.execute("SELECT COUNT(*) FROM push_subscriptions").fetchone()[0] or 0)
        ver = bump_sync_version(conn)

    evolved_habits = await asyncio.to_thread(check_and_evolve_habits, ds)
    if evolved_habits:
        with get_conn() as conn:
            ver = bump_sync_version(conn)

    push_sent_total = 0
    push_errors: list[str] = []
    for pj in push_jobs:
        try:
            sent_cnt, sub_cnt, msg = send_web_push_to_all(
                pj["title"],
                pj["body"],
                url="/",
                tag=pj["tag"],
            )
            push_sent_total += int(sent_cnt or 0)
            if int(sub_cnt or 0) == 0:
                push_errors.append(msg or "No subscribed devices yet")
            elif int(sent_cnt or 0) == 0 or (msg and msg != "OK"):
                push_errors.append(msg or "Web Push failed")
        except Exception as exc:  # noqa: BLE001
            push_errors.append(f"{type(exc).__name__}: {exc}")

    if not push_jobs and sub_count == 0:
        push_errors.append("No subscribed devices yet (tap Enable Push Notifications in Assistant on your iPhone/iPad)")

    push_error = " | ".join(dict.fromkeys(e for e in push_errors if e)) or None

    response.headers["X-Sync-Version"] = ver
    return {
        "ok": True,
        "type": ingest_type,
        "date": ds,
        "applied": applied,
        "matched_routines": matched_routines,
        "auto_ticked": auto_ticked,
        "evolved_habits": evolved_habits,
        "push_sent": push_sent_total,
        "push_error": push_error,
        "version": ver,
    }


def _detect_highest_tier(
    val: float,
    metric_type: str,
    dummy_t: float,
    t1_t: float,
    t2_t: float,
    t3_t: float,
) -> tuple[int | None, float]:
    """Return (highest_tier_achieved 0..3 or None, threshold_hit)."""
    if metric_type == "screen_time":
        if val <= 0:
            return None, 0.0
        if t3_t > 0 and val <= t3_t:
            return 3, t3_t
        if t2_t > 0 and val <= t2_t:
            return 2, t2_t
        if t1_t > 0 and val <= t1_t:
            return 1, t1_t
        if dummy_t > 0 and val <= dummy_t:
            return 0, dummy_t
        return None, 0.0

    if val <= 0:
        return None, 0.0
    if t3_t > 0 and val >= t3_t:
        return 3, t3_t
    if t2_t > 0 and val >= t2_t:
        return 2, t2_t
    if t1_t > 0 and val >= t1_t:
        return 1, t1_t
    if dummy_t > 0 and val >= dummy_t:
        return 0, dummy_t
    return None, 0.0


def _evaluate_auto_tick_rules(conn: Any, ds: str) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, str]]]:
    """Evaluate unified 4-level targets, bound auto_tick_rules, and keyword-matched routines for logical date `ds`."""
    active_habits = [
        dict(r)
        for r in conn.execute(
            """
            SELECT id, title, log_category, metric_type, dummy_target, tier1_target, tier2_target, tier3_target
            FROM habits WHERE active = 1 ORDER BY sort_order ASC, id ASC
            """
        ).fetchall()
    ]
    active_by_id = {int(h["id"]): h for h in active_habits}

    all_rules = [
        dict(r)
        for r in conn.execute(
            "SELECT id, metric, threshold, habit_id, enabled, last_notified_date FROM auto_tick_rules ORDER BY id ASC"
        ).fetchall()
    ]
    settings_rows = conn.execute(
        "SELECT key, value FROM settings WHERE key IN ('steps_routine_id', 'steps_threshold') OR key LIKE 'autotick_notif:%'"
    ).fetchall()
    s_map = {str(r["key"]): str(r["value"] or "") for r in settings_rows}
    steps_routine_id = s_map.get("steps_routine_id", "").strip()
    try:
        default_steps_thresh = max(1.0, float(s_map.get("steps_threshold") or 7000))
    except (TypeError, ValueError):
        default_steps_thresh = 7000.0

    ci_row = conn.execute("SELECT steps, active_kcal, screen_time_min FROM checkins WHERE date = ?", (ds,)).fetchone()
    steps = int(ci_row["steps"] or 0) if ci_row else 0
    screen_time_min = int(ci_row["screen_time_min"] or 0) if ci_row else 0
    study_row = conn.execute(
        "SELECT COALESCE(SUM(duration_min), 0) AS smin FROM study_logs WHERE date = ?", (ds,)
    ).fetchone()
    study_min = int(study_row["smin"] or 0) if study_row else 0
    nut_row = conn.execute(
        "SELECT COALESCE(SUM(calories), 0) AS cals, COALESCE(SUM(protein_g), 0) AS prot FROM nutrition_logs WHERE date = ?",
        (ds,),
    ).fetchone()
    total_cal = int(nut_row["cals"] or 0) if nut_row else 0
    total_prot = float(nut_row["prot"] or 0.0) if nut_row else 0.0

    logs_by_hid = {
        int(r["habit_id"]): {
            "completed": bool(r["completed"]),
            "tier_achieved": int(r["tier_achieved"] if r["tier_achieved"] is not None else 1),
            "mode": str(r["mode"] or "full"),
        }
        for r in conn.execute(
            "SELECT habit_id, completed, COALESCE(tier_achieved, 1) AS tier_achieved, COALESCE(mode, 'full') AS mode FROM habit_logs WHERE date = ?",
            (ds,),
        ).fetchall()
    }

    RULE_TO_UNIFIED = {
        "steps": "steps",
        "study_min": "study_minutes",
        "protein_g": "protein_g",
        "calories_under": "calories_under",
    }
    TIER_NAMES = {0: "Dummy", 1: "Tier 1", 2: "Tier 2", 3: "Tier 3"}

    # Map habit_id -> evaluation spec (priority: explicit rule > steps_routine_id > metric_type > keyword)
    candidates: dict[int, dict[str, Any]] = {}
    paused_rule_pairs: set[tuple[int, str]] = set()
    for r in all_rules:
        hid = int(r["habit_id"])
        rmet = str(r["metric"] or "").strip()
        um = RULE_TO_UNIFIED.get(rmet, rmet)
        if not bool(r.get("enabled")):
            paused_rule_pairs.add((hid, um))
            continue
        if hid in active_by_id:
            candidates[hid] = {
                "habit": active_by_id[hid],
                "metric": um,
                "rule": r,
                "source": "rule",
            }

    for h in active_habits:
        hid = int(h["id"])
        if hid in candidates:
            continue
        htitle = str(h.get("title") or "")
        cfg_m = str(h.get("metric_type") or "manual").strip().lower()
        is_step_id = bool(steps_routine_id and str(hid) == steps_routine_id)
        inferred_m = infer_habit_metric_type(htitle)
        resolved_m = "steps" if is_step_id else (cfg_m if cfg_m != "manual" else inferred_m)
        if resolved_m == "manual" or (hid, resolved_m) in paused_rule_pairs:
            continue
        src = "steps_routine_id" if is_step_id else ("metric_type" if cfg_m != "manual" else "keyword")
        candidates[hid] = {
            "habit": h,
            "metric": resolved_m,
            "rule": None,
            "source": src,
        }

    matched_routines: list[dict[str, Any]] = []
    ticked: list[dict[str, Any]] = []
    push_jobs: list[dict[str, str]] = []

    for hid, spec in candidates.items():
        h = spec["habit"]
        htitle = str(h.get("title") or "Routine")
        mtype = spec["metric"]
        rule = spec["rule"]

        d_t = float(h.get("dummy_target") or 0.0)
        t1_t = float(h.get("tier1_target") or 0.0)
        t2_t = float(h.get("tier2_target") or 0.0)
        t3_t = float(h.get("tier3_target") or 0.0)

        cur_log = logs_by_hid.get(hid, {"completed": False, "tier_achieved": 0, "mode": "full"})
        cur_done = bool(cur_log["completed"])
        cur_tier = int(cur_log["tier_achieved"]) if cur_done else -1

        detected_tier: int | None = None
        target_hit = 0.0
        cur_val: float | int = 0
        val_txt = ""

        if mtype == "calories_under":
            cur_val = total_cal
            thresh = float(rule["threshold"] if rule else 2100.0)
            if total_cal > 0 and total_cal <= thresh:
                detected_tier = 1
                target_hit = thresh
            val_txt = f"{total_cal:,} kcal logged"
        else:
            if mtype == "steps":
                cur_val = steps
                val_txt = f"{steps:,} steps"
                if not any(v > 0 for v in (d_t, t1_t, t2_t, t3_t)):
                    if rule:
                        r_th = float(rule["threshold"])
                        d_t, t1_t, t2_t, t3_t = round(r_th * 0.35), r_th, round(r_th * 1.25), round(r_th * 1.5)
                    elif spec["source"] == "steps_routine_id" and default_steps_thresh != 7000.0:
                        d_t, t1_t, t2_t, t3_t = 2000.0, 5000.0, default_steps_thresh, max(10000.0, default_steps_thresh * 1.4)
                    else:
                        d_t, t1_t, t2_t, t3_t = DEFAULT_METRIC_LADDERS["steps"]
            elif mtype == "study_minutes":
                cur_val = study_min
                val_txt = f"{study_min} min study"
                if not any(v > 0 for v in (d_t, t1_t, t2_t, t3_t)):
                    if rule:
                        r_th = float(rule["threshold"])
                        d_t, t1_t, t2_t, t3_t = max(10.0, round(r_th * 0.3)), r_th, round(r_th * 1.5), round(r_th * 2.0)
                    else:
                        d_t, t1_t, t2_t, t3_t = DEFAULT_METRIC_LADDERS["study_minutes"]
            elif mtype == "protein_g":
                cur_val = round(total_prot, 1)
                val_txt = f"{round(total_prot, 1):g}g protein"
                if not any(v > 0 for v in (d_t, t1_t, t2_t, t3_t)):
                    if rule:
                        r_th = float(rule["threshold"])
                        d_t, t1_t, t2_t, t3_t = round(r_th * 0.5), r_th, round(r_th * 1.15), round(r_th * 1.3)
                    else:
                        d_t, t1_t, t2_t, t3_t = DEFAULT_METRIC_LADDERS["protein_g"]
            elif mtype == "screen_time":
                cur_val = screen_time_min
                val_txt = f"{screen_time_min} min screen time"
                if not any(v > 0 for v in (d_t, t1_t, t2_t, t3_t)):
                    d_t, t1_t, t2_t, t3_t = DEFAULT_METRIC_LADDERS["screen_time"]

            detected_tier, target_hit = _detect_highest_tier(float(cur_val), mtype, d_t, t1_t, t2_t, t3_t)

        matched_routines.append({
            "habit_id": hid,
            "habit_title": htitle,
            "metric": mtype,
            "source": spec["source"],
            "ladder": {"dummy": d_t, "tier1": t1_t, "tier2": t2_t, "tier3": t3_t},
            "current_value": cur_val,
            "detected_tier": detected_tier,
            "threshold_met": detected_tier is not None,
            "already_completed": cur_done,
            "previous_tier_achieved": cur_tier if cur_done else None,
        })

        if detected_tier is None:
            continue
        if cur_done and detected_tier <= cur_tier:
            continue

        new_mode = "bare_minimum" if detected_tier == 0 else "full"
        set_habit_completion(conn, hid, ds, True, new_mode, tier_achieved=detected_tier, metric_value=float(cur_val))
        tier_lbl = TIER_NAMES.get(detected_tier, f"Tier {detected_tier}")
        targ_fmt = format_metric_target(target_hit, mtype) or f"{target_hit:g}"
        targ_num = f"{int(round(target_hit)):,}" if abs(target_hit - round(target_hit)) < 0.05 else f"{target_hit:g}"

        ticked.append({
            "rule_id": int(rule["id"]) if rule else None,
            "habit_id": hid,
            "habit_title": htitle,
            "metric": mtype,
            "tier_achieved": detected_tier,
            "tier_label": tier_lbl,
            "target_hit": target_hit,
            "value_text": val_txt,
        })

        notif_key = f"autotick_notif:{hid}"
        notif_val = f"{ds}:{detected_tier}"
        if s_map.get(notif_key) != notif_val:
            s_map[notif_key] = notif_val
            conn.execute(
                "INSERT INTO settings (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (notif_key, notif_val),
            )
            if rule:
                conn.execute("UPDATE auto_tick_rules SET last_notified_date = ? WHERE id = ?", (ds, int(rule["id"])))
            push_jobs.append({
                "title": f"🔥 {htitle} — {tier_lbl} Auto-Completed!",
                "body": f"🔥 {val_txt} logged — {tier_lbl} ({targ_num}) auto-completed!",
                "tag": f"autotick-{hid}-{ds}-t{detected_tier}",
            })

    return matched_routines, ticked, push_jobs


class AutoTickRuleCreate(BaseModel):
    metric: Literal["steps", "study_min", "protein_g", "calories_under"]
    threshold: float = Field(gt=0, le=500000)
    habit_id: int = Field(ge=1)
    enabled: bool = True


class AutoTickRulePatch(BaseModel):
    enabled: bool | None = None
    threshold: float | None = Field(default=None, gt=0, le=500000)
    habit_id: int | None = Field(default=None, ge=1)


@app.get("/api/integrations/auto-tick-rules")
def list_auto_tick_rules_api() -> dict[str, Any]:
    with get_conn() as conn:
        return {"ok": True, "rules": get_auto_tick_rules(conn)}


@app.post("/api/integrations/auto-tick-rules")
def create_auto_tick_rule_api(
    payload: AutoTickRuleCreate,
    response: Response,
    lite: bool = Query(default=False),
) -> dict[str, Any]:
    with get_conn() as conn:
        hrow = conn.execute("SELECT id, title FROM habits WHERE id = ? AND active = 1", (payload.habit_id,)).fetchone()
        if hrow is None:
            raise HTTPException(status_code=404, detail="Routine not found")
        cur = conn.execute(
            "INSERT INTO auto_tick_rules (metric, threshold, habit_id, enabled) VALUES (?, ?, ?, ?)",
            (payload.metric, round(float(payload.threshold), 1), payload.habit_id, 1 if payload.enabled else 0),
        )
        if payload.metric == "steps" and payload.enabled:
            conn.execute(
                "INSERT INTO settings (key, value) VALUES ('steps_routine_id', ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (str(payload.habit_id),),
            )
            conn.execute(
                "INSERT INTO settings (key, value) VALUES ('steps_threshold', ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (str(int(round(payload.threshold))),),
            )
        new_id = int(cur.lastrowid) if cur.lastrowid else 0
        rules = get_auto_tick_rules(conn)
        rule = next((r for r in rules if int(r["id"]) == new_id), None)
        ver = bump_sync_version(conn)
    response.headers["X-Sync-Version"] = ver
    if lite:
        return {"ok": True, "rule": rule, "version": ver}
    return {"ok": True, "rule": rule, "rules": rules, "version": ver}


@app.patch("/api/integrations/auto-tick-rules/{rule_id}")
def patch_auto_tick_rule_api(
    rule_id: int,
    payload: AutoTickRulePatch,
    response: Response,
    lite: bool = Query(default=False),
) -> dict[str, Any]:
    with get_conn() as conn:
        row = conn.execute("SELECT * FROM auto_tick_rules WHERE id = ?", (rule_id,)).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="Auto-Tick rule not found")
        enabled = (1 if payload.enabled else 0) if payload.enabled is not None else int(row["enabled"])
        thresh = round(float(payload.threshold), 1) if payload.threshold is not None else float(row["threshold"])
        hid = int(payload.habit_id) if payload.habit_id is not None else int(row["habit_id"])
        conn.execute(
            "UPDATE auto_tick_rules SET enabled = ?, threshold = ?, habit_id = ? WHERE id = ?",
            (enabled, thresh, hid, rule_id),
        )
        if str(row["metric"]) == "steps" and enabled:
            conn.execute(
                "INSERT INTO settings (key, value) VALUES ('steps_routine_id', ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (str(hid),),
            )
            conn.execute(
                "INSERT INTO settings (key, value) VALUES ('steps_threshold', ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (str(int(round(thresh))),),
            )
        rules = get_auto_tick_rules(conn)
        rule = next((r for r in rules if int(r["id"]) == rule_id), None)
        ver = bump_sync_version(conn)
    response.headers["X-Sync-Version"] = ver
    if lite:
        return {"ok": True, "rule": rule, "version": ver}
    return {"ok": True, "rule": rule, "rules": rules, "version": ver}


@app.delete("/api/integrations/auto-tick-rules/{rule_id}")
def delete_auto_tick_rule_api(
    rule_id: int,
    response: Response,
    lite: bool = Query(default=False),
) -> dict[str, Any]:
    with get_conn() as conn:
        conn.execute("DELETE FROM auto_tick_rules WHERE id = ?", (rule_id,))
        ver = bump_sync_version(conn)
    response.headers["X-Sync-Version"] = ver
    if lite:
        return {"ok": True, "id": rule_id, "version": ver}
    return {"ok": True, "id": rule_id, "version": ver}


@app.get("/api/companion-latest")
def api_companion_latest() -> dict[str, Any]:
    with get_conn() as conn:
        cap = get_latest_companion_capture(conn)
    return {"ok": True, "capture": cap}


@app.post("/api/companion/{capture_id}/advise")
async def api_companion_advise(capture_id: int, payload: CompanionAdviseRequest) -> dict[str, Any]:
    ds = validate_date(payload.date)
    try:
        res = await asyncio.to_thread(advise_on_companion_capture, capture_id, ds)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=500, detail=f"Companion advice error: {exc}") from exc

    saved_msg = None
    if payload.save_to_chat and res.get("advice"):
        cap = res["capture"]
        header = f"📄 **Companion Loaded:** {cap.get('title') or 'Shared Page'}"
        if cap.get("url"):
            header += f"\n🔗 {cap['url']}"
        saved_msg = save_chat_message(ds, "assistant", f"{header}\n\n{res['advice']}", [], room="reader")
    return {"ok": True, **res, "assistant_message": saved_msg}


@app.get("/api/watcher")
def api_watcher_list() -> dict[str, Any]:
    with get_conn() as conn:
        return {"ok": True, "sites": get_watched_sites(conn), "sentinel": get_sentinel_state(conn)}


@app.post("/api/watcher")
async def api_watcher_add(payload: WatchedSiteCreate) -> dict[str, Any]:
    ds = validate_date(payload.date)
    url = payload.url.strip()
    if not url.startswith(("http://", "https://")):
        raise HTTPException(status_code=400, detail="URL must start with http:// or https://")
    name = payload.name.strip()[:140]
    with get_conn() as conn:
        cur = conn.execute(
            "INSERT INTO watched_sites (name, url, enabled, last_status) VALUES (?, ?, 1, 'Pending')",
            (name, url),
        )
        site_id = int(cur.lastrowid) if cur.lastrowid else 0
    if site_id > 0:
        try:
            await asyncio.to_thread(check_watched_site, site_id)
        except Exception as exc:
            with get_conn() as conn:
                conn.execute("UPDATE watched_sites SET last_status = ? WHERE id = ?", (f"Init error: {str(exc)[:80]}", site_id))
    return {"ok": True, "id": site_id, "today": get_today_snapshot(ds)}


@app.post("/api/watcher/{site_id}/check")
async def api_watcher_check_one(site_id: int, date_param: str | None = Query(default=None, alias="date")) -> dict[str, Any]:
    ds = validate_date(date_param)
    try:
        res = await asyncio.to_thread(check_watched_site, site_id)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=400, detail=f"Watcher check error: {exc}") from exc
    return {"ok": True, "result": res, "today": get_today_snapshot(ds)}


@app.post("/api/watcher/check-all")
async def api_watcher_check_all(date_param: str | None = Query(default=None, alias="date")) -> dict[str, Any]:
    ds = validate_date(date_param)
    res = await asyncio.to_thread(run_web_watcher_cycle)
    return {**res, "today": get_today_snapshot(ds)}


@app.delete("/api/watcher/{site_id}")
def api_watcher_delete(
    site_id: int,
    response: Response,
    date_param: str | None = Query(default=None, alias="date"),
    lite: bool = Query(default=False),
) -> dict[str, Any]:
    ds = validate_date(date_param)
    with get_conn() as conn:
        conn.execute("DELETE FROM watched_sites WHERE id = ?", (site_id,))
        ver = bump_sync_version(conn)
    response.headers["X-Sync-Version"] = ver
    if lite:
        return {"ok": True, "id": site_id, "version": ver}
    return {"ok": True, "today": get_today_snapshot(ds)}


@app.post("/api/sentinel/scan")
async def sentinel_scan_now(date_param: str | None = Query(default=None, alias="date")) -> dict[str, Any]:
    ds = validate_date(date_param)
    result = await asyncio.to_thread(run_email_sentinel_cycle)
    return {**result, "today": get_today_snapshot(ds)}


@app.post("/api/sentinel/evaluate-sample")
async def sentinel_evaluate_sample(payload: SampleEmailTest) -> dict[str, Any]:
    ds = validate_date(payload.date)
    msg_id = f"sample-{int(time.time() * 1000)}-{secrets.token_hex(3)}"
    res = await asyncio.to_thread(
        process_email_record,
        msg_id,
        payload.subject.strip(),
        payload.sender.strip(),
        ds,
        payload.body_preview.strip(),
        ds,
    )
    return {"ok": True, **res, "today": get_today_snapshot(ds)}


@app.post("/api/sentinel/test-push")
def sentinel_test_push() -> dict[str, Any]:
    sent, total, msg = send_web_push_to_all(
        "Jarvis Smart Email Sentinel",
        "Native Web Push is connected! You will receive lock-screen alerts for grade releases & programme changes.",
        url="/",
        tag="jarvis-test-push",
    )
    if total == 0:
        raise HTTPException(status_code=400, detail="No subscribed devices yet. Enable Push Notifications first.")
    return {"ok": sent > 0, "sent": sent, "total": total, "detail": msg}


@app.post("/api/sentinel/alerts/{alert_id}/dismiss")
def sentinel_dismiss_alert(
    alert_id: int,
    response: Response,
    date_param: str | None = Query(default=None, alias="date"),
    lite: bool = Query(default=False),
) -> dict[str, Any]:
    ds = validate_date(date_param)
    with get_conn() as conn:
        conn.execute("UPDATE email_alerts SET dismissed = 1 WHERE id = ?", (alert_id,))
        ver = bump_sync_version(conn)
    response.headers["X-Sync-Version"] = ver
    if lite:
        return {"ok": True, "id": alert_id, "version": ver}
    return {"ok": True, "today": get_today_snapshot(ds)}


@app.post("/api/sentinel/alerts/{alert_id}/add-to-plan")
def sentinel_add_alert_to_plan(
    alert_id: int,
    response: Response,
    date_param: str | None = Query(default=None, alias="date"),
    lite: bool = Query(default=False),
) -> dict[str, Any]:
    ds = validate_date(date_param)
    with get_conn() as conn:
        row = conn.execute("SELECT * FROM email_alerts WHERE id = ?", (alert_id,)).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="Alert not found")
        task_title = (row["action_title"] or row["subject"] or "Academic Update")[:140]
        task_date = row["action_date"] if (row["action_date"] and DATE_RE.match(row["action_date"])) else ds
        task_time = row["action_time"] or "09:00"
        max_order = conn.execute("SELECT COALESCE(MAX(sort_order), 0) FROM tasks WHERE date = ?", (task_date,)).fetchone()[0]
        cur = conn.execute(
            """
            INSERT INTO tasks (date, title, scheduled_time, duration_min, category, sort_order, importance, deadline_date, progress_pct)
            VALUES (?, ?, ?, 45, 'focus', ?, 8, ?, 0)
            """,
            (task_date, task_title, task_time, int(max_order) + 1, task_date),
        )
        new_tid = int(cur.lastrowid) if cur.lastrowid else 0
        conn.execute("UPDATE email_alerts SET added_to_plan = 1 WHERE id = ?", (alert_id,))
        ver = bump_sync_version(conn)
    response.headers["X-Sync-Version"] = ver
    if lite:
        return {"ok": True, "task_id": new_tid, "version": ver}
    return {"ok": True, "today": get_today_snapshot(ds)}


# ---- Workouts, Progression & Body Weight ----

class BodyWeightUpdate(BaseModel):
    date: str | None = None
    weight_kg: float = Field(ge=25, le=350)


@app.get("/api/workouts/progression")
def workout_progression(exercise: str | None = Query(default=None)) -> dict[str, Any]:
    return get_exercise_progression(exercise)


@app.put("/api/body-weight")
def upsert_body_weight(
    payload: BodyWeightUpdate,
    response: Response,
    lite: bool = Query(default=False),
) -> dict[str, Any]:
    ds = validate_date(payload.date)
    wt = round(payload.weight_kg, 1)
    with get_conn() as conn:
        conn.execute(
            """
            INSERT INTO body_weight_logs (date, weight_kg, updated_at)
            VALUES (?, ?, datetime('now'))
            ON CONFLICT(date) DO UPDATE SET weight_kg = excluded.weight_kg, updated_at = datetime('now')
            """,
            (ds, wt),
        )
        ver = bump_sync_version(conn)
    response.headers["X-Sync-Version"] = ver
    if lite:
        return {"ok": True, "weight_kg": wt, "date": ds, "version": ver}
    return {"ok": True, "today": get_today_snapshot(ds), "progression": get_exercise_progression()}


@app.post("/api/workouts")
def create_workout(payload: WorkoutCreate, response: Response, lite: bool = Query(default=False)) -> dict[str, Any]:
    ds = validate_date(payload.date)
    with get_conn() as conn:
        cur = conn.execute(
            "INSERT INTO workouts (date, exercise, sets, reps, weight_kg, notes) VALUES (?, ?, ?, ?, ?, ?)",
            (ds, payload.exercise.strip(), payload.sets, payload.reps, round(payload.weight_kg, 1), payload.notes.strip()),
        )
        new_id = int(cur.lastrowid) if cur.lastrowid else 0
        ver = bump_sync_version(conn)
    response.headers["X-Sync-Version"] = ver
    if lite:
        return {"ok": True, "id": new_id, "version": ver}
    return get_today_snapshot(ds)


@app.put("/api/workouts/templates/{template_id}")
def update_workout_template(
    template_id: int,
    payload: TemplateUpdate,
    response: Response,
    date_param: str | None = Query(default=None, alias="date"),
    lite: bool = Query(default=False),
) -> dict[str, Any]:
    ds = validate_date(date_param)
    with get_conn() as conn:
        row = conn.execute("SELECT name FROM workout_templates WHERE id = ?", (template_id,)).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="Workout template not found")
        exercises_data = [
            {
                "exercise": ex.exercise.strip(),
                "sets": ex.sets,
                "reps": ex.reps,
                "weight_kg": round(ex.weight_kg, 1),
                "notes": ex.notes.strip(),
            }
            for ex in payload.exercises
        ]
        new_name = payload.name.strip() if payload.name else row["name"]
        conn.execute(
            "UPDATE workout_templates SET name = ?, exercises_json = ? WHERE id = ?",
            (new_name, json.dumps(exercises_data, ensure_ascii=False), template_id),
        )
        ver = bump_sync_version(conn)
    response.headers["X-Sync-Version"] = ver
    if lite:
        return {"ok": True, "id": template_id, "version": ver}
    return get_today_snapshot(ds)


@app.post("/api/workouts/bulk")
def create_workouts_bulk(
    payload: BulkWorkoutCreate,
    response: Response,
    lite: bool = Query(default=False),
) -> dict[str, Any]:
    ds = validate_date(payload.date)
    ids: list[int] = []
    with get_conn() as conn:
        for ex in payload.exercises:
            cur = conn.execute(
                "INSERT INTO workouts (date, exercise, sets, reps, weight_kg, notes) VALUES (?, ?, ?, ?, ?, ?)",
                (
                    ds,
                    ex.exercise.strip(),
                    ex.sets,
                    ex.reps,
                    round(ex.weight_kg, 1),
                    (ex.notes.strip() or payload.split_name.strip())[:160],
                ),
            )
            ids.append(int(cur.lastrowid) if cur.lastrowid else 0)
        ver = bump_sync_version(conn)
    response.headers["X-Sync-Version"] = ver
    if lite:
        return {"ok": True, "ids": ids, "version": ver}
    return get_today_snapshot(ds)


@app.post("/api/workouts/templates/{template_id}/apply")
def apply_workout_template(
    template_id: int,
    payload: TemplateApply,
    response: Response,
    lite: bool = Query(default=False),
) -> dict[str, Any]:
    ds = validate_date(payload.date)
    ids: list[int] = []
    with get_conn() as conn:
        row = conn.execute(
            "SELECT name, exercises_json FROM workout_templates WHERE id = ?", (template_id,)
        ).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="Workout template not found")
        if payload.exercises:
            exercises = [
                {
                    "exercise": ex.exercise.strip(),
                    "sets": ex.sets,
                    "reps": ex.reps,
                    "weight_kg": round(ex.weight_kg, 1),
                    "notes": ex.notes.strip(),
                }
                for ex in payload.exercises
            ]
        else:
            exercises = json.loads(row["exercises_json"] or "[]")
        for ex in exercises:
            cur = conn.execute(
                "INSERT INTO workouts (date, exercise, sets, reps, weight_kg, notes) VALUES (?, ?, ?, ?, ?, ?)",
                (
                    ds,
                    str(ex.get("exercise", "Exercise"))[:80],
                    int(ex.get("sets", 3)),
                    int(ex.get("reps", 10)),
                    round(float(ex.get("weight_kg", 0)), 1),
                    str(ex.get("notes") or row["name"])[:160],
                ),
            )
            ids.append(int(cur.lastrowid) if cur.lastrowid else 0)
        ver = bump_sync_version(conn)
    response.headers["X-Sync-Version"] = ver
    if lite:
        return {"ok": True, "ids": ids, "version": ver}
    return get_today_snapshot(ds)


@app.post("/api/workouts/ai-progression")
async def workout_ai_progression(date_param: str | None = Query(default=None, alias="date")) -> dict[str, Any]:
    ds = validate_date(date_param)
    try:
        insight = await asyncio.to_thread(generate_workout_progression_advice, ds)
    except RuntimeError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    return {"ok": True, "workout_insight": insight, "today": get_today_snapshot(ds)}


@app.delete("/api/workouts/{workout_id}")
def delete_workout(
    workout_id: int,
    response: Response,
    date_param: str | None = Query(default=None, alias="date"),
    lite: bool = Query(default=False),
) -> dict[str, Any]:
    with get_conn() as conn:
        row = conn.execute("SELECT date FROM workouts WHERE id = ?", (workout_id,)).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="Workout not found")
        conn.execute("DELETE FROM workouts WHERE id = ?", (workout_id,))
        ver = bump_sync_version(conn)
        ds = validate_date(date_param) if date_param else row["date"]
    response.headers["X-Sync-Version"] = ver
    if lite:
        return {"ok": True, "id": workout_id, "version": ver}
    return get_today_snapshot(ds)


# ---- Nutrition & Water ----

@app.post("/api/nutrition")
def create_nutrition(payload: NutritionCreate, response: Response, lite: bool = Query(default=False)) -> dict[str, Any]:
    ds = validate_date(payload.date)
    with get_conn() as conn:
        cur = conn.execute(
            "INSERT INTO nutrition_logs (date, name, meal, calories, protein_g, carbs_g, fat_g) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                ds,
                payload.name.strip(),
                payload.meal,
                payload.calories,
                round(payload.protein_g, 1),
                round(payload.carbs_g, 1),
                round(payload.fat_g, 1),
            ),
        )
        new_id = int(cur.lastrowid) if cur.lastrowid else 0
        ver = bump_sync_version(conn)
    response.headers["X-Sync-Version"] = ver
    if lite:
        return {"ok": True, "id": new_id, "version": ver}
    return get_today_snapshot(ds)


@app.delete("/api/nutrition/{log_id}")
def delete_nutrition(
    log_id: int,
    response: Response,
    date_param: str | None = Query(default=None, alias="date"),
    lite: bool = Query(default=False),
) -> dict[str, Any]:
    with get_conn() as conn:
        row = conn.execute("SELECT date FROM nutrition_logs WHERE id = ?", (log_id,)).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="Nutrition log not found")
        conn.execute("DELETE FROM nutrition_logs WHERE id = ?", (log_id,))
        ver = bump_sync_version(conn)
        ds = validate_date(date_param) if date_param else row["date"]
    response.headers["X-Sync-Version"] = ver
    if lite:
        return {"ok": True, "id": log_id, "version": ver}
    return get_today_snapshot(ds)


@app.post("/api/water")
def create_water(payload: WaterCreate, response: Response, lite: bool = Query(default=False)) -> dict[str, Any]:
    ds = validate_date(payload.date)
    with get_conn() as conn:
        cur = conn.execute("INSERT INTO water_logs (date, amount_ml) VALUES (?, ?)", (ds, payload.amount_ml))
        new_id = int(cur.lastrowid) if cur.lastrowid else 0
        ver = bump_sync_version(conn)
    response.headers["X-Sync-Version"] = ver
    if lite:
        return {"ok": True, "id": new_id, "version": ver}
    return get_today_snapshot(ds)


@app.delete("/api/water/{log_id}")
def delete_water(
    log_id: int,
    response: Response,
    date_param: str | None = Query(default=None, alias="date"),
    lite: bool = Query(default=False),
) -> dict[str, Any]:
    with get_conn() as conn:
        row = conn.execute("SELECT date FROM water_logs WHERE id = ?", (log_id,)).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="Water log not found")
        conn.execute("DELETE FROM water_logs WHERE id = ?", (log_id,))
        ver = bump_sync_version(conn)
        ds = validate_date(date_param) if date_param else row["date"]
    response.headers["X-Sync-Version"] = ver
    if lite:
        return {"ok": True, "id": log_id, "version": ver}
    return get_today_snapshot(ds)


# ---- Study Sessions & Selectable Practice Progression ----

@app.post("/api/study")
def create_study_log(payload: StudyCreate, response: Response, lite: bool = Query(default=False)) -> dict[str, Any]:
    ds = validate_date(payload.date)
    with get_conn() as conn:
        cur = conn.execute(
            "INSERT INTO study_logs (date, subject, duration_min, focus_rating, notes) VALUES (?, ?, ?, ?, ?)",
            (ds, payload.subject.strip(), payload.duration_min, payload.focus_rating, payload.notes.strip()),
        )
        new_id = int(cur.lastrowid) if cur.lastrowid else 0
        ver = bump_sync_version(conn)
    response.headers["X-Sync-Version"] = ver
    if lite:
        return {"ok": True, "id": new_id, "version": ver}
    return get_today_snapshot(ds)


@app.delete("/api/study/{study_id}")
def delete_study_log(
    study_id: int,
    response: Response,
    date_param: str | None = Query(default=None, alias="date"),
    lite: bool = Query(default=False),
) -> dict[str, Any]:
    with get_conn() as conn:
        row = conn.execute("SELECT date FROM study_logs WHERE id = ?", (study_id,)).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="Study log not found")
        conn.execute("DELETE FROM study_logs WHERE id = ?", (study_id,))
        ver = bump_sync_version(conn)
        ds = validate_date(date_param) if date_param else row["date"]
    response.headers["X-Sync-Version"] = ver
    if lite:
        return {"ok": True, "id": study_id, "version": ver}
    return get_today_snapshot(ds)


@app.get("/api/practice/progression")
def practice_progression(skill: str | None = Query(default=None)) -> dict[str, Any]:
    return get_practice_progression(skill)


@app.post("/api/practice/skills")
def create_practice_skill(
    payload: PracticeSkillCreate,
    response: Response,
    date_param: str | None = Query(default=None, alias="date"),
    lite: bool = Query(default=False),
) -> dict[str, Any]:
    ds = validate_date(date_param)
    name = payload.name.strip()
    unit = payload.metric_unit.strip() or "score"
    with get_conn() as conn:
        conn.execute(
            """
            INSERT INTO practice_skills (name, metric_unit, target_label)
            VALUES (?, ?, ?)
            ON CONFLICT(name) DO UPDATE SET metric_unit = excluded.metric_unit
            """,
            (name, unit, payload.target_label.strip()),
        )
        row = conn.execute("SELECT id, name, metric_unit, target_label FROM practice_skills WHERE name = ?", (name,)).fetchone()
        skill_obj = dict(row) if row else {"id": 0, "name": name, "metric_unit": unit, "target_label": payload.target_label.strip()}
        ver = bump_sync_version(conn)
    response.headers["X-Sync-Version"] = ver
    if lite:
        return {"ok": True, "skill": skill_obj, "id": skill_obj["id"], "version": ver}
    return {"ok": True, "today": get_today_snapshot(ds), "progression": get_practice_progression(name)}


@app.post("/api/practice/logs")
def create_practice_log(payload: PracticeLogCreate, response: Response, lite: bool = Query(default=False)) -> dict[str, Any]:
    ds = validate_date(payload.date)
    sname = payload.skill_name.strip()
    unit = payload.metric_unit.strip() or "score"
    with get_conn() as conn:
        row = conn.execute("SELECT id, name, metric_unit FROM practice_skills WHERE lower(name) = lower(?)", (sname,)).fetchone()
        if row is None:
            cur = conn.execute(
                "INSERT INTO practice_skills (name, metric_unit) VALUES (?, ?)",
                (sname, unit),
            )
            skill_id = int(cur.lastrowid)
            canonical = sname
        else:
            skill_id = int(row["id"])
            canonical = row["name"]
            if not payload.metric_unit.strip():
                unit = row["metric_unit"]
        cur = conn.execute(
            """
            INSERT INTO practice_logs (skill_id, skill_name, date, duration_min, metric_value, metric_unit, notes)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (skill_id, canonical, ds, payload.duration_min, round(float(payload.metric_value), 2), unit, payload.notes.strip()),
        )
        new_id = int(cur.lastrowid) if cur.lastrowid else 0
        ver = bump_sync_version(conn)
    response.headers["X-Sync-Version"] = ver
    if lite:
        return {"ok": True, "id": new_id, "skill_name": canonical, "metric_unit": unit, "version": ver}
    return {"ok": True, "today": get_today_snapshot(ds), "progression": get_practice_progression(canonical)}


@app.delete("/api/practice/logs/{log_id}")
def delete_practice_log(
    log_id: int,
    response: Response,
    date_param: str | None = Query(default=None, alias="date"),
    lite: bool = Query(default=False),
) -> dict[str, Any]:
    with get_conn() as conn:
        row = conn.execute("SELECT date, skill_name FROM practice_logs WHERE id = ?", (log_id,)).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="Practice log not found")
        conn.execute("DELETE FROM practice_logs WHERE id = ?", (log_id,))
        ver = bump_sync_version(conn)
        ds = validate_date(date_param) if date_param else row["date"]
        sname = row["skill_name"]
    response.headers["X-Sync-Version"] = ver
    if lite:
        return {"ok": True, "id": log_id, "version": ver}
    return {"ok": True, "today": get_today_snapshot(ds), "progression": get_practice_progression(sname)}


# ---- Mood, Sleep & Energy Check-ins ----

@app.put("/api/checkin")
def upsert_checkin(payload: CheckinUpdate, response: Response, lite: bool = Query(default=False)) -> dict[str, Any]:
    ds = validate_date(payload.date)
    with get_conn() as conn:
        conn.execute(
            """
            INSERT INTO checkins (date, mood, energy, sleep_hours, sleep_quality, journal, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, datetime('now'))
            ON CONFLICT(date) DO UPDATE SET
                mood = excluded.mood,
                energy = excluded.energy,
                sleep_hours = excluded.sleep_hours,
                sleep_quality = excluded.sleep_quality,
                journal = excluded.journal,
                updated_at = datetime('now')
            """,
            (ds, payload.mood, payload.energy, round(payload.sleep_hours, 1), payload.sleep_quality, payload.journal.strip()),
        )
        ver = bump_sync_version(conn)
    response.headers["X-Sync-Version"] = ver
    if lite:
        return {"ok": True, "date": ds, "version": ver}
    return get_today_snapshot(ds)


# ---- Long-Term Plans & Goals ----

@app.post("/api/goals-plan")
def create_goal(
    payload: GoalCreate,
    response: Response,
    date_param: str | None = Query(default=None, alias="date"),
    lite: bool = Query(default=False),
) -> dict[str, Any]:
    ds = validate_date(date_param)
    step_ids: list[int] = []
    with get_conn() as conn:
        cur = conn.execute(
            "INSERT INTO goals (title, category, timeframe, due_date, notes) VALUES (?, ?, ?, ?, ?)",
            (payload.title.strip(), payload.category, payload.timeframe, payload.due_date.strip(), payload.notes.strip()),
        )
        gid = int(cur.lastrowid)
        for i, st in enumerate(payload.steps, start=1):
            st_clean = st.strip()[:140]
            if st_clean:
                scur = conn.execute(
                    "INSERT INTO goal_steps (goal_id, title, completed, sort_order) VALUES (?, ?, 0, ?)",
                    (gid, st_clean, i),
                )
                step_ids.append(int(scur.lastrowid) if scur.lastrowid else 0)
        ver = bump_sync_version(conn)
    response.headers["X-Sync-Version"] = ver
    if lite:
        return {"ok": True, "id": gid, "step_ids": step_ids, "version": ver}
    return get_today_snapshot(ds)


@app.delete("/api/goals-plan/{goal_id}")
def delete_goal(
    goal_id: int,
    response: Response,
    date_param: str | None = Query(default=None, alias="date"),
    lite: bool = Query(default=False),
) -> dict[str, Any]:
    ds = validate_date(date_param)
    with get_conn() as conn:
        conn.execute("UPDATE goals SET archived = 1 WHERE id = ?", (goal_id,))
        ver = bump_sync_version(conn)
    response.headers["X-Sync-Version"] = ver
    if lite:
        return {"ok": True, "id": goal_id, "version": ver}
    return get_today_snapshot(ds)


@app.post("/api/goals-plan/{goal_id}/steps")
def add_goal_step(
    goal_id: int,
    payload: GoalStepCreate,
    response: Response,
    date_param: str | None = Query(default=None, alias="date"),
    lite: bool = Query(default=False),
) -> dict[str, Any]:
    ds = validate_date(date_param)
    with get_conn() as conn:
        if not conn.execute("SELECT id FROM goals WHERE id = ? AND archived = 0", (goal_id,)).fetchone():
            raise HTTPException(status_code=404, detail="Goal not found")
        max_o = conn.execute("SELECT COALESCE(MAX(sort_order), 0) FROM goal_steps WHERE goal_id = ?", (goal_id,)).fetchone()[0]
        cur = conn.execute(
            "INSERT INTO goal_steps (goal_id, title, completed, sort_order) VALUES (?, ?, 0, ?)",
            (goal_id, payload.title.strip(), max_o + 1),
        )
        sid = int(cur.lastrowid) if cur.lastrowid else 0
        ver = bump_sync_version(conn)
    response.headers["X-Sync-Version"] = ver
    if lite:
        return {"ok": True, "id": sid, "version": ver}
    return get_today_snapshot(ds)


@app.patch("/api/goal-steps/{step_id}")
def update_goal_step(
    step_id: int,
    payload: GoalStepUpdate,
    response: Response,
    date_param: str | None = Query(default=None, alias="date"),
    lite: bool = Query(default=False),
) -> dict[str, Any]:
    ds = validate_date(date_param)
    with get_conn() as conn:
        row = conn.execute("SELECT * FROM goal_steps WHERE id = ?", (step_id,)).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="Step not found")
        if payload.completed is not None:
            conn.execute("UPDATE goal_steps SET completed = ? WHERE id = ?", (1 if payload.completed else 0, step_id))
        if payload.title is not None:
            conn.execute("UPDATE goal_steps SET title = ? WHERE id = ?", (payload.title.strip(), step_id))
        ver = bump_sync_version(conn)
    response.headers["X-Sync-Version"] = ver
    if lite:
        return {"ok": True, "id": step_id, "version": ver}
    return get_today_snapshot(ds)


@app.delete("/api/goal-steps/{step_id}")
def delete_goal_step(
    step_id: int,
    response: Response,
    date_param: str | None = Query(default=None, alias="date"),
    lite: bool = Query(default=False),
) -> dict[str, Any]:
    ds = validate_date(date_param)
    with get_conn() as conn:
        conn.execute("DELETE FROM goal_steps WHERE id = ?", (step_id,))
        ver = bump_sync_version(conn)
    response.headers["X-Sync-Version"] = ver
    if lite:
        return {"ok": True, "id": step_id, "version": ver}
    return get_today_snapshot(ds)


# ---- AI Coach Chat Rooms (Coach, Reader, Planner) ----

@app.get("/api/chat")
def list_chat(
    date_param: str | None = Query(default=None, alias="date"),
    room: Literal["coach", "reader", "planner"] = Query(default="coach"),
) -> dict[str, Any]:
    ds = validate_date(date_param)
    return {"date": ds, "room": room, "messages": get_chat_history(ds, room=room)}


@app.post("/api/chat")
async def send_chat(payload: ChatRequest) -> dict[str, Any]:
    ds = validate_date(payload.date)
    room = payload.room
    user_text = payload.message.strip()
    img_data = (payload.image_data or "").strip()
    if img_data and not img_data.startswith("data:image/"):
        raise HTTPException(status_code=400, detail="Invalid image_data URL")
    if not user_text and not img_data:
        raise HTTPException(status_code=400, detail="Message or image attachment is required")
    display_text = user_text or "Analyze this screenshot / photo."
    user_msg = save_chat_message(ds, "user", display_text, [], room=room, image_data=img_data)

    try:
        reply, applied = await asyncio.to_thread(call_openjarvis_coach, display_text, ds, room, img_data)
    except Exception as exc:  # noqa: BLE001
        err_text = f"OpenRouter / Coach Error: {exc}"
        assistant_msg = save_chat_message(ds, "assistant", err_text, [], room=room)
        try:
            today_snap = get_today_snapshot(ds)
        except Exception:
            today_snap = None
        return {
            "ok": False,
            "room": room,
            "error": str(exc),
            "user_message": user_msg,
            "assistant_message": assistant_msg,
            "today": today_snap,
        }

    assistant_msg = save_chat_message(ds, "assistant", reply, applied, room=room)
    return {
        "ok": True,
        "room": room,
        "user_message": user_msg,
        "assistant_message": assistant_msg,
        "today": get_today_snapshot(ds),
    }


@app.delete("/api/chat")
def clear_chat(
    response: Response,
    date_param: str | None = Query(default=None, alias="date"),
    room: Literal["coach", "reader", "planner"] = Query(default="coach"),
) -> dict[str, Any]:
    ds = validate_date(date_param)
    with get_conn() as conn:
        conn.execute("DELETE FROM chat_messages WHERE date = ? AND room = ?", (ds, room))
        ver = bump_sync_version(conn)
    response.headers["X-Sync-Version"] = ver
    return {"ok": True, "date": ds, "room": room, "version": ver}


@app.get("/api/widget-summary")
def widget_summary(
    request: Request,
    token: str = Query(default=""),
    date_param: str | None = Query(default=None, alias="date"),
) -> dict[str, Any]:
    auth_hdr = request.headers.get("authorization", "")
    bearer = auth_hdr[7:].strip() if auth_hdr.lower().startswith("bearer ") else ""
    supplied = (token or request.headers.get("x-jarvis-token") or bearer or "").strip()
    cookie_tok = request.cookies.get(COOKIE_NAME)

    valid_tok = bool(supplied) and (
        hmac.compare_digest(supplied.encode("utf-8"), APP_PASSWORD.encode("utf-8"))
        or (bool(JARVIS_TOKEN) and hmac.compare_digest(supplied.encode("utf-8"), JARVIS_TOKEN.encode("utf-8")))
    )
    if not valid_tok and not _verify_session_token(cookie_tok):
        raise HTTPException(status_code=401, detail="Invalid widget token")

    ds = validate_date(date_param)
    snap = get_today_snapshot(ds)
    summary = snap.get("summary") or {}
    settings = snap.get("settings") or {}
    tasks = snap.get("tasks") or []

    letter_grade = str(summary.get("letter_grade") or "B").strip() or "B"

    pending = [t for t in tasks if not t.get("completed")]
    pending.sort(key=lambda t: (0 if (t.get("scheduled_time") or "").strip() else 1, (t.get("scheduled_time") or "99:99"), int(t.get("sort_order") or 0)))
    if pending:
        nxt = pending[0]
        stime = str(nxt.get("scheduled_time") or "").strip()
        stitle = str(nxt.get("title") or "Task").strip()
        next_scheduled_task = f"{stime} {stitle}".strip() if stime else stitle
    else:
        next_scheduled_task = "All clear"

    protein_goal = float(settings.get("protein_goal") or 140)
    protein_done = float(summary.get("protein_g") or 0)
    remaining_protein_g = max(0, int(round(protein_goal - protein_done)))

    habits_done = int(summary.get("habits_done") or 0)
    habits_total = int(summary.get("habits_total") or 0)
    completed_habits_count = f"{habits_done}/{habits_total}"

    return {
        "ok": True,
        "date": ds,
        "letter_grade": letter_grade,
        "next_scheduled_task": next_scheduled_task,
        "remaining_protein_g": remaining_protein_g,
        "completed_habits_count": completed_habits_count,
    }


# Static frontend
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


@app.get("/sw.js")
def serve_sw() -> FileResponse:
    return FileResponse(
        STATIC_DIR / "sw.js",
        media_type="application/javascript",
        headers={"Service-Worker-Allowed": "/", "Cache-Control": "no-cache"},
    )


@app.get("/manifest.json")
def serve_manifest() -> FileResponse:
    return FileResponse(STATIC_DIR / "manifest.json", media_type="application/manifest+json")


@app.get("/download/jarvis-app.zip")
def download_zip() -> FileResponse:
    zip_path = BASE_DIR.parent / "jarvis-app.zip"
    if not zip_path.exists():
        raise HTTPException(status_code=404, detail="Archive not found")
    return FileResponse(
        zip_path,
        media_type="application/zip",
        filename="jarvis-app.zip",
        headers={"Cache-Control": "no-store"},
    )


@app.get("/download/jarvis-fixed.zip")
def download_fixed_zip() -> FileResponse:
    zip_path = BASE_DIR.parent / "jarvis-fixed.zip"
    if not zip_path.exists():
        raise HTTPException(status_code=404, detail="Archive not found")
    return FileResponse(
        zip_path,
        media_type="application/zip",
        filename="jarvis-fixed.zip",
        headers={"Cache-Control": "no-store"},
    )


@app.get("/download/jarvis-fast.zip")
def download_fast_zip() -> FileResponse:
    zip_path = BASE_DIR.parent / "jarvis-fast.zip"
    if not zip_path.exists():
        raise HTTPException(status_code=404, detail="Archive not found")
    return FileResponse(
        zip_path,
        media_type="application/zip",
        filename="jarvis-fast.zip",
        headers={"Cache-Control": "no-store"},
    )


@app.get("/download/jarvis-instant.zip")
def download_instant_zip() -> FileResponse:
    zip_path = BASE_DIR.parent / "jarvis-instant.zip"
    if not zip_path.exists():
        raise HTTPException(status_code=404, detail="Archive not found")
    return FileResponse(
        zip_path,
        media_type="application/zip",
        filename="jarvis-instant.zip",
        headers={"Cache-Control": "no-store"},
    )


@app.get("/download/jarvis-coach-fix.zip")
def download_coach_fix_zip() -> FileResponse:
    zip_path = BASE_DIR.parent / "jarvis-coach-fix.zip"
    if not zip_path.exists():
        raise HTTPException(status_code=404, detail="Archive not found")
    return FileResponse(
        zip_path,
        media_type="application/zip",
        filename="jarvis-coach-fix.zip",
        headers={"Cache-Control": "no-store"},
    )


@app.get("/download/jarvis-coach-v2.zip")
def download_coach_v2_zip() -> FileResponse:
    zip_path = BASE_DIR.parent / "jarvis-coach-v2.zip"
    if not zip_path.exists():
        raise HTTPException(status_code=404, detail="Archive not found")
    return FileResponse(
        zip_path,
        media_type="application/zip",
        filename="jarvis-coach-v2.zip",
        headers={"Cache-Control": "no-store"},
    )


@app.get("/download/jarvis-final-release.zip")
def download_final_release_zip() -> FileResponse:
    zip_path = BASE_DIR.parent / "jarvis-final-release.zip"
    if not zip_path.exists():
        raise HTTPException(status_code=404, detail="Archive not found")
    return FileResponse(
        zip_path,
        media_type="application/zip",
        filename="jarvis-final-release.zip",
        headers={"Cache-Control": "no-store"},
    )


@app.get("/download/coach.py")
def download_coach_py() -> FileResponse:
    coach_path = BASE_DIR / "coach.py"
    if not coach_path.exists():
        raise HTTPException(status_code=404, detail="coach.py not found")
    return FileResponse(
        coach_path,
        media_type="text/x-python",
        filename="coach.py",
        headers={"Cache-Control": "no-store"},
    )


@app.get("/")
def serve_index() -> FileResponse:
    return FileResponse(STATIC_DIR / "index.html")
