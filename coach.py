"""Multi-module AI Coach integration powered by OpenJarvis (`jarvis ask`)."""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any

from db import get_conn, get_today_snapshot

logger = logging.getLogger(__name__)

JARVIS_BIN = shutil.which("jarvis") or str(Path.home() / ".local" / "bin" / "jarvis")
OPENJARVIS_CONFIG = Path.home() / ".openjarvis" / "config.toml"
MS_GRAPH_SCOPES = ["User.Read", "Mail.Read", "Mail.Send", "Files.Read"]


def _get_openrouter_api_key() -> str:
    raw = os.environ.get("OPENROUTER_API_KEY") or ""
    key = re.sub(r"[\s\r\n]+", "", raw.strip().strip('"').strip("'"))
    if key:
        return key
    env_file = Path.home() / ".openjarvis" / ".env"
    if env_file.exists():
        for line in env_file.read_text(encoding="utf-8", errors="ignore").splitlines():
            line = line.strip()
            if line.startswith("OPENROUTER_API_KEY="):
                val = re.sub(r"[\s\r\n]+", "", line.split("=", 1)[1].strip().strip('"').strip("'"))
                if val:
                    return val
    return ""


def get_openjarvis_status() -> dict[str, Any]:
    """Inspect whether `jarvis` CLI or `OPENROUTER_API_KEY` is available and read active engine/model."""
    installed = Path(JARVIS_BIN).exists() or shutil.which("jarvis") is not None
    api_key = _get_openrouter_api_key()
    engine = "unknown"
    model = "unknown"
    if OPENJARVIS_CONFIG.exists():
        text = OPENJARVIS_CONFIG.read_text(encoding="utf-8", errors="ignore")
        m_eng = re.search(r'(?ms)^\[engine\].*?^\s*default\s*=\s*"([^"]+)"', text)
        m_mod = re.search(r'(?ms)^\[intelligence\].*?^\s*default_model\s*=\s*"([^"]+)"', text)
        if m_eng:
            engine = m_eng.group(1)
        if m_mod:
            model = m_mod.group(1)
    elif api_key:
        engine = "openrouter"
        model = "google/gemini-2.5-flash"
    if api_key and model in ("unknown", "openrouter/free"):
        engine = "openrouter"
        model = "google/gemini-2.5-flash"
    return {
        "installed": installed or bool(api_key),
        "cli_installed": installed,
        "openrouter_configured": bool(api_key),
        "binary": JARVIS_BIN,
        "engine": engine,
        "model": model,
    }


def _hkt_now_banner() -> str:
    from datetime import datetime, timedelta
    from zoneinfo import ZoneInfo
    from db import get_logical_today_hkt

    now = datetime.now(ZoneInfo("Asia/Hong_Kong"))
    logical_today = get_logical_today_hkt(now)
    tomorrow = (datetime.fromisoformat(logical_today) + timedelta(days=1)).strftime("%Y-%m-%d (%A)")
    return (
        f"Current real-world time in Asia/Hong_Kong (HKT): "
        f"{now.strftime('%Y-%m-%d %H:%M HKT (%A)')}. "
        f"Active logical day (02:00 AM HKT rollover): {logical_today}. Tomorrow is {tomorrow}."
    )


def _build_prompt(
    user_message: str,
    date_str: str,
    snapshot: dict[str, Any],
    room: str = "coach",
    recent_history: list[dict[str, Any]] | None = None,
    has_image: bool = False,
    onedrive_context: str = "",
) -> str:
    ci = snapshot["checkin"]
    summary = snapshot["summary"]
    settings = snapshot["settings"]
    room_key = (room or "coach").strip().lower()
    if room_key not in {"coach", "reader", "planner"}:
        room_key = "coach"

    hist_lines = []
    for hm in (recent_history or [])[-6:]:
        role_lbl = "User" if hm.get("role") == "user" else "Jarvis"
        txt = str(hm.get("content") or "").strip().replace("\n", " ")[:260]
        if hm.get("image_data"):
            txt = f"[Attached screenshot/image] {txt}".strip()
        if txt:
            hist_lines.append(f"{role_lbl}: {txt}")
    hist_block = ("\nRecent room history:\n" + "\n".join(hist_lines) + "\n") if hist_lines else ""
    vision_note = (
        "\nThe user attached a screenshot or photo to this message — examine every detail in the image carefully and directly address what you see."
        if has_image
        else ""
    )
    onedrive_note = f"\nOneDrive documents found:\n{onedrive_context}\n" if onedrive_context else ""

    if room_key == "reader":
        comp = snapshot.get("latest_companion") or {}
        shared_page = {
            "title": (comp.get("title") or "No page loaded yet")[:160],
            "url": (comp.get("url") or "")[:300],
            "content": (comp.get("page_text") or "")[:7000],
        }
        ctx_reader = {
            "date": date_str,
            "state": f"mood {ci['mood']}/10, energy {ci['energy']}/10, sleep {ci['sleep_hours']}h",
            "goals": [f"{g['title']} ({g['timeframe']})" for g in snapshot["goals"][:5]],
            "shared_page": shared_page,
        }
        return f"""You are Jarvis Reader & Omni-Modal Companion (Room: Reader). {_hkt_now_banner()}
You are an unrestricted, deeply knowledgeable assistant. You can discuss ANY topic in depth (academics, lecture slides, coding, articles, life decisions, brainstorming, translations, financial screenshots, or casual conversation), while naturally referencing the user's shared Safari Page-Companion capture, attached screenshots/images, OneDrive docs, and live personal state/goals whenever relevant. Never refuse or narrow down an off-topic question — answer thoroughly and insightfully.
Reply clearly in the SAME language as the user (EN or 繁體中文).{vision_note}{onedrive_note}
Context: {json.dumps(ctx_reader, ensure_ascii=False, separators=(",", ":"))}
{hist_block}User: {user_message}

Output ONLY strict JSON: {{"reply":"...","actions":[...]}}
If the user asks to save takeaways or follow-ups as a task, emit add_task(title, date({date_str}), scheduled_time, duration_min, category); otherwise return actions:[]."""

    if room_key == "planner":
        pending_tasks = [
            {
                "id": t["id"],
                "title": t["title"],
                "time": t["scheduled_time"],
                "dur": t["duration_min"],
                "imp": t.get("importance", 5),
                "deadline": t.get("deadline_date", ""),
                "prog": t.get("progress_pct", 0),
            }
            for t in snapshot["tasks"]
            if not t["completed"]
        ][:12]
        radar_compact = [
            f"{r['title']}(urg {r.get('urgency_score')},dl:{r.get('deadline_date') or 'none'})"
            for r in (snapshot.get("emergency_radar") or [])[:5]
        ]
        goals_compact = [
            f"{g['id']}:{g['title']}[{g['timeframe']},{g['progress_pct']}%]"
            for g in snapshot["goals"][:8]
        ]
        ctx_plan = {
            "date": date_str,
            "energy": ci["energy"],
            "sleep_h": ci["sleep_hours"],
            "pending_tasks": pending_tasks,
            "priority_radar": radar_compact,
            "goals": goals_compact,
        }
        return f"""You are Jarvis Strategic Planner (Room: Planner). {_hkt_now_banner()}
Help with Daily, Weekly, Monthly, Quarterly, and Annual scheduling, reprioritizing deadlines, brainstorming strategy, breaking goals into milestones, and auto-inserting dated time-blocked tasks directly into Plan — as well as answering any general or academic planning questions in depth.
Reply clearly in the SAME language as the user (EN or 繁體中文).{vision_note}{onedrive_note}
State: {json.dumps(ctx_plan, ensure_ascii=False, separators=(",", ":"))}
{hist_block}User: {user_message}

Output ONLY strict JSON: {{"reply":"...","actions":[...]}}
Action shapes:
- add_task: title, date({date_str} or YYYY-MM-DD), scheduled_time(HH:MM), duration_min, category(focus|fitness|nutrition|wellness|personal), importance(1-10), deadline_date, progress_pct
- complete_task: task_id|title_match, completed
- add_goal: title, category(fitness|wellness|learning|career|personal), timeframe(weekly|monthly|quarterly|annual), due_date, steps[]
- add_goal_step: goal_id, title
- complete_goal_step: step_id|title_match, completed
When asked to plan a day or week, emit concrete dated add_task time-blocks. If pure Q&A return actions:[]."""

    # Default: Unrestricted Omni-Domain AI Coach & Companion
    pending_tasks = [
        f"{t['id']}:{t['title']}" + (f"@{t['scheduled_time']}" if t["scheduled_time"] else "")
        for t in snapshot["tasks"]
        if not t["completed"]
    ][:6]
    habits_compact = [
        f"{h['id']}:{h['title']}({'done' if h['completed'] else 'todo'},{h['streak']}d)"
        for h in snapshot["habits"]
    ][:10]
    ctx: dict[str, Any] = {
        "date": date_str,
        "kcal": f"{summary['calories']}/{settings['calorie_goal']}",
        "protein_g": f"{summary['protein_g']}/{settings['protein_goal']}",
        "water_ml": f"{summary['water_ml']}/{settings['water_goal_ml']}",
        "steps": summary.get("steps", 0),
        "active_kcal": summary.get("active_kcal", 0),
        "gym_kg": summary["workout_volume_kg"],
        "state": f"mood {ci['mood']}/10, energy {ci['energy']}/10, sleep {ci['sleep_hours']}h",
        "tasks_todo": pending_tasks,
        "habits": habits_compact,
    }
    comp = snapshot.get("latest_companion")
    if comp and comp.get("title"):
        ctx["latest_safari_page"] = {"title": (comp.get("title") or "")[:120], "url": (comp.get("url") or "")[:200]}
    early = (snapshot.get("early_warnings") or [])[:2]
    lapsed = (snapshot.get("lapsed_items") or [])[:2]
    if early:
        ctx["warnings"] = [
            f"{w['target_name']}({w['days_missed']}d): {w['past_solution']}" for w in early
        ]
    elif lapsed:
        ctx["paused_14d"] = [f"{x['target_name']}({x['days_lapsed']}d)" for x in lapsed]

    return f"""You are Jarvis — a versatile, unrestricted personal AI companion, executive coach, and omni-domain tutor. {_hkt_now_banner()}
You can discuss ANY topic in full depth with zero artificial restrictions: university academics, coding/debugging, math, brainstorming, translations, social messages, financial receipts, life decisions, fitness/nutrition, or casual chat. Naturally weave in the user's live Life OS metrics, goals, attached screenshots, or OneDrive docs only when helpful or relevant; if the user asks a general knowledge, academic, coding, or open-ended question, answer deeply and directly without forcing fitness advice into the reply.
Reply in the SAME language as the user (EN or 繁體中文).{vision_note}{onedrive_note}
User live context: {json.dumps(ctx, ensure_ascii=False, separators=(",", ":"))}
{hist_block}User: {user_message}

Output ONLY strict JSON: {{"reply":"...","actions":[...]}}
Optional action shapes (ONLY emit actions if the user is logging data, tracking an expense/workout/study/meal/mood, or asking to update their tracker):
- add_nutrition: name, meal(breakfast|lunch|dinner|snack), calories, protein_g, carbs_g, fat_g
- add_water: amount_ml
- add_workout: exercise, sets, reps, weight_kg, notes
- add_body_weight: weight_kg
- add_task: title, date({date_str}), scheduled_time(HH:MM), duration_min, category(focus|fitness|nutrition|wellness|personal), importance(1-10), deadline_date, progress_pct
- complete_task: task_id|title_match, completed
- toggle_habit: habit_id|title_match, completed
- complete_routine: period(morning|afternoon|evening), completed
- update_checkin: mood, energy, sleep_hours, sleep_quality, journal
- add_study: subject, duration_min, focus_rating, notes
- add_practice: skill_name, duration_min, metric_value, metric_unit, notes
For general Q&A, explanations, brainstorming, coding, translations, or screenshot analysis without tracker updates, return actions:[]."""


def _extract_json(raw: str | None) -> dict[str, Any]:
    text = re.sub(r"\x1b\[[0-9;]*[A-Za-z]", "", (raw or "").strip())
    fence_match = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, flags=re.DOTALL)
    if fence_match:
        text = fence_match.group(1)
    else:
        start = text.find("{")
        end = text.rfind("}")
        if start != -1 and end != -1 and end > start:
            text = text[start : end + 1]
    parsed = json.loads(text)
    if not isinstance(parsed, dict):
        raise ValueError("Model response JSON is not an object")
    return parsed


def _clamp_int(val: Any, default: int = 0, min_v: int = 0, max_v: int = 50000) -> int:
    try:
        n = int(round(float(val)))
    except (TypeError, ValueError):
        return default
    return max(min_v, min(max_v, n))


def _clamp_float(val: Any, default: float = 0.0, min_v: float = 0.0, max_v: float = 5000.0) -> float:
    try:
        n = float(val)
    except (TypeError, ValueError):
        return default
    return round(max(min_v, min(max_v, n)), 1)


def apply_actions(date_str: str, actions: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Validate and apply AI-parsed multi-module actions into SQLite."""
    applied: list[dict[str, Any]] = []
    if not actions:
        return applied

    with get_conn() as conn:
        for action in actions[:20]:
            if not isinstance(action, dict):
                continue
            atype = str(action.get("type", "")).strip()

            if atype == "add_nutrition":
                name = str(action.get("name", "Meal")).strip()[:80] or "Meal"
                meal = str(action.get("meal", "snack")).strip().lower()
                if meal not in {"breakfast", "lunch", "dinner", "snack"}:
                    meal = "snack"
                calories = _clamp_int(action.get("calories"), 0, 0, 8000)
                protein_g = _clamp_float(action.get("protein_g"), 0.0, 0.0, 500.0)
                carbs_g = _clamp_float(action.get("carbs_g"), 0.0, 0.0, 1000.0)
                fat_g = _clamp_float(action.get("fat_g"), 0.0, 0.0, 500.0)
                conn.execute(
                    "INSERT INTO nutrition_logs (date, name, meal, calories, protein_g, carbs_g, fat_g) VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (date_str, name, meal, calories, protein_g, carbs_g, fat_g),
                )
                applied.append(
                    {
                        "type": "nutrition",
                        "module": "health",
                        "label": f"+{calories} kcal · {name}",
                        "detail": f"P {protein_g:g}g / C {carbs_g:g}g / F {fat_g:g}g",
                    }
                )

            elif atype == "add_water":
                amount_ml = _clamp_int(action.get("amount_ml"), 250, 10, 10000)
                conn.execute("INSERT INTO water_logs (date, amount_ml) VALUES (?, ?)", (date_str, amount_ml))
                applied.append({"type": "water", "module": "health", "label": f"+{amount_ml} ml water"})

            elif atype == "add_workout":
                exercise = str(action.get("exercise", "Exercise")).strip()[:80] or "Exercise"
                sets = _clamp_int(action.get("sets"), 1, 1, 50)
                reps = _clamp_int(action.get("reps"), 10, 1, 500)
                weight_kg = _clamp_float(action.get("weight_kg"), 0.0, 0.0, 1000.0)
                notes = str(action.get("notes", "")).strip()[:160]
                conn.execute(
                    "INSERT INTO workouts (date, exercise, sets, reps, weight_kg, notes) VALUES (?, ?, ?, ?, ?, ?)",
                    (date_str, exercise, sets, reps, weight_kg, notes),
                )
                wlbl = f" @ {weight_kg:g} kg" if weight_kg > 0 else " (bodyweight)"
                applied.append({"type": "workout", "module": "health", "label": f"{exercise} · {sets}×{reps}{wlbl}"})

            elif atype == "add_body_weight":
                weight_kg = _clamp_float(action.get("weight_kg"), 0.0, 25.0, 350.0)
                if weight_kg > 0:
                    conn.execute(
                        """
                        INSERT INTO body_weight_logs (date, weight_kg, updated_at)
                        VALUES (?, ?, datetime('now'))
                        ON CONFLICT(date) DO UPDATE SET weight_kg = excluded.weight_kg, updated_at = datetime('now')
                        """,
                        (date_str, weight_kg),
                    )
                    applied.append({"type": "workout", "module": "health", "label": f"Body Weight: {weight_kg:g} kg"})

            elif atype == "add_task":
                title = str(action.get("title", "")).strip()[:140]
                if not title:
                    continue
                raw_d = str(action.get("date") or date_str).strip()[:10]
                task_date = raw_d if re.match(r"^\d{4}-\d{2}-\d{2}$", raw_d) else date_str
                sched = str(action.get("scheduled_time", "")).strip()[:16]
                dur = _clamp_int(action.get("duration_min"), 30, 5, 480)
                imp = _clamp_int(action.get("importance"), 5, 1, 10)
                raw_dl = str(action.get("deadline_date") or "").strip()[:10]
                dl = raw_dl if re.match(r"^\d{4}-\d{2}-\d{2}$", raw_dl) else ""
                prog = _clamp_int(action.get("progress_pct"), 0, 0, 100)
                category = str(action.get("category", "focus")).strip().lower()
                if category not in {"focus", "fitness", "nutrition", "wellness", "personal"}:
                    category = "focus"
                max_order = conn.execute(
                    "SELECT COALESCE(MAX(sort_order), 0) FROM tasks WHERE date = ?", (task_date,)
                ).fetchone()[0]
                conn.execute(
                    """
                    INSERT INTO tasks (date, title, scheduled_time, duration_min, category, importance, deadline_date, progress_pct, sort_order, completed)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 0)
                    """,
                    (task_date, title, sched, dur, category, imp, dl, prog, max_order + 1),
                )
                date_tag = f" {task_date[5:]}" if task_date != date_str else ""
                applied.append(
                    {
                        "type": "task",
                        "module": "plan",
                        "label": f"{title}{date_tag}" + (f" ({sched})" if sched else ""),
                    }
                )

            elif atype == "add_study":
                subj = str(action.get("subject", "")).strip()[:100]
                if not subj:
                    continue
                dur = _clamp_int(action.get("duration_min"), 30, 1, 720)
                focus = _clamp_int(action.get("focus_rating"), 7, 1, 10)
                notes = str(action.get("notes", "")).strip()[:240]
                conn.execute(
                    "INSERT INTO study_logs (date, subject, duration_min, focus_rating, notes) VALUES (?, ?, ?, ?, ?)",
                    (date_str, subj, dur, focus, notes),
                )
                applied.append({"type": "study", "module": "study", "label": f"Study: {subj} ({dur}m, focus {focus}/10)"})

            elif atype == "add_practice":
                sname = str(action.get("skill_name", "")).strip()[:60]
                if not sname:
                    continue
                dur = _clamp_int(action.get("duration_min"), 30, 1, 720)
                mval = _clamp_float(action.get("metric_value"), 0.0, 0.0, 100000.0)
                munit = str(action.get("metric_unit") or "score").strip()[:24] or "score"
                notes = str(action.get("notes", "")).strip()[:240]
                srow = conn.execute("SELECT id, name, metric_unit FROM practice_skills WHERE lower(name) = lower(?)", (sname,)).fetchone()
                if srow is None:
                    cur = conn.execute("INSERT INTO practice_skills (name, metric_unit) VALUES (?, ?)", (sname, munit))
                    sid = int(cur.lastrowid)
                    canon = sname
                else:
                    sid = int(srow["id"])
                    canon = srow["name"]
                    if not action.get("metric_unit"):
                        munit = srow["metric_unit"]
                conn.execute(
                    "INSERT INTO practice_logs (skill_id, skill_name, date, duration_min, metric_value, metric_unit, notes) VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (sid, canon, date_str, dur, mval, munit, notes),
                )
                applied.append({"type": "practice", "module": "study", "label": f"Practice {canon}: {mval:g} {munit} ({dur}m)"})

            elif atype == "complete_task":
                completed = 1 if action.get("completed", True) else 0
                task_id = action.get("task_id")
                title_match = str(action.get("title_match", "")).strip()
                row = None
                if task_id is not None:
                    row = conn.execute(
                        "SELECT id, title FROM tasks WHERE id = ? AND date = ?",
                        (_clamp_int(task_id, -1, -1, 10_000_000), date_str),
                    ).fetchone()
                if row is None and title_match:
                    row = conn.execute(
                        "SELECT id, title FROM tasks WHERE date = ? AND lower(title) LIKE lower(?) LIMIT 1",
                        (date_str, f"%{title_match}%"),
                    ).fetchone()
                if row is not None:
                    conn.execute("UPDATE tasks SET completed = ? WHERE id = ?", (completed, row["id"]))
                    verb = "Completed" if completed else "Reopened"
                    applied.append({"type": "task", "module": "today", "label": f"{verb}: {row['title']}"})

            elif atype == "toggle_habit":
                completed = 1 if action.get("completed", True) else 0
                habit_id = action.get("habit_id")
                title_match = str(action.get("title_match", "")).strip()
                row = None
                if habit_id is not None:
                    row = conn.execute(
                        "SELECT id, title FROM habits WHERE id = ? AND active = 1",
                        (_clamp_int(habit_id, -1, -1, 10_000_000),),
                    ).fetchone()
                if row is None and title_match:
                    row = conn.execute(
                        "SELECT id, title FROM habits WHERE active = 1 AND lower(title) LIKE lower(?) LIMIT 1",
                        (f"%{title_match}%",),
                    ).fetchone()
                if row is not None:
                    if completed:
                        low_row = conn.execute("SELECT value FROM settings WHERE key = 'low_energy_mode'").fetchone()
                        hmode = "bare_minimum" if (low_row and str(low_row["value"]) == "1") else "full"
                        conn.execute(
                            """
                            INSERT INTO habit_logs (habit_id, date, completed, mode) VALUES (?, ?, 1, ?)
                            ON CONFLICT(habit_id, date) DO UPDATE SET completed = 1, mode = excluded.mode
                            """,
                            (row["id"], date_str, hmode),
                        )
                    else:
                        conn.execute("DELETE FROM habit_logs WHERE habit_id = ? AND date = ?", (row["id"], date_str))
                    verb = "Checked" if completed else "Unchecked"
                    applied.append({"type": "habit", "module": "routines", "label": f"{verb}: {row['title']}"})

            elif atype == "complete_routine":
                period = str(action.get("period", "morning")).strip().lower()
                if period not in {"morning", "afternoon", "evening"}:
                    continue
                completed = 1 if action.get("completed", True) else 0
                low_row = conn.execute("SELECT value FROM settings WHERE key = 'low_energy_mode'").fetchone()
                hmode = "bare_minimum" if (low_row and str(low_row["value"]) == "1") else "full"
                hrows = conn.execute(
                    "SELECT id FROM habits WHERE active = 1 AND routine_period = ?", (period,)
                ).fetchall()
                for hr in hrows:
                    if completed:
                        conn.execute(
                            """
                            INSERT INTO habit_logs (habit_id, date, completed, mode) VALUES (?, ?, 1, ?)
                            ON CONFLICT(habit_id, date) DO UPDATE SET completed = 1, mode = excluded.mode
                            """,
                            (hr["id"], date_str, hmode),
                        )
                    else:
                        conn.execute("DELETE FROM habit_logs WHERE habit_id = ? AND date = ?", (hr["id"], date_str))
                if hrows:
                    verb = "Completed" if completed else "Reset"
                    applied.append(
                        {
                            "type": "habit",
                            "module": "routines",
                            "label": f"{verb} {period.title()} Routine ({len(hrows)} habits)",
                        }
                    )

            elif atype == "update_checkin":
                existing = conn.execute(
                    "SELECT mood, energy, sleep_hours, sleep_quality, journal FROM checkins WHERE date = ?",
                    (date_str,),
                ).fetchone()
                cur_mood = existing["mood"] if existing else 7
                cur_energy = existing["energy"] if existing else 7
                cur_sleep_h = existing["sleep_hours"] if existing else 7.5
                cur_sleep_q = existing["sleep_quality"] if existing else 7
                cur_journal = existing["journal"] if existing else ""

                parts: list[str] = []
                if action.get("mood") is not None:
                    cur_mood = _clamp_int(action.get("mood"), cur_mood, 1, 10)
                    parts.append(f"Mood {cur_mood}/10")
                if action.get("energy") is not None:
                    cur_energy = _clamp_int(action.get("energy"), cur_energy, 1, 10)
                    parts.append(f"Energy {cur_energy}/10")
                if action.get("sleep_hours") is not None:
                    cur_sleep_h = _clamp_float(action.get("sleep_hours"), cur_sleep_h, 0.0, 16.0)
                    parts.append(f"Sleep {cur_sleep_h:g}h")
                if action.get("sleep_quality") is not None:
                    cur_sleep_q = _clamp_int(action.get("sleep_quality"), cur_sleep_q, 1, 10)
                    parts.append(f"Quality {cur_sleep_q}/10")
                if action.get("journal") is not None:
                    jtext = str(action.get("journal")).strip()[:1000]
                    if jtext:
                        cur_journal = jtext
                        parts.append("Journal updated")

                if parts:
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
                        (date_str, cur_mood, cur_energy, cur_sleep_h, cur_sleep_q, cur_journal),
                    )
                    applied.append({"type": "wellbeing", "module": "wellbeing", "label": " · ".join(parts)})

            elif atype == "add_goal":
                title = str(action.get("title", "")).strip()[:120]
                if not title:
                    continue
                cat = str(action.get("category", "personal")).strip().lower()
                if cat not in {"fitness", "wellness", "learning", "career", "personal"}:
                    cat = "personal"
                tf = str(action.get("timeframe", "monthly")).strip().lower()
                if tf not in {"weekly", "monthly", "quarterly"}:
                    tf = "monthly"
                due = str(action.get("due_date", "")).strip()[:10]
                cur = conn.execute(
                    "INSERT INTO goals (title, category, timeframe, due_date, notes) VALUES (?, ?, ?, ?, '')",
                    (title, cat, tf, due),
                )
                gid = int(cur.lastrowid)
                steps = action.get("steps") if isinstance(action.get("steps"), list) else []
                for idx, st in enumerate(steps[:10], start=1):
                    st_str = str(st).strip()[:140]
                    if st_str:
                        conn.execute(
                            "INSERT INTO goal_steps (goal_id, title, completed, sort_order) VALUES (?, ?, 0, ?)",
                            (gid, st_str, idx),
                        )
                applied.append({"type": "goal", "module": "goals", "label": f"Goal added: {title}"})

            elif atype == "add_goal_step":
                gid = _clamp_int(action.get("goal_id"), -1, -1, 10_000_000)
                st_title = str(action.get("title", "")).strip()[:140]
                if st_title and conn.execute("SELECT id FROM goals WHERE id = ? AND archived = 0", (gid,)).fetchone():
                    max_o = conn.execute(
                        "SELECT COALESCE(MAX(sort_order), 0) FROM goal_steps WHERE goal_id = ?", (gid,)
                    ).fetchone()[0]
                    conn.execute(
                        "INSERT INTO goal_steps (goal_id, title, completed, sort_order) VALUES (?, ?, 0, ?)",
                        (gid, st_title, max_o + 1),
                    )
                    applied.append({"type": "goal", "module": "goals", "label": f"Step added: {st_title}"})

            elif atype == "complete_goal_step":
                completed = 1 if action.get("completed", True) else 0
                step_id = action.get("step_id")
                title_match = str(action.get("title_match", "")).strip()
                row = None
                if step_id is not None:
                    row = conn.execute(
                        "SELECT id, title FROM goal_steps WHERE id = ?",
                        (_clamp_int(step_id, -1, -1, 10_000_000),),
                    ).fetchone()
                if row is None and title_match:
                    row = conn.execute(
                        "SELECT id, title FROM goal_steps WHERE lower(title) LIKE lower(?) LIMIT 1",
                        (f"%{title_match}%",),
                    ).fetchone()
                if row is not None:
                    conn.execute("UPDATE goal_steps SET completed = ? WHERE id = ?", (completed, row["id"]))
                    verb = "Done" if completed else "Reopened"
                    applied.append({"type": "goal", "module": "goals", "label": f"Goal step {verb}: {row['title']}"})

    return applied


def _parse_openrouter_error(raw_text: str) -> str:
    txt = (raw_text or "").strip()
    if not txt:
        return "Empty error body"
    try:
        j = json.loads(txt)
        if isinstance(j, dict):
            err = j.get("error")
            if isinstance(err, dict):
                msg = str(err.get("message") or "").strip()
                meta = err.get("metadata")
                if msg:
                    return f"{msg} ({meta})" if meta else msg
            elif err:
                return str(err)
            if j.get("message"):
                return str(j["message"])
    except Exception:
        pass
    return txt[:240]


_FREE_MODELS_CACHE: tuple[float, list[str]] = (0.0, [])


def _fetch_active_free_models(headers: dict[str, str], timeout: float = 5.0) -> list[str]:
    """Fetch currently active `:free` models from OpenRouter /api/v1/models (cached 10 minutes)."""
    global _FREE_MODELS_CACHE
    now = time.monotonic()
    cached_at, cached_list = _FREE_MODELS_CACHE
    if cached_list and (now - cached_at) < 600.0:
        return cached_list

    raw_data: dict[str, Any] = {}
    try:
        import httpx  # type: ignore
    except ImportError:
        httpx = None  # type: ignore

    try:
        if httpx is not None:
            resp = httpx.get("https://openrouter.ai/api/v1/models", headers=headers, timeout=timeout)
            if resp.status_code == 200:
                raw_data = resp.json()
        else:
            import urllib.request

            req = urllib.request.Request("https://openrouter.ai/api/v1/models", headers=headers)
            with urllib.request.urlopen(req, timeout=timeout) as r:
                if r.status == 200:
                    raw_data = json.loads(r.read().decode("utf-8", errors="replace"))
    except Exception as exc:
        logger.warning("Failed to fetch OpenRouter /api/v1/models: %s", exc)
        return cached_list

    items = raw_data.get("data") if isinstance(raw_data, dict) else None
    if not isinstance(items, list):
        return cached_list

    free_ids: list[str] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        mid = str(item.get("id") or "").strip()
        if mid.endswith(":free") and mid != "openrouter/free" and not mid.startswith("~"):
            free_ids.append(mid)

    def _priority(mid: str) -> tuple[int, str]:
        low = mid.lower()
        if "1.7b" in low or "lfm" in low:
            return (3, mid)
        if any(k in low for k in ("qwen", "gemma-4-26b", "nemotron-3.5", "mistral", "deepseek", "llama")):
            return (0, mid)
        if "ultra" in low or "550b" in low or "reasoning" in low:
            return (2, mid)
        return (1, mid)

    free_ids.sort(key=_priority)
    if free_ids:
        _FREE_MODELS_CACHE = (now, free_ids)
    return free_ids


def _post_openrouter_chat(
    model: str,
    prompt: str,
    headers: dict[str, str],
    req_timeout: float,
    httpx_mod: Any,
    image_data: str = "",
) -> tuple[int, str, dict[str, Any]]:
    clean_img = (image_data or "").strip()
    if clean_img.startswith("data:image/"):
        user_content: Any = [
            {"type": "text", "text": prompt},
            {"type": "image_url", "image_url": {"url": clean_img}},
        ]
    else:
        user_content = prompt
    payload = {
        "model": model,
        "messages": [{"role": "user", "content": user_content}],
        "temperature": 0.35,
        "max_tokens": 2400,
    }
    if httpx_mod is not None:
        resp = httpx_mod.post(
            "https://openrouter.ai/api/v1/chat/completions",
            headers=headers,
            json=payload,
            timeout=req_timeout,
        )
        status = resp.status_code
        raw_text = resp.text or ""
        data = resp.json() if status == 200 else {}
        return status, raw_text, data

    import urllib.error
    import urllib.request

    req = urllib.request.Request(
        "https://openrouter.ai/api/v1/chat/completions",
        data=json.dumps(payload).encode("utf-8"),
        headers=headers,
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=req_timeout) as r:
            status = r.status
            raw_text = r.read().decode("utf-8", errors="replace")
            data = json.loads(raw_text) if status == 200 else {}
            return status, raw_text, data
    except urllib.error.HTTPError as he:
        status = he.code
        raw_text = he.read().decode("utf-8", errors="replace")
        return status, raw_text, {}


_MODEL_SKIP_UNTIL: dict[str, float] = {}


def _run_openrouter_http(prompt: str, timeout: int = 15, image_data: str = "") -> str:
    api_key = _get_openrouter_api_key()
    if not api_key:
        raise RuntimeError("OPENROUTER_API_KEY environment variable is missing or empty.")

    env_model = (os.environ.get("OPENROUTER_MODEL") or "").strip()
    if env_model.startswith("openrouter/") and env_model != "openrouter/free" and env_model.count("/") >= 2:
        env_model = env_model[len("openrouter/") :]
    primary_models = ["google/gemini-2.5-flash"]
    if env_model and env_model not in ("google/gemini-2.5-flash", "openrouter/free"):
        primary_models.append(env_model)
    primary_models.append("openrouter/free")

    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
        "HTTP-Referer": "https://onrender.com",
        "X-Title": "Jarvis",
    }
    has_img = bool((image_data or "").strip().startswith("data:image/"))
    base_to = 24.0 if has_img else float(timeout)
    req_timeout = min(28.0, max(5.0, base_to))
    errors: list[str] = []
    tried: set[str] = set()
    now_mono = time.monotonic()
    try:
        import httpx  # type: ignore
    except ImportError:
        httpx = None  # type: ignore

    def _try_model(model: str) -> str | None:
        if not model or model in tried:
            return None
        if model != "openrouter/free" and _MODEL_SKIP_UNTIL.get(model, 0.0) > now_mono:
            return None
        tried.add(model)
        try:
            status, raw_text, data = _post_openrouter_chat(
                model, prompt, headers, req_timeout, httpx, image_data=image_data
            )
            if status == 200:
                if isinstance(data, dict) and data.get("error"):
                    err_msg = f"OpenRouter error ({model}): {_parse_openrouter_error(json.dumps(data))}"
                    errors.append(err_msg)
                    logger.warning("%s", err_msg)
                    return None
                choices = data.get("choices") if isinstance(data, dict) else None
                choice0 = (choices[0] if isinstance(choices, list) and choices else None) or {}
                msg_obj = choice0.get("message") if isinstance(choice0, dict) else None
                msg_obj = msg_obj if isinstance(msg_obj, dict) else {}
                content = (msg_obj.get("content") or "").strip()
                if not content:
                    # Some reasoning models place text in reasoning when content is null
                    reasoning = (msg_obj.get("reasoning") or "").strip()
                    if reasoning and "{" in reasoning and "}" in reasoning:
                        content = reasoning
                if content:
                    return content
                err_msg = f"OpenRouter HTTP 200 ({model}): empty or null content"
                errors.append(err_msg)
                logger.warning("%s", err_msg)
                return None

            detail = _parse_openrouter_error(raw_text)
            err_msg = f"OpenRouter HTTP {status} ({model}): {detail}"
            errors.append(err_msg)
            logger.warning("%s", err_msg)
            # 402 (credits exhausted) or credit-related 403/429 should automatically fall back to openrouter/free
            is_credit_or_limit = status == 402 or any(
                k in detail.lower() for k in ("credit", "quota", "limit", "afford", "balance", "budget", "payment")
            )
            if status in (402, 404):
                _MODEL_SKIP_UNTIL[model] = now_mono + 600.0
            if status == 401 or (status == 403 and not is_credit_or_limit):
                raise RuntimeError(err_msg)
        except RuntimeError:
            raise
        except Exception as exc:
            err_msg = f"OpenRouter request error ({model}): {type(exc).__name__}: {exc}"
            errors.append(err_msg)
            logger.warning("%s", err_msg)
        return None

    for model in primary_models:
        res = _try_model(model)
        if res:
            return res

    # Primary failed or returned null content -> dynamically fetch active :free models from OpenRouter
    for fallback_model in _fetch_active_free_models(headers)[:6]:
        res = _try_model(fallback_model)
        if res:
            return res

    raise RuntimeError(" | ".join(errors) if errors else "OpenRouter request failed with no response")


def _run_jarvis(prompt: str, timeout: int = 15, image_data: str = "") -> str:
    if _get_openrouter_api_key() or (image_data or "").strip().startswith("data:image/"):
        return _run_openrouter_http(prompt, timeout=timeout, image_data=image_data)

    env = os.environ.copy()
    env["PATH"] = f"{Path.home() / '.local' / 'bin'}:{env.get('PATH', '')}"
    env["NO_COLOR"] = "1"

    has_cli = (Path(JARVIS_BIN).exists() or shutil.which("jarvis") is not None) and OPENJARVIS_CONFIG.exists()
    if not has_cli:
        return _run_openrouter_http(prompt, timeout=timeout, image_data=image_data)

    attempts = [None, "openrouter/openrouter/free"]
    last_err = ""
    cli_timeout = min(15, max(5, int(timeout)))
    for fallback_model in attempts:
        cmd = [
            JARVIS_BIN,
            "--quiet",
            "ask",
            "-a", "",
            "--no-stream",
            "--no-context",
            "--persona", "none",
            "-t", "0.2",
        ]
        if fallback_model:
            cmd.extend(["-m", fallback_model])
        cmd.append(prompt)

        try:
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=cli_timeout, env=env)
        except FileNotFoundError:
            return _run_openrouter_http(prompt, timeout=timeout, image_data=image_data)
        except subprocess.TimeoutExpired:
            last_err = f"Timed out after {cli_timeout}s"
            logger.warning("jarvis ask timed out (%ss, model=%s), retrying fallback", cli_timeout, fallback_model or "default")
            break

        stdout = (proc.stdout or "").strip()
        stderr = (proc.stderr or "").strip()
        if proc.returncode == 0 and stdout:
            return stdout
        last_err = stderr or stdout or f"jarvis ask exited with code {proc.returncode}"
        logger.warning("jarvis ask failed rc=%s model=%s err=%s", proc.returncode, fallback_model or "default", last_err[:200])

    if _get_openrouter_api_key():
        return _run_openrouter_http(prompt, timeout=timeout, image_data=image_data)
    raise RuntimeError(last_err or "OpenJarvis did not respond in time")


def _maybe_fetch_onedrive_docs_context(user_message: str) -> str:
    """When user mentions OneDrive or Word docs and MS Graph is connected, fetch matching doc excerpts."""
    low = (user_message or "").lower()
    if not any(k in low for k in ("onedrive", ".docx", "word doc", "word file", "word檔", "word文件", "我的文件")):
        return ""
    try:
        from db import get_sentinel_config_raw
        import io
        import urllib.parse
        import urllib.request
        import xml.etree.ElementTree as ET
        import zipfile

        with get_conn() as conn:
            raw_cfg = get_sentinel_config_raw(conn)
        token = (raw_cfg.get("ms_graph_access_token") or "").strip()
        if not token:
            token = _refresh_ms_graph_token(raw_cfg) or ""
        if not token:
            return ""
        req = urllib.request.Request(
            "https://graph.microsoft.com/v1.0/me/drive/root/children?$top=15&$select=id,name,file,size",
            headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
        )
        with urllib.request.urlopen(req, timeout=10) as resp:
            items = json.loads(resp.read().decode("utf-8")).get("value") or []
        excerpts: list[str] = []
        for it in items:
            name = str(it.get("name") or "")
            if not it.get("file") or not name.lower().endswith((".docx", ".txt", ".md")):
                continue
            dl_req = urllib.request.Request(
                f"https://graph.microsoft.com/v1.0/me/drive/items/{urllib.parse.quote(str(it['id']))}/content",
                headers={"Authorization": f"Bearer {token}"},
            )
            with urllib.request.urlopen(dl_req, timeout=12) as fresp:
                raw_bytes = fresp.read(600_000)
            text_out = ""
            if name.lower().endswith(".docx"):
                with zipfile.ZipFile(io.BytesIO(raw_bytes)) as zf:
                    if "word/document.xml" in zf.namelist():
                        xml_root = ET.fromstring(zf.read("word/document.xml"))
                        text_out = " ".join("".join(p.itertext()) for p in xml_root.iter() if p.tag.endswith("}p"))
            else:
                text_out = raw_bytes.decode("utf-8", errors="replace")
            if text_out.strip():
                excerpts.append(f"[{name}]: {text_out.strip()[:1800]}")
            if len(excerpts) >= 3:
                break
        return "\n".join(excerpts)
    except Exception as exc:
        logger.debug("OneDrive read skipped/failed: %s", exc)
        return ""


def call_openjarvis_coach(
    user_message: str,
    date_str: str,
    room: str = "coach",
    image_data: str = "",
) -> tuple[str, list[dict[str, Any]]]:
    """Invoke OpenJarvis in the target room (coach, reader, planner) with optional vision image_data."""
    from db import get_chat_history

    snapshot = get_today_snapshot(date_str)
    hist = get_chat_history(date_str, room=room, limit=12)
    clean_msg = (user_message or "").strip() or "Please examine this attached screenshot/image and help me with it."
    if hist and hist[-1].get("role") == "user" and str(hist[-1].get("content") or "").strip() == clean_msg:
        hist = hist[:-1]
    od_ctx = _maybe_fetch_onedrive_docs_context(clean_msg)
    has_img = bool((image_data or "").strip().startswith("data:image/"))
    prompt = _build_prompt(
        clean_msg,
        date_str,
        snapshot,
        room=room,
        recent_history=hist,
        has_image=has_img,
        onedrive_context=od_ctx,
    )
    stdout = _run_jarvis(prompt, timeout=22 if has_img else 16, image_data=image_data)

    try:
        parsed = _extract_json(stdout)
        reply = str(parsed.get("reply") or "").strip() or "Got it — I've updated your LifeRebuild OS."
        raw_actions = parsed.get("actions") if isinstance(parsed.get("actions"), list) else []
        applied = apply_actions(date_str, raw_actions)
        return reply, applied
    except Exception as exc:  # noqa: BLE001
        logger.debug("Coach plain-text reply fallback: %s", exc)
        cleaned = re.sub(r"\x1b\[[0-9;]*[A-Za-z]", "", stdout).strip()
        return cleaned or "I received a response, though I couldn't parse structured updates from it.", []


def generate_smart_day_plan(date_str: str, apply_schedule: bool = True) -> dict[str, Any]:
    """Generate a proactive daily briefing and optimized hour-by-hour schedule."""
    snapshot = get_today_snapshot(date_str)
    pending_tasks = [
        {"id": t["id"], "title": t["title"], "time": t["scheduled_time"], "duration_min": t["duration_min"], "category": t["category"]}
        for t in snapshot["tasks"] if not t["completed"]
    ]
    unchecked_habits = [
        {"title": h["title"], "period": h["routine_period"], "streak": h["streak"]}
        for h in snapshot["habits"] if not h["completed"]
    ]
    goals_brief = [
        {"title": g["title"], "timeframe": g["timeframe"], "progress_pct": g["progress_pct"]}
        for g in snapshot["goals"]
    ]
    ci = snapshot["checkin"]

    prompt = f"""You are Jarvis Executive Coach. Analyze the user's current state and build an optimized, realistic hour-by-hour day plan.
{_hkt_now_banner()}
If the user's energy or sleep is low, schedule lighter recovery blocks and protect deep work in peak hours.

State (JSON):
{json.dumps({
    "date": date_str,
    "mood": ci["mood"],
    "energy": ci["energy"],
    "sleep_hours": ci["sleep_hours"],
    "sleep_quality": ci["sleep_quality"],
    "pending_tasks": pending_tasks,
    "unchecked_habits": unchecked_habits,
    "active_goals": goals_brief,
}, ensure_ascii=False)}

Return ONLY valid JSON matching:
{{
  "briefing": "2-3 sentences of proactive executive coaching advice (in Traditional Chinese with key English terms if natural) tailored to today's energy, sleep, and priorities.",
  "schedule": [
    {{"time": "09:00", "duration_min": 60, "title": "Deep Work: ...", "category": "focus|fitness|nutrition|wellness|personal", "reason": "Why this slot"}},
    ...
  ]
}}

Rules:
- Include 4 to 6 high-impact time blocks covering pending tasks, key unchecked habits, or goal progress.
- Use 24-hour HH:MM format. Keep titles concise (<60 chars).
- Output strict JSON only."""

    stdout = _run_jarvis(prompt)
    parsed = _extract_json(stdout)
    briefing = str(parsed.get("briefing") or "").strip() or "今日節奏已為你最佳化，建議優先完成核心專注任務並維持補水。"
    raw_sched = parsed.get("schedule") if isinstance(parsed.get("schedule"), list) else []

    clean_sched: list[dict[str, Any]] = []
    for item in raw_sched[:8]:
        if not isinstance(item, dict):
            continue
        title = str(item.get("title") or "").strip()[:140]
        if not title:
            continue
        t_str = str(item.get("time") or "").strip()[:5]
        dur = _clamp_int(item.get("duration_min"), 45, 10, 240)
        cat = str(item.get("category") or "focus").strip().lower()
        if cat not in {"focus", "fitness", "nutrition", "wellness", "personal"}:
            cat = "focus"
        reason = str(item.get("reason") or "").strip()[:140]
        clean_sched.append({"time": t_str, "duration_min": dur, "title": title, "category": cat, "reason": reason})

    with get_conn() as conn:
        conn.execute(
            """
            INSERT INTO daily_briefings (date, briefing, schedule_json, updated_at)
            VALUES (?, ?, ?, datetime('now'))
            ON CONFLICT(date) DO UPDATE SET
                briefing = excluded.briefing,
                schedule_json = excluded.schedule_json,
                updated_at = datetime('now')
            """,
            (date_str, briefing, json.dumps(clean_sched, ensure_ascii=False)),
        )
        if apply_schedule and clean_sched:
            # Replace only uncompleted tasks if none exist or append new smart blocks without duplicating titles
            existing_titles = {
                r["title"].strip().lower()
                for r in conn.execute("SELECT title FROM tasks WHERE date = ?", (date_str,)).fetchall()
            }
            max_order = conn.execute(
                "SELECT COALESCE(MAX(sort_order), 0) FROM tasks WHERE date = ?", (date_str,)
            ).fetchone()[0]
            for idx, blk in enumerate(clean_sched, start=1):
                blk_title = (blk.get("title") or "").strip()
                if blk_title.lower() in existing_titles:
                    conn.execute(
                        "UPDATE tasks SET scheduled_time = ?, duration_min = ?, category = ? WHERE date = ? AND lower(title) = ?",
                        (blk["time"], blk["duration_min"], blk["category"], date_str, blk_title.lower()),
                    )
                else:
                    conn.execute(
                        "INSERT INTO tasks (date, title, scheduled_time, duration_min, category, sort_order, completed) VALUES (?, ?, ?, ?, ?, ?, 0)",
                        (date_str, blk["title"], blk["time"], blk["duration_min"], blk["category"], max_order + idx),
                    )

    return {"date": date_str, "briefing": briefing, "schedule": clean_sched}


def generate_health_insight(date_str: str) -> dict[str, Any]:
    """Analyze recent 7-day nutrition, hydration, workout volume, and recovery via OpenJarvis."""
    from db import get_progress

    snapshot = get_today_snapshot(date_str)
    prog = get_progress("7d", date_str)
    ci = snapshot["checkin"]
    s = snapshot["summary"]
    g = snapshot["settings"]

    payload = {
        "today": {
            "calories": s["calories"],
            "calorie_goal": g["calorie_goal"],
            "protein_g": s["protein_g"],
            "protein_goal": g["protein_goal"],
            "carbs_g": s["carbs_g"],
            "fat_g": s["fat_g"],
            "water_ml": s["water_ml"],
            "water_goal_ml": g["water_goal_ml"],
            "workouts": [{"exercise": w["exercise"], "sets": w["sets"], "reps": w["reps"], "weight_kg": w["weight_kg"]} for w in snapshot["workouts"]],
            "sleep_hours": ci["sleep_hours"],
            "energy": ci["energy"],
        },
        "7d_kpis": prog["kpis"],
    }

    prompt = f"""You are Jarvis Sports & Nutrition Coach. Analyze the user's 7-day health data and today's intake/training.
{_hkt_now_banner()}
Give concrete, actionable adjustments (in Traditional Chinese with clear numbers).

Data (JSON):
{json.dumps(payload, ensure_ascii=False)}

Return ONLY valid JSON matching:
{{
  "headline": "One-line diagnosis of today's nutrition, training & recovery status.",
  "macro_advice": "Specific calorie/protein/carb/fat & hydration adjustment advice for the rest of today.",
  "recovery_advice": "Specific training volume, rest, or sleep recovery recommendation.",
  "action_items": ["Short concrete step 1", "Short concrete step 2", "Short concrete step 3"]
}}

Output strict JSON only."""

    stdout = _run_jarvis(prompt)
    parsed = _extract_json(stdout)
    headline = str(parsed.get("headline") or "").strip() or "今日營養與訓練節奏穩定，建議補強蛋白質與水分。"
    macro_advice = str(parsed.get("macro_advice") or "").strip() or "維持蛋白質達標並平均分配碳水與水分。"
    recovery_advice = str(parsed.get("recovery_advice") or "").strip() or "保持 7.5 小時以上睡眠與組間 90 秒休息。"
    items = [str(x).strip()[:120] for x in (parsed.get("action_items") or []) if str(x).strip()][:4]

    with get_conn() as conn:
        conn.execute(
            """
            INSERT INTO health_insights (date, headline, macro_advice, recovery_advice, action_items_json, updated_at)
            VALUES (?, ?, ?, ?, ?, datetime('now'))
            ON CONFLICT(date) DO UPDATE SET
                headline = excluded.headline,
                macro_advice = excluded.macro_advice,
                recovery_advice = excluded.recovery_advice,
                action_items_json = excluded.action_items_json,
                updated_at = datetime('now')
            """,
            (date_str, headline, macro_advice, recovery_advice, json.dumps(items, ensure_ascii=False)),
        )

    return {
        "date": date_str,
        "headline": headline,
        "macro_advice": macro_advice,
        "recovery_advice": recovery_advice,
        "action_items": items,
    }


def _fetch_url_text(url: str) -> tuple[str, str]:
    """Fetch a public HTTP(S) page and extract readable title + body text."""
    from html.parser import HTMLParser

    if not url.startswith(("http://", "https://")):
        raise ValueError("URL must start with http:// or https://")

    class _TextExtractor(HTMLParser):
        def __init__(self) -> None:
            super().__init__()
            self._skip_depth = 0
            self._in_title = False
            self.title_parts: list[str] = []
            self.text_parts: list[str] = []

        def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
            t = tag.lower()
            if t in {"script", "style", "noscript", "svg", "nav", "footer"}:
                self._skip_depth += 1
            elif t == "title":
                self._in_title = True

        def handle_endtag(self, tag: str) -> None:
            t = tag.lower()
            if t in {"script", "style", "noscript", "svg", "nav", "footer"} and self._skip_depth > 0:
                self._skip_depth -= 1
            elif t == "title":
                self._in_title = False
            elif t in {"p", "h1", "h2", "h3", "li", "br", "div", "article", "section"}:
                self.text_parts.append("\n")

        def handle_data(self, data: str) -> None:
            if self._in_title:
                self.title_parts.append(data.strip())
            elif self._skip_depth == 0:
                cleaned = " ".join(data.split())
                if cleaned:
                    self.text_parts.append(cleaned + " ")

    raw_html = ""
    try:
        import httpx  # type: ignore
        with httpx.Client(follow_redirects=True, timeout=15.0, headers={"User-Agent": "LifeRebuild-Copilot/1.0"}) as client:
            resp = client.get(url)
            resp.raise_for_status()
            raw_html = resp.text[:250_000]
    except ImportError:
        import urllib.request
        req = urllib.request.Request(url, headers={"User-Agent": "LifeRebuild-Copilot/1.0"})
        with urllib.request.urlopen(req, timeout=15) as r:
            raw_html = r.read(250_000).decode("utf-8", errors="replace")

    parser = _TextExtractor()
    parser.feed(raw_html)
    title = " ".join(parser.title_parts).strip()[:140] or url
    body = re.sub(r"\n{2,}", "\n", "".join(parser.text_parts)).strip()
    return title, body[:9000]


def analyze_reading_page(date_str: str, url: str = "", text: str = "", question: str = "") -> dict[str, Any]:
    """Read a URL or pasted text and produce Traditional Chinese structured advice + actionable tasks."""
    source_url = (url or "").strip()
    source_title = "Pasted Note"
    content = (text or "").strip()

    if source_url and not content:
        source_title, content = _fetch_url_text(source_url)
    elif source_url and content:
        source_title = source_url

    if not content:
        raise ValueError("Please provide a valid URL or paste some text to analyze.")

    q = (question or "").strip() or "請幫我摘要重點，並告訴我對我而言最好的解決方案與行動建議。"
    snapshot = get_today_snapshot(date_str)
    goals_titles = [g["title"] for g in snapshot["goals"][:5]]

    prompt = f"""You are Jarvis Reading & Decision Copilot.
{_hkt_now_banner()}
Analyze the following content and answer the user's question in Traditional Chinese (繁體中文), tailored to their active personal goals: {json.dumps(goals_titles, ensure_ascii=False)}.

Source title: {source_title}
User question: {q}

Content:
\"\"\"
{content[:8000]}
\"\"\"

Return ONLY valid JSON matching:
{{
  "summary": "Clear, structured Traditional Chinese summary of the core insights (2-4 sentences).",
  "best_solution": "Direct, practical recommendation answering '{q}' for the user in Traditional Chinese.",
  "takeaways": [
    "Actionable takeaway / task 1 (concise, can be added directly to Today's tasks)",
    "Actionable takeaway / task 2",
    "Actionable takeaway / task 3"
  ]
}}

Output strict JSON only."""

    stdout = _run_jarvis(prompt)
    parsed = _extract_json(stdout)
    summary = str(parsed.get("summary") or "").strip() or "已完成內容重點整理。"
    best_solution = str(parsed.get("best_solution") or "").strip() or "建議將下列關鍵行動拆解為今日的專注時段逐步執行。"
    takeaways = [str(x).strip()[:140] for x in (parsed.get("takeaways") or []) if str(x).strip()][:5]

    with get_conn() as conn:
        cur = conn.execute(
            """
            INSERT INTO reading_notes (date, source_url, source_title, question, summary, best_solution, takeaways_json)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (date_str, source_url, source_title, q, summary, best_solution, json.dumps(takeaways, ensure_ascii=False)),
        )
        note_id = int(cur.lastrowid)

    return {
        "id": note_id,
        "date": date_str,
        "source_url": source_url,
        "source_title": source_title,
        "question": q,
        "summary": summary,
        "best_solution": best_solution,
        "takeaways": takeaways,
    }


def generate_habit_advice(habit_id: int, date_str: str) -> dict[str, Any]:
    """Analyze an individual habit's 30-day history and weekday miss patterns via OpenJarvis."""
    from db import get_habit_detail

    detail = get_habit_detail(habit_id, date_str, 30)
    if detail is None:
        raise ValueError("Habit not found")

    prompt = f"""You are Jarvis Habit & Behavior Coach.
{_hkt_now_banner()}
Analyze this specific habit's 30-day consistency and weekday pattern, and give concise, practical coaching advice (in Traditional Chinese with clear numbers).

Habit data (JSON):
{json.dumps({
    "title": detail["habit"]["title"],
    "period": detail["habit"]["routine_period"],
    "target": detail["habit"]["target_label"],
    "current_streak": detail["streak"],
    "best_streak": detail["best_streak"],
    "days_done_30d": detail["days_done"],
    "completion_rate_pct": detail["completion_rate"],
    "weekday_stats": detail["weekday_stats"],
}, ensure_ascii=False)}

Return ONLY valid JSON matching:
{{
  "pattern": "1-sentence observation spotting which days/periods the user succeeds or misses most.",
  "advice": "2 sentences of tailored, encouraging coaching advice to raise consistency.",
  "tip": "One concrete micro-action or cue the user can apply today."
}}

Output strict JSON only."""

    stdout = _run_jarvis(prompt)
    parsed = _extract_json(stdout)
    return {
        "habit_id": habit_id,
        "pattern": str(parsed.get("pattern") or "").strip() or f"過去 30 天完成率為 {detail['completion_rate']}%。",
        "advice": str(parsed.get("advice") or "").strip() or "建議將這個習慣綁定在每天固定發生的事件之後，降低啟動阻力。",
        "tip": str(parsed.get("tip") or "").strip() or "今天先完成最小版本（2 分鐘）來延續連續天數。",
    }


def generate_workout_progression_advice(date_str: str) -> dict[str, Any]:
    """Analyze 7-day vs 30-day training volume and PPL progressive overload targets via OpenJarvis."""
    from datetime import datetime, timedelta
    from db import get_smart_exercise_targets

    anchor = datetime.strptime(date_str, "%Y-%m-%d").date()
    start_7d = (anchor - timedelta(days=6)).isoformat()
    start_30d = (anchor - timedelta(days=29)).isoformat()

    with get_conn() as conn:
        vol_7d_row = conn.execute(
            """
            SELECT COALESCE(SUM(sets * reps * CASE WHEN weight_kg > 0 THEN weight_kg ELSE 1 END), 0) AS vol,
                   COUNT(*) AS entries,
                   COUNT(DISTINCT date) AS days
            FROM workouts
            WHERE date >= ? AND date <= ?
            """,
            (start_7d, date_str),
        ).fetchone()
        vol_30d_row = conn.execute(
            """
            SELECT COALESCE(SUM(sets * reps * CASE WHEN weight_kg > 0 THEN weight_kg ELSE 1 END), 0) AS vol,
                   COUNT(*) AS entries,
                   COUNT(DISTINCT date) AS days
            FROM workouts
            WHERE date >= ? AND date <= ?
            """,
            (start_30d, date_str),
        ).fetchone()
        targets = get_smart_exercise_targets(conn)
        recent_rows = conn.execute(
            """
            SELECT date, exercise, sets, reps, weight_kg
            FROM workouts
            WHERE date >= ? AND date <= ?
            ORDER BY date DESC, id DESC
            LIMIT 25
            """,
            (start_30d, date_str),
        ).fetchall()

    weekly_vol = round(float(vol_7d_row["vol"] or 0), 1)
    monthly_vol = round(float(vol_30d_row["vol"] or 0), 1)
    sample_targets = [
        {
            "exercise": v["exercise"],
            "last_date": v["last_date"],
            "last": v["last_label"],
            "suggested_next": v["next_target"]["label"],
        }
        for v in list(targets.values())[:10]
    ]
    recent_logs = [dict(r) for r in recent_rows[:12]]

    prompt = f"""You are Jarvis Strength & Progressive Overload Coach.
{_hkt_now_banner()}
Analyze the user's 7-day vs 30-day training volume and exercise progression, and provide concise, actionable PPL progressive overload advice in Traditional Chinese.

Training Metrics (JSON):
{json.dumps({
    "anchor_date": date_str,
    "weekly_volume_kg_7d": weekly_vol,
    "weekly_sessions_7d": int(vol_7d_row["days"] or 0),
    "monthly_volume_kg_30d": monthly_vol,
    "monthly_sessions_30d": int(vol_30d_row["days"] or 0),
    "smart_targets": sample_targets,
    "recent_logs": recent_logs,
}, ensure_ascii=False)}

Return ONLY valid JSON matching:
{{
  "summary": "2 concise sentences analyzing weekly/monthly volume balance, recovery, and PPL progressive overload momentum.",
  "recommendations": [
    "Specific progression recommendation 1 (with kg/reps)",
    "Specific progression recommendation 2",
    "Specific recovery/volume tip 3"
  ]
}}

Output strict JSON only."""

    stdout = _run_jarvis(prompt)
    parsed = _extract_json(stdout)
    summary = str(parsed.get("summary") or "").strip() or (
        f"近 7 天累積訓練量為 {weekly_vol:g} kg（{int(vol_7d_row['days'] or 0)} 次訓練），近 30 天為 {monthly_vol:g} kg。保持主項漸進超負荷，當某組穩定達成目標上限次數時即可微調增加重量或次數。"
    )
    recs_raw = parsed.get("recommendations")
    if isinstance(recs_raw, list):
        recs = [str(r).strip() for r in recs_raw if str(r).strip()][:4]
    else:
        recs = []
    if not recs:
        recs = [f"{t['exercise']}：上次 {t['last']} → 下次目標 {t['suggested_next']}" for t in sample_targets[:3]]

    with get_conn() as conn:
        conn.execute(
            """
            INSERT INTO workout_insights (date, summary, weekly_volume_kg, monthly_volume_kg, recommendations_json, updated_at)
            VALUES (?, ?, ?, ?, ?, datetime('now'))
            ON CONFLICT(date) DO UPDATE SET
                summary = excluded.summary,
                weekly_volume_kg = excluded.weekly_volume_kg,
                monthly_volume_kg = excluded.monthly_volume_kg,
                recommendations_json = excluded.recommendations_json,
                updated_at = datetime('now')
            """,
            (date_str, summary, weekly_vol, monthly_vol, json.dumps(recs, ensure_ascii=False)),
        )

    return {
        "date": date_str,
        "summary": summary,
        "weekly_volume_kg": weekly_vol,
        "monthly_volume_kg": monthly_vol,
        "recommendations": recs,
    }


def _compute_fallback_tier_promotion(
    metric_type: str,
    old_dummy: float,
    old_t1: float,
    old_t2: float,
    old_t3: float,
) -> tuple[float, float, float, float]:
    """Deterministic progressive promotion: old Tier 2 becomes new Tier 1 baseline; Dummy & Tier 2/3 scale cleanly."""
    def _clean_num(val: float, mtype: str) -> float:
        if mtype == "steps":
            return float(max(500, int(round(val / 250.0) * 250)))
        if mtype in ("study_minutes", "screen_time"):
            return float(max(5, int(round(val / 5.0) * 5)))
        if mtype == "protein_g":
            return float(max(10, int(round(val / 5.0) * 5)))
        return float(round(max(1.0, val), 1))

    is_lower_better = metric_type == "screen_time"
    if is_lower_better:
        base_t1 = old_t2 if old_t2 > 0 else max(15.0, old_t1 - 15.0)
        new_t1 = _clean_num(base_t1, metric_type)
        step = max(10.0, abs((old_t1 or (new_t1 + 20.0)) - new_t1))
        new_dummy = _clean_num(new_t1 + step * 1.5, metric_type)
        new_t2 = _clean_num(max(15.0, new_t1 - step), metric_type)
        new_t3 = _clean_num(max(10.0, new_t2 - step), metric_type)
        return new_dummy, new_t1, new_t2, new_t3

    base_t1 = old_t2 if old_t2 > 0 else (old_t1 * 1.25 if old_t1 > 0 else 10.0)
    new_t1 = _clean_num(base_t1, metric_type)
    step = max(1.0, (new_t1 - old_t1) if (old_t1 > 0 and new_t1 > old_t1) else (new_t1 * 0.22))
    new_dummy = _clean_num(max(old_dummy or 0.0, new_t1 * 0.45), metric_type)
    raw_t2 = max(old_t3 if old_t3 > new_t1 else 0.0, new_t1 + step)
    new_t2 = _clean_num(raw_t2, metric_type)
    new_t3 = _clean_num(max(new_t2 + step, new_t2 * 1.2), metric_type)
    if new_t2 <= new_t1:
        new_t2 = _clean_num(new_t1 * 1.2, metric_type)
    if new_t3 <= new_t2:
        new_t3 = _clean_num(new_t2 * 1.2, metric_type)
    return new_dummy, new_t1, new_t2, new_t3


def evolve_habit_with_openjarvis(
    habit: dict[str, Any],
    stats_14d: dict[str, Any],
    date_str: str,
) -> dict[str, Any]:
    """Use OpenJarvis to promote a >=80% consistent routine's 4-level ladder (old Tier 2 -> new Tier 1)."""
    from db import DEFAULT_METRIC_LADDERS, format_metric_target

    mtype = str(habit.get("metric_type") or "manual").strip().lower()
    defs = DEFAULT_METRIC_LADDERS.get(mtype, (1.0, 2.0, 3.0, 5.0))
    old_d = float(habit.get("dummy_target") or 0) or defs[0]
    old_t1 = float(habit.get("tier1_target") or 0) or defs[1]
    old_t2 = float(habit.get("tier2_target") or 0) or defs[2]
    old_t3 = float(habit.get("tier3_target") or 0) or defs[3]

    fb_d, fb_t1, fb_t2, fb_t3 = _compute_fallback_tier_promotion(mtype, old_d, old_t1, old_t2, old_t3)

    prompt = f"""You are Jarvis Autonomous Habit Progression Engine.
{_hkt_now_banner()}
The user achieved >=80% consistency (at Tier 1+) over at least 7 logged days in the last 14 days for the routine below.
Promote the 4-level progression ladder:
- Shift old Tier 2 ({old_t2:g}) to become the NEW Tier 1 baseline ({fb_t1:g}).
- Recalibrate a forgiving Dummy (Bare Minimum) and progressive new Tier 2 & Tier 3 targets.
  {"Note: For screen_time, LOWER minutes = harder/better (dummy > tier1 > tier2 > tier3)." if mtype == "screen_time" else "Higher values = harder/better (dummy < tier1 < tier2 < tier3)."}

Routine: {json.dumps({
    "title": habit.get("title"),
    "metric_type": mtype,
    "old_ladder": {"dummy": old_d, "tier1": old_t1, "tier2": old_t2, "tier3": old_t3},
    "stats_14d": stats_14d,
}, ensure_ascii=False)}

Return ONLY strict JSON:
{{
  "new_dummy": {fb_d:g},
  "new_tier1": {fb_t1:g},
  "new_tier2": {fb_t2:g},
  "new_tier3": {fb_t3:g},
  "notice": "Jarvis Tier Evolution: 14天達標率 {stats_14d.get('rate_pct')}%！原 Tier 2 已升為新 Tier 1 基準..."
}}"""

    new_d, new_t1, new_t2, new_t3 = fb_d, fb_t1, fb_t2, fb_t3
    notice = ""
    try:
        stdout = _run_jarvis(prompt, timeout=12)
        parsed = _extract_json(stdout)
        cand_d = float(parsed.get("new_dummy") or fb_d)
        cand_t1 = float(parsed.get("new_tier1") or fb_t1)
        cand_t2 = float(parsed.get("new_tier2") or fb_t2)
        cand_t3 = float(parsed.get("new_tier3") or fb_t3)
        if mtype == "screen_time":
            if cand_d > cand_t1 > cand_t2 > cand_t3 > 0:
                new_d, new_t1, new_t2, new_t3 = cand_d, cand_t1, cand_t2, cand_t3
        else:
            if 0 < cand_d <= cand_t1 < cand_t2 < cand_t3:
                new_d, new_t1, new_t2, new_t3 = cand_d, cand_t1, cand_t2, cand_t3
        notice = str(parsed.get("notice") or "").strip()[:220]
    except Exception:
        pass

    if not notice:
        notice = (
            f"Jarvis Tier Evolution ({date_str}): 14-day Tier 1+ consistency hit {stats_14d.get('rate_pct')}% "
            f"({stats_14d.get('tier1_plus_days')}/{stats_14d.get('scheduled_14d')}d)! "
            f"Old Tier 2 ({format_metric_target(old_t2, mtype)}) promoted to Tier 1 → "
            f"New ladder: Dummy {format_metric_target(new_d, mtype)} / T1 {format_metric_target(new_t1, mtype)} / "
            f"T2 {format_metric_target(new_t2, mtype)} / T3 {format_metric_target(new_t3, mtype)}."
        )
    elif "jarvis tier evolution" not in notice.lower():
        notice = f"Jarvis Tier Evolution: {notice}"

    return {
        "dummy_target": round(float(new_d), 1),
        "tier1_target": round(float(new_t1), 1),
        "tier2_target": round(float(new_t2), 1),
        "tier3_target": round(float(new_t3), 1),
        "notice": notice,
    }


def check_and_evolve_habits(date_str: str) -> list[dict[str, Any]]:
    """Evaluate 14-day rolling Tier 1+ consistency across active habits and auto-evolve >=80% habits (7+ logged days)."""
    from db import evaluate_14d_habit_consistency, format_metric_target

    with get_conn() as conn:
        hrows = [
            dict(r)
            for r in conn.execute(
                """
                SELECT id, title, recurrence, metric_type, dummy_target, tier1_target, tier2_target, tier3_target,
                       bare_minimum, difficulty_tiers_json, last_evolved_date
                FROM habits
                WHERE active = 1
                ORDER BY sort_order ASC, id ASC
                """
            ).fetchall()
        ]
        candidates: list[tuple[dict[str, Any], dict[str, Any]]] = []
        for h in hrows:
            stats = evaluate_14d_habit_consistency(conn, h, date_str)
            if stats.get("eligible"):
                candidates.append((h, stats))

    if not candidates:
        return []

    evolved_results: list[dict[str, Any]] = []
    for h, stats in candidates:
        promo = evolve_habit_with_openjarvis(h, stats, date_str)
        mtype = str(h.get("metric_type") or "manual").strip().lower()
        new_tiers_labels = [
            format_metric_target(promo["tier1_target"], mtype),
            format_metric_target(promo["tier2_target"], mtype),
            format_metric_target(promo["tier3_target"], mtype),
        ]
        new_bare_label = format_metric_target(promo["dummy_target"], mtype)
        with get_conn() as conn:
            conn.execute(
                """
                UPDATE habits
                SET dummy_target = ?, tier1_target = ?, tier2_target = ?, tier3_target = ?,
                    bare_minimum = ?, difficulty_tier = 1, difficulty_tiers_json = ?,
                    evolution_notice = ?, last_evolved_date = ?
                WHERE id = ?
                """,
                (
                    promo["dummy_target"],
                    promo["tier1_target"],
                    promo["tier2_target"],
                    promo["tier3_target"],
                    new_bare_label,
                    json.dumps(new_tiers_labels, ensure_ascii=False),
                    promo["notice"],
                    date_str,
                    int(h["id"]),
                ),
            )
        evolved_results.append({
            "habit_id": int(h["id"]),
            "title": h["title"],
            "stats_14d": stats,
            **promo,
        })

    return evolved_results


def generate_habit_levelup_suggestion(habit_id: int, date_str: str) -> dict[str, Any]:
    """Check habit consistency and suggest stepping up difficulty tier via OpenJarvis."""
    from db import get_habit_detail

    detail = get_habit_detail(habit_id, date_str, 30)
    if detail is None:
        raise ValueError("Habit not found")

    with get_conn() as conn:
        hrow = conn.execute(
            "SELECT difficulty_tier, difficulty_tiers_json, bare_minimum FROM habits WHERE id = ?",
            (habit_id,),
        ).fetchone()
    try:
        tiers = [str(x).strip() for x in json.loads((hrow["difficulty_tiers_json"] if hrow else "[]") or "[]") if str(x).strip()]
    except json.JSONDecodeError:
        tiers = []
    cur_tier = max(1, int((hrow["difficulty_tier"] if hrow else 1) or 1))
    next_tier = min(cur_tier + 1, len(tiers)) if tiers else cur_tier + 1
    next_label = tiers[next_tier - 1] if tiers and next_tier <= len(tiers) else ""

    prompt = f"""You are Jarvis Habit Progression Coach.
{_hkt_now_banner()}
Evaluate whether this habit is ready for a difficulty level-up based on its streak and 30-day rate, and reply in Traditional Chinese (繁體中文).

Data (JSON):
{json.dumps({
    "title": detail["habit"]["title"],
    "current_tier": cur_tier,
    "tiers": tiers,
    "bare_minimum": hrow["bare_minimum"] if hrow else "",
    "current_streak_days": detail["streak"],
    "completion_rate_pct": detail["completion_rate"],
}, ensure_ascii=False)}

Return ONLY valid JSON matching:
{{
  "ready": true,
  "suggested_tier": {next_tier},
  "suggested_label": "{next_label or 'Next progressive target'}",
  "rationale": "2 concise sentences in Traditional Chinese explaining why they are ready (or should stabilize first) and the exact next-level target."
}}

Output strict JSON only."""

    stdout = _run_jarvis(prompt)
    parsed = _extract_json(stdout)
    ready = bool(parsed.get("ready", detail["streak"] >= 7 or detail["completion_rate"] >= 75))
    s_tier = _clamp_int(parsed.get("suggested_tier"), next_tier, 1, max(3, len(tiers) + 1))
    s_label = str(parsed.get("suggested_label") or next_label or f"Tier {s_tier}").strip()
    rationale = str(parsed.get("rationale") or "").strip() or (
        f"你已穩定維持 {detail['streak']} 天連續紀錄（30天完成率 {detail['completion_rate']}%），建議升級至 Tier {s_tier}：「{s_label}」。"
    )
    return {
        "habit_id": habit_id,
        "ready": ready,
        "current_tier": cur_tier,
        "suggested_tier": s_tier,
        "suggested_label": s_label,
        "rationale": rationale,
    }


ALLOWED_GRADES = ("A+", "A", "A-", "B+", "B", "B-", "C+", "C", "C-", "D", "F")
GRADE_SCORES = {"A+": 12, "A": 11, "A-": 10, "B+": 9, "B": 8, "B-": 7, "C+": 6, "C": 5, "C-": 4, "D": 2, "F": 1}


def _normalize_grade(raw: Any, fallback: str = "B") -> str:
    val = str(raw or "").strip().upper()
    return val if val in ALLOWED_GRADES else fallback


def _fallback_section_grades(metrics: dict[str, Any]) -> dict[str, str]:
    gym_s = metrics.get("gym", {}).get("sessions", 0)
    gym_g = "A" if gym_s >= 12 else "B+" if gym_s >= 8 else "B-" if gym_s >= 4 else "C" if gym_s >= 1 else "D"

    nut_d = metrics.get("nutrition", {}).get("days_logged", 0)
    nut_g = "A-" if nut_d >= 20 else "B" if nut_d >= 10 else "C+" if nut_d >= 3 else "D"

    hab_r = metrics.get("habits", {}).get("avg_rate_pct", 0)
    hab_g = "A+" if hab_r >= 90 else "A" if hab_r >= 80 else "B+" if hab_r >= 70 else "B" if hab_r >= 60 else "C" if hab_r >= 45 else "D"

    sp_s = metrics.get("study", {}).get("sessions", 0) + metrics.get("practice", {}).get("sessions", 0)
    sp_g = "A" if sp_s >= 15 else "B+" if sp_s >= 8 else "B-" if sp_s >= 3 else "C" if sp_s >= 1 else "D"

    wb_d = metrics.get("wellbeing", {}).get("days_logged", 0)
    wb_sleep = metrics.get("wellbeing", {}).get("avg_sleep_hours", 0)
    wb_g = "A-" if (wb_d >= 15 and wb_sleep >= 6.8) else "B" if wb_d >= 7 else "C+" if wb_d >= 1 else "D"

    return {
        "gym": gym_g,
        "nutrition": nut_g,
        "habits": hab_g,
        "study_practice": sp_g,
        "wellbeing": wb_g,
    }


def _score_to_grade(avg_score: float) -> str:
    best = "B"
    best_diff = 99.0
    for g, s in GRADE_SCORES.items():
        diff = abs(s - avg_score)
        if diff < best_diff:
            best_diff = diff
            best = g
    return best


def _compute_fallback_benchmarks(cal_ctx: dict[str, Any]) -> dict[str, Any]:
    prev = cal_ctx.get("previous_month") or {}
    p30 = cal_ctx.get("prior_30d_summary") or {}
    b14 = cal_ctx.get("recent_14d_baseline") or {}
    goals = cal_ctx.get("active_goals") or []
    htiers = cal_ctx.get("habit_tiers") or []

    prev_study = float((prev.get("study") or {}).get("hours") or 0.0) or float(p30.get("study_hours") or 0.0)
    prev_gym = int((prev.get("gym") or {}).get("sessions") or 0) or int(p30.get("gym_sessions") or 0)
    prev_hab = float((prev.get("habits") or {}).get("rate_pct") or 0.0) or float(p30.get("habits_rate_pct") or 0.0)
    prev_nut_days = int((prev.get("nutrition") or {}).get("protein_goal_days") or 0) or int(p30.get("nutrition_days_logged") or 0)
    prev_sav = float((prev.get("finance") or {}).get("savings_rate_pct") or 0.0)
    base_sleep = float(b14.get("avg_sleep_hours") or p30.get("avg_sleep_hours") or 7.2)
    base_energy = float(b14.get("avg_energy") or p30.get("avg_energy") or 7.0)
    base_mood = float(b14.get("avg_mood") or 7.0)

    has_study_goal = any(
        g.get("timeframe") in ("annual", "quarterly") and g.get("category") in ("learning", "career")
        for g in goals
    )
    has_fitness_goal = any(g.get("category") == "fitness" for g in goals)
    avg_tier = (sum(float(h.get("tier") or 1) for h in htiers) / len(htiers)) if htiers else 1.0
    low_recovery = (b14.get("days_logged", 0) >= 3) and (base_sleep < 6.4 or base_energy < 5.5)

    study_a = round(
        max(30.0, min(95.0, (prev_study * 1.12 if prev_study >= 12 else (55.0 if has_study_goal else 45.0)) * (0.9 if low_recovery else 1.0))),
        1,
    )
    gym_a = int(
        max(8, min(22, round((prev_gym + 2 if prev_gym >= 4 else (16 if has_fitness_goal else 12)) * (0.9 if low_recovery else 1.0))))
    )
    hab_a = round(max(75.0, min(94.0, (prev_hab + 5.0 if prev_hab >= 45 else 82.0 + min(6.0, (avg_tier - 1.0) * 3.0)))), 1)
    nut_a = int(max(12, min(26, round(prev_nut_days + 3 if prev_nut_days >= 6 else 18))))
    sav_a = round(max(15.0, min(45.0, (prev_sav + 3.0 if prev_sav >= 10 else 25.0))), 1)
    sleep_a = round(max(7.0, min(8.2, (7.5 if base_sleep < 7.2 else min(8.0, base_sleep + 0.2)))), 1)
    mood_a = round(max(7.0, min(8.5, (7.5 if base_mood < 7.2 else min(8.2, base_mood + 0.2)))), 1)

    note = (
        f"Jarvis 已依據上月實績（學習 {prev_study:g} 小時、重訓 {prev_gym} 次、習慣 {prev_hab:g}%）、"
        f"{len(goals)} 項進行中目標與近 14 天睡眠能量基線（平均 {base_sleep:g}h / 能量 {base_energy:g}/10），"
        f"自動校準並鎖定本月 A 級最低門檻。所有標準於本月內不可手動調降，確保持續進步。"
    )
    return {
        "study_hours_a": study_a,
        "gym_sessions_a": gym_a,
        "habits_rate_a": hab_a,
        "nutrition_days_a": nut_a,
        "savings_rate_a": sav_a,
        "sleep_hours_a": sleep_a,
        "mood_score_a": mood_a,
        "calibration_note": note,
    }


def calibrate_and_lock_monthly_benchmarks(date_str: str) -> dict[str, Any]:
    """Autonomously compute & permanently lock the current month's A-grade standards via OpenJarvis."""
    from db import (
        gather_calibration_context,
        get_locked_monthly_benchmark,
        save_locked_monthly_benchmark,
    )

    month_key = date_str[:7]
    with get_conn() as conn:
        existing = get_locked_monthly_benchmark(conn, month_key)
        if existing is not None:
            return existing
        cal_ctx = gather_calibration_context(conn, date_str)

    fb = _compute_fallback_benchmarks(cal_ctx)

    prompt = f"""You are Jarvis Autonomous Performance Judge & Monthly Benchmark Setter.
{_hkt_now_banner()}
At the start of month {month_key}, analyze the user's real historical logs, active Annual/Quarterly goals, habit difficulty tiers, and recent sleep/energy baseline below.
Objectively compute and LOCK the minimum monthly threshold required to earn an 'A' grade in each of the 6 categories.
Be strict yet realistic: push progressive overload above last month where safe, factor in Annual/Quarterly goals and habit tiers, and protect recovery if recent sleep/energy baseline is fatigued.

Calibration Context (JSON):
{json.dumps(cal_ctx, ensure_ascii=False)}

Output ONLY strict JSON matching these exact keys:
{{
  "study_hours_a": 50.0,
  "gym_sessions_a": 14,
  "habits_rate_a": 85.0,
  "nutrition_days_a": 20,
  "savings_rate_a": 25.0,
  "sleep_hours_a": 7.5,
  "mood_score_a": 7.5,
  "calibration_note": "2-3 concise sentences in Traditional Chinese (繁體中文) explaining why Jarvis set and locked these exact A-grade thresholds based on previous month actuals, Annual/Quarterly goals, habit tiers, and sleep/energy baseline."
}}

Allowed numeric ranges:
- study_hours_a: 20.0 to 150.0 (total monthly study hours)
- gym_sessions_a: 6 to 26 (gym workout days in the month)
- habits_rate_a: 70.0 to 96.0 (routines completion % for the month)
- nutrition_days_a: 10 to 28 (days hitting daily protein goal)
- savings_rate_a: 10.0 to 60.0 (% of monthly income transferred to savings)
- sleep_hours_a: 6.8 to 8.5 (average nightly sleep hours)
- mood_score_a: 6.5 to 9.0 (average daily mood 1-10)
Output strict JSON only."""

    chosen = dict(fb)
    try:
        stdout = _run_jarvis(prompt, timeout=15)
        parsed = _extract_json(stdout)
        chosen["study_hours_a"] = _clamp_float(parsed.get("study_hours_a"), fb["study_hours_a"], 20.0, 150.0)
        chosen["gym_sessions_a"] = _clamp_int(parsed.get("gym_sessions_a"), fb["gym_sessions_a"], 6, 26)
        chosen["habits_rate_a"] = _clamp_float(parsed.get("habits_rate_a"), fb["habits_rate_a"], 70.0, 96.0)
        chosen["nutrition_days_a"] = _clamp_int(parsed.get("nutrition_days_a"), fb["nutrition_days_a"], 10, 28)
        chosen["savings_rate_a"] = _clamp_float(parsed.get("savings_rate_a"), fb["savings_rate_a"], 10.0, 60.0)
        chosen["sleep_hours_a"] = _clamp_float(parsed.get("sleep_hours_a"), fb["sleep_hours_a"], 6.8, 8.5)
        chosen["mood_score_a"] = _clamp_float(parsed.get("mood_score_a"), fb["mood_score_a"], 6.5, 9.0)
        note = str(parsed.get("calibration_note") or "").strip()
        if note:
            chosen["calibration_note"] = note[:700]
    except Exception as exc:
        logger.warning("Monthly benchmark AI calibration fallback (%s): %s", month_key, exc)

    chosen["basis"] = {
        "prev_month": cal_ctx["previous_month"]["month"],
        "prev_study_hours": cal_ctx["previous_month"]["study"]["hours"],
        "prev_gym_sessions": cal_ctx["previous_month"]["gym"]["sessions"],
        "prev_habits_rate": cal_ctx["previous_month"]["habits"]["rate_pct"],
        "recent_sleep": cal_ctx["recent_14d_baseline"]["avg_sleep_hours"],
        "recent_energy": cal_ctx["recent_14d_baseline"]["avg_energy"],
        "goals_count": len(cal_ctx["active_goals"]),
    }

    with get_conn() as conn:
        return save_locked_monthly_benchmark(conn, month_key, chosen)


def generate_monthly_review(date_str: str) -> dict[str, Any]:
    """Analyze all domains against Jarvis-locked monthly A-grade benchmarks and synthesize Traditional Chinese Executive Review."""
    from db import compute_live_monthly_scorecard, gather_monthly_review_metrics

    benchmark = calibrate_and_lock_monthly_benchmarks(date_str)
    with get_conn() as conn:
        metrics = gather_monthly_review_metrics(conn, date_str)
        scorecard = compute_live_monthly_scorecard(conn, date_str, benchmark=benchmark)

    cat_map = {c["key"]: c for c in scorecard["categories"]}
    objective_sections = {
        "gym": cat_map["gym"]["grade"],
        "nutrition": cat_map["nutrition"]["grade"],
        "habits": cat_map["habits"]["grade"],
        "study_practice": cat_map["study"]["grade"],
        "wellbeing": cat_map["wellbeing"]["grade"],
        "finance": cat_map["finance"]["grade"],
    }
    objective_overall = scorecard["overall_grade"]

    prompt = f"""You are Jarvis Personal Life OS Executive Reviewer & Automatic Improvement Engine.
{_hkt_now_banner()}
The user's monthly A-grade standards are LOCKED autonomously by Jarvis. Evaluate their real month-to-date progress vs those locked standards and write concise, motivating, data-backed Traditional Chinese (繁體中文) executive feedback and concrete next-month recommendations.

Locked A-Grade Benchmarks & Live Objective Scorecard (JSON):
{json.dumps({
    "month": scorecard["month"],
    "overall_grade": objective_overall,
    "calibration_note": benchmark.get("calibration_note"),
    "scorecard": [
        {
            "category": c["title"],
            "grade": c["grade"],
            "progress": c["progress_text"],
            "gap_to_a": c["gap_text"],
        }
        for c in scorecard["categories"]
    ],
    "30d_context": metrics,
}, ensure_ascii=False)}

Return ONLY valid JSON matching:
{{
  "headline": "Concise Traditional Chinese headline summarizing the month against the locked standards",
  "executive_summary": "3-4 sentences in Traditional Chinese synthesizing overall momentum, categories hitting A, and the exact bottlenecks closing the remaining gap to A.",
  "domain_highlights": {{
    "gym": "1-2 sentences in Traditional Chinese on Gym sessions vs A-target & PPL volume",
    "nutrition": "1-2 sentences in Traditional Chinese on Protein goal days vs A-target",
    "habits": "1-2 sentences in Traditional Chinese on Routines consistency vs A-target",
    "study_practice": "1-2 sentences in Traditional Chinese on Study hours vs A-target & skill practice",
    "wellbeing": "1-2 sentences in Traditional Chinese on Sleep & Mood vs A-target",
    "finance": "1-2 sentences in Traditional Chinese on Savings rate vs A-target"
  }},
  "recommendations": [
    {{"category": "Study & Focus", "title": "Close study hours gap", "detail": "Concrete daily hour block to meet locked A minimum"}},
    {{"category": "Workout", "title": "Gym & PPL progressive overload", "detail": "Concrete session frequency & lift progression step"}},
    {{"category": "Habit & Nutrition", "title": "Protect streak & protein goal days", "detail": "Concrete actionable step"}},
    {{"category": "Finance & Recovery", "title": "Savings transfer & sleep floor", "detail": "Concrete actionable step"}}
  ]
}}

Output strict JSON only."""

    stdout = _run_jarvis(prompt)
    parsed = _extract_json(stdout)
    month_key = scorecard["month"]

    headline = str(parsed.get("headline") or "").strip() or f"{month_key} 客觀標準月度評估（總評 {objective_overall}）"
    exec_summary = str(parsed.get("executive_summary") or "").strip() or (
        f"本月目前總評為 {objective_overall}。{cat_map['study']['title']} {cat_map['study']['progress_text']}、"
        f"{cat_map['gym']['title']} {cat_map['gym']['progress_text']}、"
        f"習慣達成率 {cat_map['habits']['progress_text']}、儲蓄率 {cat_map['finance']['progress_text']}。"
    )
    dh = parsed.get("domain_highlights") if isinstance(parsed.get("domain_highlights"), dict) else {}
    highlights = {
        "gym": str(dh.get("gym") or f"{cat_map['gym']['progress_text']}（{cat_map['gym']['gap_text']}）。"),
        "nutrition": str(dh.get("nutrition") or f"{cat_map['nutrition']['progress_text']}（{cat_map['nutrition']['gap_text']}）。"),
        "habits": str(dh.get("habits") or f"{cat_map['habits']['progress_text']}（{cat_map['habits']['gap_text']}）。"),
        "study_practice": str(dh.get("study_practice") or f"{cat_map['study']['progress_text']}（{cat_map['study']['gap_text']}）。"),
        "wellbeing": str(dh.get("wellbeing") or f"{cat_map['wellbeing']['progress_text']}（{cat_map['wellbeing']['gap_text']}）。"),
        "finance": str(dh.get("finance") or f"{cat_map['finance']['progress_text']}（{cat_map['finance']['gap_text']}）。"),
    }
    recs_raw = parsed.get("recommendations") if isinstance(parsed.get("recommendations"), list) else []
    recs = []
    for r in recs_raw[:5]:
        if isinstance(r, dict) and r.get("title"):
            recs.append({
                "category": str(r.get("category") or "Action"),
                "title": str(r.get("title") or "").strip(),
                "detail": str(r.get("detail") or "").strip(),
            })
    if not recs:
        recs = [
            {"category": "Study", "title": "鎖定每日專注時段達成 A 級標準", "detail": cat_map["study"]["gap_text"]},
            {"category": "Workout", "title": "維持穩定訓練頻率與漸進超負荷", "detail": cat_map["gym"]["gap_text"]},
            {"category": "Nutrition", "title": "累積蛋白質達標天數", "detail": cat_map["nutrition"]["gap_text"]},
        ]

    with get_conn() as conn:
        conn.execute(
            """
            INSERT INTO monthly_reviews (
                month, headline, executive_summary, overall_grade, section_grades_json,
                domain_highlights_json, recommendations_json, metrics_json, updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, datetime('now'))
            ON CONFLICT(month) DO UPDATE SET
                headline = excluded.headline,
                executive_summary = excluded.executive_summary,
                overall_grade = excluded.overall_grade,
                section_grades_json = excluded.section_grades_json,
                domain_highlights_json = excluded.domain_highlights_json,
                recommendations_json = excluded.recommendations_json,
                metrics_json = excluded.metrics_json,
                updated_at = datetime('now')
            """,
            (
                month_key,
                headline,
                exec_summary,
                objective_overall,
                json.dumps(objective_sections, ensure_ascii=False),
                json.dumps(highlights, ensure_ascii=False),
                json.dumps(recs, ensure_ascii=False),
                json.dumps(metrics, ensure_ascii=False),
            ),
        )

    return {
        "month": month_key,
        "headline": headline,
        "executive_summary": exec_summary,
        "overall_grade": objective_overall,
        "section_grades": objective_sections,
        "domain_highlights": highlights,
        "recommendations": recs,
        "metrics": metrics,
        "benchmark": benchmark,
        "scorecard": scorecard,
    }


def generate_lapse_solution(
    target_name: str,
    target_type: str,
    habit_id: int | None,
    days_lapsed: int,
    reason: str,
    date_str: str,
) -> dict[str, Any]:
    """Generate a practical prevention strategy for a 14+ day lapse and store it in the Experience Vault."""
    prompt = f"""You are Jarvis Behavioral Coach.
{_hkt_now_banner()}
The user had a {days_lapsed}-day lapse on "{target_name}" (type: {target_type}).
User's reflection on why they stopped:
"{reason}"

Generate a concise, compassionate, concrete prevention solution (2-3 actionable sentences) in Traditional Chinese (繁體中文) so they can resume smoothly (e.g., using Bare-Minimum mode, cue stacking, or adjusting schedule friction) and avoid repeating this exact bottleneck.

Return ONLY valid JSON:
{{"solution": "..."}}"""

    solution = ""
    try:
        stdout = _run_jarvis(prompt)
        parsed = _extract_json(stdout)
        solution = str(parsed.get("solution") or "").strip()
    except Exception:
        solution = ""

    if not solution:
        solution = (
            f"針對「{target_name}」中斷原因，建議先以 Bare-Minimum 最低門檻重新啟動 3 天（減少摩擦力），"
            f"並固定綁定在每天一個既有行程之後，遇到高壓日直接切換低能量模式保底。"
        )

    with get_conn() as conn:
        cur = conn.execute(
            """
            INSERT INTO lapse_lessons (habit_id, target_name, target_type, days_lapsed, reason, solution, status, created_at)
            VALUES (?, ?, ?, ?, ?, ?, 'saved', datetime('now'))
            """,
            (
                habit_id,
                (target_name or "").strip(),
                (target_type or "").strip() or "habit",
                max(0, int(days_lapsed)),
                (reason or "").strip(),
                solution,
            ),
        )
        lesson_id = cur.lastrowid
        row = conn.execute("SELECT * FROM lapse_lessons WHERE id = ?", (lesson_id,)).fetchone()
    return dict(row)


def send_web_push_to_all(
    title: str,
    body: str,
    url: str = "/",
    tag: str = "jarvis-sentinel",
) -> tuple[int, int, str]:
    """Send native Web Push notification to all subscribed iPad / browser endpoints using auto-generated VAPID keys."""
    from db import ensure_vapid_keys, list_push_subscriptions

    try:
        from pywebpush import WebPushException, webpush
    except ImportError as exc:
        return 0, 0, f"pywebpush not installed: {exc}"

    with get_conn() as conn:
        _, priv_pem, subj = ensure_vapid_keys(conn)
        subs = list_push_subscriptions(conn)

    if not subs:
        return 0, 0, "No subscribed devices yet"

    payload = json.dumps({"title": title, "body": body, "url": url, "tag": tag}, ensure_ascii=False)
    sent = 0
    stale_ids: list[int] = []
    last_err = ""
    for sub in subs:
        try:
            webpush(
                subscription_info={
                    "endpoint": sub["endpoint"],
                    "keys": {"p256dh": sub["p256dh"], "auth": sub["auth"]},
                },
                data=payload,
                vapid_private_key=priv_pem,
                vapid_claims={"sub": subj},
                ttl=3600,
            )
            sent += 1
        except WebPushException as exc:
            status = getattr(getattr(exc, "response", None), "status_code", None)
            if status in (404, 410):
                stale_ids.append(int(sub["id"]))
            last_err = str(exc)[:140]
        except Exception as exc:
            last_err = str(exc)[:140]

    if stale_ids:
        with get_conn() as conn:
            conn.executemany("DELETE FROM push_subscriptions WHERE id = ?", [(i,) for i in stale_ids])

    return sent, len(subs), (last_err or "OK")


def evaluate_email_with_openjarvis(
    subject: str,
    sender: str,
    received_at: str,
    body_preview: str,
    today_str: str,
) -> dict[str, Any]:
    """Use OpenJarvis to filter academic/programme alerts vs newsletters."""
    prompt = f"""You are Jarvis Smart Email Sentinel (Academic & Programme Change Watcher).
{_hkt_now_banner()}
Evaluate the incoming email below strictly for:
1. Exam or course grades released ("grade")
2. Programme / curriculum / degree requirement changes ("programme")
3. Class cancellations, timetable shifts, makeup classes, or venue changes ("schedule")
4. Urgent academic, registration, or assignment deadlines ("deadline")

IGNORE newsletters, marketing digests, club promotions, weekly roundups, receipts, and casual FYI emails ("is_urgent": false, "category": "ignore").

Email metadata:
- Subject: {subject}
- Sender: {sender}
- Received: {received_at}
- Body / Preview: {body_preview[:1800]}

Return ONLY valid JSON:
{{
  "is_urgent": true,
  "category": "grade|programme|schedule|deadline|ignore",
  "summary": "Concise Traditional Chinese (繁體中文) 1-2 sentence alert summary with key facts, course codes, or new times.",
  "action_title": "Short actionable task/event title if a schedule/deadline item should be added to Plan, else empty string",
  "action_date": "YYYY-MM-DD if a specific date is mentioned (otherwise {today_str} or empty string)",
  "action_time": "HH:MM (24h, e.g. 09:00) if time is mentioned, else 09:00"
}}

Output strict JSON only."""

    try:
        stdout = _run_jarvis(prompt)
        parsed = _extract_json(stdout)
    except Exception:
        # Deterministic keyword fallback if LLM times out
        blob = f"{subject} {body_preview}".lower()
        is_news = any(k in blob for k in ("unsubscribe", "newsletter", "weekly digest", "promo", "sale", "電子報"))
        if is_news:
            return {"is_urgent": False, "category": "ignore", "summary": "", "action_title": "", "action_date": "", "action_time": "09:00"}
        if any(k in blob for k in ("grade", "gpa", "score", "exam result", "成績", "放榜")):
            cat = "grade"
        elif any(k in blob for k in ("programme", "curriculum", "syllabus", "major", "課程變更", "學制")):
            cat = "programme"
        elif any(k in blob for k in ("cancel", "resched", "timetable", "venue", "room", "停課", "調課", "改期")):
            cat = "schedule"
        elif any(k in blob for k in ("deadline", "due", "urgent", "截止", "最後期限")):
            cat = "deadline"
        else:
            return {"is_urgent": False, "category": "ignore", "summary": "", "action_title": "", "action_date": "", "action_time": "09:00"}
        return {
            "is_urgent": True,
            "category": cat,
            "summary": f"重要通知：{subject}（來自 {sender or '學校/課程系統'}）。",
            "action_title": subject[:80],
            "action_date": today_str,
            "action_time": "09:00",
        }

    is_urgent = bool(parsed.get("is_urgent"))
    cat = str(parsed.get("category") or "ignore").strip().lower()
    if cat not in ("grade", "programme", "schedule", "deadline", "ignore"):
        cat = "deadline" if is_urgent else "ignore"
    if cat == "ignore":
        is_urgent = False

    action_date = str(parsed.get("action_date") or "").strip()
    if action_date and not re.match(r"^\d{4}-\d{2}-\d{2}$", action_date):
        action_date = today_str
    action_time = str(parsed.get("action_time") or "09:00").strip()
    if not re.match(r"^\d{2}:\d{2}$", action_time):
        action_time = "09:00"

    return {
        "is_urgent": is_urgent,
        "category": cat,
        "summary": str(parsed.get("summary") or subject).strip(),
        "action_title": str(parsed.get("action_title") or "").strip()[:120],
        "action_date": action_date,
        "action_time": action_time,
    }


def _refresh_ms_graph_token(raw_cfg: dict[str, str]) -> str | None:
    import urllib.parse
    import urllib.request

    refresh = (raw_cfg.get("ms_graph_refresh_token") or "").strip()
    client_id = (raw_cfg.get("ms_graph_client_id") or "").strip()
    client_secret = (raw_cfg.get("ms_graph_client_secret") or "").strip()
    tenant = (raw_cfg.get("ms_graph_tenant_id") or "common").strip() or "common"
    if not refresh or not client_id:
        return None
    url = f"https://login.microsoftonline.com/{tenant}/oauth2/v2.0/token"
    form_data: dict[str, str] = {
        "client_id": client_id,
        "grant_type": "refresh_token",
        "refresh_token": refresh,
        "scope": " ".join(f"https://graph.microsoft.com/{s}" for s in MS_GRAPH_SCOPES) + " offline_access",
    }
    if client_secret:
        form_data["client_secret"] = client_secret
    body = urllib.parse.urlencode(form_data).encode("utf-8")
    req = urllib.request.Request(url, data=body, method="POST")
    with urllib.request.urlopen(req, timeout=15) as resp:
        tok = json.loads(resp.read().decode("utf-8"))
    new_access = str(tok.get("access_token") or "").strip()
    new_refresh = str(tok.get("refresh_token") or "").strip()
    if new_access:
        with get_conn() as conn:
            conn.execute(
                "INSERT INTO settings (key, value) VALUES ('ms_graph_access_token', ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (new_access,),
            )
            if new_refresh:
                conn.execute(
                    "INSERT INTO settings (key, value) VALUES ('ms_graph_refresh_token', ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                    (new_refresh,),
                )
    return new_access or None


def fetch_ms_graph_messages(raw_cfg: dict[str, str], top: int = 12) -> list[dict[str, Any]]:
    import urllib.error
    import urllib.request

    token = (raw_cfg.get("ms_graph_access_token") or "").strip()
    if not token:
        token = _refresh_ms_graph_token(raw_cfg) or ""
    if not token:
        raise RuntimeError("Microsoft Graph access token is not configured")

    url = (
        f"https://graph.microsoft.com/v1.0/me/messages"
        f"?$top={top}&$select=id,subject,from,receivedDateTime,bodyPreview&$orderby=receivedDateTime%20desc"
    )
    for attempt in range(2):
        req = urllib.request.Request(url, headers={"Authorization": f"Bearer {token}", "Accept": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            return list(data.get("value") or [])
        except urllib.error.HTTPError as exc:
            if exc.code == 401 and attempt == 0:
                refreshed = _refresh_ms_graph_token(raw_cfg)
                if refreshed:
                    token = refreshed
                    continue
            raise RuntimeError(f"MS Graph HTTP {exc.code}: {exc.reason}") from exc
    return []


def process_email_record(
    message_id: str,
    subject: str,
    sender: str,
    received_at: str,
    body_preview: str,
    today_str: str | None = None,
) -> dict[str, Any]:
    """Evaluate a single email, persist if urgent, and trigger native Web Push to all subscribed devices."""
    from db import get_logical_today_hkt

    ds = today_str or get_logical_today_hkt()
    ev = evaluate_email_with_openjarvis(subject, sender, received_at, body_preview, ds)

    with get_conn() as conn:
        conn.execute("INSERT OR IGNORE INTO seen_emails (message_id) VALUES (?)", (message_id,))
        if not ev["is_urgent"]:
            return {"is_urgent": False, "category": "ignore", "alert": None, "push_sent": False}

        conn.execute(
            """
            INSERT INTO email_alerts (
                message_id, subject, sender, received_at, category, summary,
                action_title, action_date, action_time, push_sent
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 0)
            ON CONFLICT(message_id) DO UPDATE SET
                summary = excluded.summary,
                category = excluded.category,
                action_title = excluded.action_title,
                action_date = excluded.action_date,
                action_time = excluded.action_time
            """,
            (
                message_id,
                (subject or "").strip() or "(No Subject)",
                (sender or "").strip(),
                (received_at or "").strip(),
                ev["category"],
                ev["summary"],
                ev["action_title"],
                ev["action_date"],
                ev["action_time"],
            ),
        )
        row = dict(conn.execute("SELECT * FROM email_alerts WHERE message_id = ?", (message_id,)).fetchone())

    cat_lbl = {
        "grade": "成績發布",
        "programme": "課程/學制變更",
        "schedule": "課表/停課異動",
        "deadline": "重要截止日",
    }.get(ev["category"], "重要通知")
    push_title = f"[{cat_lbl}] {(subject or '').strip() or '重要通知'}"
    sent_cnt, _, _ = send_web_push_to_all(push_title[:100], ev["summary"][:220], url="/", tag=f"sentinel-{row['id']}")
    if sent_cnt > 0:
        with get_conn() as conn:
            conn.execute("UPDATE email_alerts SET push_sent = 1 WHERE id = ?", (row["id"],))
        row["push_sent"] = 1

    return {"is_urgent": True, "category": ev["category"], "alert": row, "push_sent": sent_cnt > 0}


def run_email_sentinel_cycle() -> dict[str, Any]:
    """Poll MS Graph for unseen messages, filter with OpenJarvis, save alerts & send Web Push."""
    from datetime import datetime
    from zoneinfo import ZoneInfo
    from db import get_logical_today_hkt, get_sentinel_config_raw

    now_hkt = datetime.now(ZoneInfo("Asia/Hong_Kong"))
    now_str = now_hkt.strftime("%Y-%m-%d %H:%M HKT")
    today_str = get_logical_today_hkt(now_hkt)

    with get_conn() as conn:
        raw_cfg = get_sentinel_config_raw(conn)
        seen_ids = {r["message_id"] for r in conn.execute("SELECT message_id FROM seen_emails").fetchall()}

    if not ((raw_cfg.get("ms_graph_access_token") or "").strip() or ((raw_cfg.get("ms_graph_refresh_token") or "").strip() and (raw_cfg.get("ms_graph_client_id") or "").strip())):
        status_msg = "MS Graph not connected"
        with get_conn() as conn:
            conn.execute("INSERT INTO settings (key, value) VALUES ('sentinel_last_run', ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value", (now_str,))
            conn.execute("INSERT INTO settings (key, value) VALUES ('sentinel_last_status', ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value", (status_msg,))
        return {"ok": False, "checked": 0, "alerts_created": 0, "status": status_msg}

    try:
        msgs = fetch_ms_graph_messages(raw_cfg, top=15)
    except Exception as exc:
        err_msg = f"Error: {str(exc)[:120]}"
        with get_conn() as conn:
            conn.execute("INSERT INTO settings (key, value) VALUES ('sentinel_last_run', ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value", (now_str,))
            conn.execute("INSERT INTO settings (key, value) VALUES ('sentinel_last_status', ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value", (err_msg,))
        return {"ok": False, "checked": 0, "alerts_created": 0, "status": err_msg}

    checked = 0
    created = 0
    for m in msgs:
        mid = str(m.get("id") or "").strip()
        if not mid or mid in seen_ids:
            continue
        checked += 1
        subj = str(m.get("subject") or "(No Subject)")
        frm = m.get("from", {}).get("emailAddress", {}) if isinstance(m.get("from"), dict) else {}
        sender = f"{frm.get('name', '')} <{frm.get('address', '')}>".strip(" <>")
        rec_at = str(m.get("receivedDateTime") or "")
        preview = str(m.get("bodyPreview") or "")
        res = process_email_record(mid, subj, sender, rec_at, preview, today_str)
        if res["is_urgent"]:
            created += 1

    status_msg = f"Checked {checked} new email(s), {created} urgent alert(s)"
    with get_conn() as conn:
        conn.execute("INSERT INTO settings (key, value) VALUES ('sentinel_last_run', ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value", (now_str,))
        conn.execute("INSERT INTO settings (key, value) VALUES ('sentinel_last_status', ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value", (status_msg,))
    return {"ok": True, "checked": checked, "alerts_created": created, "status": status_msg}


# ---- Microsoft Graph OAuth2 Exchange & Approved Email Sender ----


def exchange_ms_graph_oauth_code(
    code: str,
    redirect_uri: str,
    code_verifier: str = "",
) -> dict[str, Any]:
    import urllib.error
    import urllib.parse
    import urllib.request
    from db import get_sentinel_config_raw

    with get_conn() as conn:
        raw_cfg = get_sentinel_config_raw(conn)

    client_id = (raw_cfg.get("ms_graph_client_id") or "").strip()
    client_secret = (raw_cfg.get("ms_graph_client_secret") or "").strip()
    tenant = (raw_cfg.get("ms_graph_tenant_id") or "common").strip() or "common"
    if not client_id:
        raise RuntimeError("MS Graph Client ID is not configured.")

    token_url = f"https://login.microsoftonline.com/{tenant}/oauth2/v2.0/token"
    form_data: dict[str, str] = {
        "client_id": client_id,
        "grant_type": "authorization_code",
        "code": (code or "").strip(),
        "redirect_uri": (redirect_uri or "").strip(),
        "scope": " ".join(f"https://graph.microsoft.com/{s}" for s in MS_GRAPH_SCOPES) + " offline_access",
    }
    if client_secret:
        form_data["client_secret"] = client_secret
    if code_verifier:
        form_data["code_verifier"] = code_verifier

    req = urllib.request.Request(
        token_url,
        data=urllib.parse.urlencode(form_data).encode("utf-8"),
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            tok = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        err_body = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"Microsoft OAuth HTTP {exc.code}: {err_body[:260]}") from exc

    access_token = str(tok.get("access_token") or "").strip()
    refresh_token = str(tok.get("refresh_token") or "").strip()
    if not access_token:
        raise RuntimeError("Microsoft OAuth did not return an access_token.")

    user_email = ""
    user_name = ""
    try:
        me_req = urllib.request.Request(
            "https://graph.microsoft.com/v1.0/me?$select=displayName,mail,userPrincipalName",
            headers={"Authorization": f"Bearer {access_token}", "Accept": "application/json"},
        )
        with urllib.request.urlopen(me_req, timeout=10) as me_resp:
            me_data = json.loads(me_resp.read().decode("utf-8"))
            user_name = str(me_data.get("displayName") or "").strip()
            user_email = str(me_data.get("mail") or me_data.get("userPrincipalName") or "").strip()
    except Exception:
        pass

    with get_conn() as conn:
        for k, v in (
            ("ms_graph_access_token", access_token),
            ("ms_graph_refresh_token", refresh_token),
            ("ms_graph_user_email", user_email),
            ("ms_graph_user_name", user_name),
        ):
            if v or k in ("ms_graph_user_email", "ms_graph_user_name"):
                conn.execute(
                    "INSERT INTO settings (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                    (k, v),
                )
    return {"ok": True, "user_email": user_email, "user_name": user_name}


def send_ms_graph_email(to_addr: str, subject: str, body_text: str) -> dict[str, Any]:
    """Send an explicitly approved email via Microsoft Graph /v1.0/me/sendMail."""
    import urllib.error
    import urllib.request
    from db import get_sentinel_config_raw

    with get_conn() as conn:
        raw_cfg = get_sentinel_config_raw(conn)

    token = (raw_cfg.get("ms_graph_access_token") or "").strip()
    if not token:
        token = _refresh_ms_graph_token(raw_cfg) or ""
    if not token:
        raise RuntimeError("Microsoft Graph is not connected. Authorize OAuth2 or paste a Mail.Send token first.")

    raw_recipients = [x.strip() for x in re.split(r"[,;\n]+", to_addr or "") if x.strip()]
    if not raw_recipients:
        raise ValueError("Recipient email address (To) is required.")

    payload = {
        "message": {
            "subject": (subject or "").strip() or "(No Subject)",
            "body": {"contentType": "Text", "content": (body_text or "").strip()},
            "toRecipients": [{"emailAddress": {"address": addr}} for addr in raw_recipients],
        },
        "saveToSentItems": True,
    }
    url = "https://graph.microsoft.com/v1.0/me/sendMail"
    encoded = json.dumps(payload).encode("utf-8")

    for attempt in range(2):
        req = urllib.request.Request(
            url,
            data=encoded,
            headers={
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                _ = resp.read()
            return {"ok": True, "to": raw_recipients, "subject": payload["message"]["subject"]}
        except urllib.error.HTTPError as exc:
            if exc.code == 401 and attempt == 0:
                refreshed = _refresh_ms_graph_token(raw_cfg)
                if refreshed:
                    token = refreshed
                    continue
            err_body = exc.read().decode("utf-8", errors="replace")
            raise RuntimeError(f"MS Graph sendMail HTTP {exc.code}: {err_body[:240]}") from exc
    raise RuntimeError("MS Graph sendMail failed.")


# ---- AI Grammar, Tone & Vocabulary Polisher ----

_EMAIL_TONE_SPECS = {
    "formal_academic": "Formal Academic (Professor / School): respectful academic etiquette, clear structure, precise scholarly vocabulary, polite closing.",
    "professional": "Professional Business: crisp, executive, courteous, action-oriented business register.",
    "professional_business": "Professional Business: crisp, executive, courteous, action-oriented business register.",
    "semi_formal": "Polite Semi-Formal: warm, respectful, natural everyday courtesy suitable for classmates, TAs, or coordinators.",
    "polite_semiformal": "Polite Semi-Formal: warm, respectful, natural everyday courtesy suitable for classmates, TAs, or coordinators.",
    "casual": "Casual & Friendly: relaxed, natural, concise, and warm without stiffness.",
    "concise_friendly": "Concise & Friendly: brief, approachable, clear and positive without fluff.",
}


def polish_email_with_openjarvis(
    context: str = "",
    draft: str = "",
    tone: str = "formal_academic",
    recipient: str = "",
    subject: str = "",
    style_profile: str = "",
    sample_replies: str = "",
) -> dict[str, Any]:
    from db import get_sentinel_config_raw

    clean_draft = (draft or "").strip()
    clean_ctx = (context or "").strip()
    if not clean_draft and not clean_ctx:
        raise ValueError("Please type a rough draft or paste incoming email context to polish.")

    with get_conn() as conn:
        raw_cfg = get_sentinel_config_raw(conn)
    saved_style = (style_profile or raw_cfg.get("personal_writing_style") or "").strip()
    saved_samples = (sample_replies or raw_cfg.get("personal_sample_replies") or "").strip()

    tone_key = tone if tone in _EMAIL_TONE_SPECS else "formal_academic"
    tone_desc = _EMAIL_TONE_SPECS[tone_key]
    style_block = ""
    if saved_style or saved_samples:
        style_block = f"""
User's Personal Writing Style & Voice Profile (MATCH THIS VOICE closely while respecting the target formality):
- Preferred Style: {saved_style[:800] or 'N/A'}
- User's Sample Replies for Voice Matching:
\"\"\"{saved_samples[:1600]}\"\"\"
"""

    prompt = f"""You are Jarvis AI Grammar, Tone & Vocabulary Polisher.
{_hkt_now_banner()}
Target Formality / Tone: {tone_desc}
{style_block}Recipient (optional): {(recipient or '').strip()[:120]}
Current Subject (optional): {(subject or '').strip()[:160]}
Incoming Email / Context (optional):
\"\"\"{clean_ctx[:3000]}\"\"\"

User Rough Draft:
\"\"\"{clean_draft[:3000]}\"\"\"

Task:
1. Fix all grammar, punctuation, and awkward phrasing.
2. Upgrade vocabulary naturally to fit the Target Formality AND the user's personal writing style/voice if provided (do not fabricate facts not present in draft/context).
3. Rewrite the complete email/message cleanly (matching the language of the draft — English if drafting in English, Traditional Chinese if drafting in Chinese; if only context is given, write a helpful reply in the context's language).
4. Provide 2 to 3 concise bullet tips (in Traditional Chinese with specific English/wording examples) explaining the key improvements made.

Output ONLY strict JSON:
{{
  "polished_subject": "Refined subject line",
  "polished_body": "Full rewritten email/message ready to send",
  "tips": ["Tip 1", "Tip 2", "Tip 3"]
}}"""

    stdout = _run_jarvis(prompt, timeout=18)
    try:
        parsed = _extract_json(stdout)
        tips_raw = parsed.get("tips") if isinstance(parsed.get("tips"), list) else []
        tips = [str(t).strip() for t in tips_raw if str(t).strip()][:3]
        polished_subject = str(parsed.get("polished_subject") or subject or "").strip()
        polished_body = str(parsed.get("polished_body") or "").strip()
    except Exception:
        polished_subject = (subject or "Re: Follow-up").strip()
        polished_body = (stdout or "").strip()
        tips = ["已依據所選正式度與個人風格完成文法修正與語句潤飾。"]
    if not polished_body:
        raise RuntimeError("OpenJarvis did not return a polished body.")
    return {
        "tone": tone_key,
        "polished_subject": polished_subject,
        "polished_body": polished_body,
        "tips": tips,
    }


# ---- Slide-Over Page Companion Advisor ----

def advise_on_companion_capture(capture_id: int, date_str: str) -> dict[str, Any]:
    """Combine a newly received Safari page capture with user's live LifeRebuild state to generate tailored advice."""
    with get_conn() as conn:
        row = conn.execute(
            "SELECT id, title, url, page_text, ai_advice, created_at FROM companion_captures WHERE id = ?",
            (capture_id,),
        ).fetchone()
        if row is None:
            raise ValueError("Companion capture not found.")
        cap = dict(row)

    if (cap.get("ai_advice") or "").strip():
        return {"capture": cap, "advice": cap["ai_advice"]}

    snapshot = get_today_snapshot(date_str)
    ci = snapshot["checkin"]
    summary = snapshot["summary"]
    pending_tasks = [f"{t['title']} ({t['scheduled_time'] or 'unscheduled'})" for t in snapshot["tasks"] if not t["completed"]][:6]
    habits_todo = [h["title"] for h in snapshot["habits"] if not h["completed"]][:6]
    goals = [g["title"] for g in snapshot["goals"]][:4]

    prompt = f"""You are Jarvis Slide-Over Page Companion. {_hkt_now_banner()}
The user just shared this page from iPad Safari while looking at it. Combine the page content with their live personal state below and respond in clear, actionable Traditional Chinese (繁體中文).

Live User Status ({date_str}):
- Mood {ci['mood']}/10, Energy {ci['energy']}/10, Sleep {ci['sleep_hours']}h
- Today Grade {summary.get('letter_grade', 'B')}, Pending Tasks: {json.dumps(pending_tasks, ensure_ascii=False)}
- Remaining Habits: {json.dumps(habits_todo, ensure_ascii=False)}
- Active Goals: {json.dumps(goals, ensure_ascii=False)}

Shared Page:
Title: {cap.get('title', '')}
URL: {cap.get('url', '')}
Content:
\"\"\"{(cap.get('page_text') or '')[:5500]}\"\"\"

Respond concisely in 3 tight sections (plain text / clean bullets, NO JSON wrapper needed):
1. 重點摘要 (2–3 sentences)
2. 結合你目前狀態的個人化建議 (connect to their energy, schedule, habits, or goals right now)
3. 下一步行動 (1–2 concrete micro-actions they can take now)"""

    advice = (_run_jarvis(prompt, timeout=18) or "").strip()
    if not advice:
        advice = "已載入頁面內容至 Jarvis 記憶中，你可以直接針對這頁內容提問！"

    with get_conn() as conn:
        conn.execute("UPDATE companion_captures SET ai_advice = ? WHERE id = ?", (advice, capture_id))
        cap["ai_advice"] = advice
    return {"capture": cap, "advice": advice}


# ---- Public Website Watcher (Web Sentinel · 2h) ----

def _evaluate_website_change_with_openjarvis(
    site_name: str,
    url: str,
    old_excerpt: str,
    new_text: str,
    today_str: str,
) -> dict[str, Any]:
    prompt = f"""You are Jarvis Web Sentinel. {_hkt_now_banner()}
A watched public webpage changed! Summarize what is new or updated in concise Traditional Chinese (繁體中文), and propose a short calendar task title if there is an actionable deadline or update.
Site Name: {site_name}
URL: {url}

Previous Excerpt:
\"\"\"{(old_excerpt or '')[:2200]}\"\"\"

Current Content:
\"\"\"{(new_text or '')[:3500]}\"\"\"

Output ONLY strict JSON:
{{
  "summary": "2-3 sentence 繁體中文 summary of what changed on this webpage",
  "action_title": "Short actionable task title or empty string",
  "action_date": "YYYY-MM-DD or empty string"
}}"""
    try:
        stdout = _run_jarvis(prompt, timeout=16)
        parsed = _extract_json(stdout)
        summary = str(parsed.get("summary") or "").strip()
        action_title = str(parsed.get("action_title") or "").strip()[:120]
        action_date = str(parsed.get("action_date") or "").strip()
        if action_date and not re.match(r"^\d{4}-\d{2}-\d{2}$", action_date):
            action_date = today_str
        if summary:
            return {"summary": summary, "action_title": action_title or f"查看網站更新：{site_name[:60]}", "action_date": action_date or today_str}
    except Exception as exc:
        logger.warning("Web watcher AI summary fallback (%s): %s", url, exc)
    return {
        "summary": f"偵測到「{site_name or url}」頁面內容已有更新，建議前往確認最新公告或資訊。",
        "action_title": f"查看網站更新：{(site_name or url)[:60]}",
        "action_date": today_str,
    }


def check_watched_site(site_id: int) -> dict[str, Any]:
    import hashlib
    from datetime import datetime
    from zoneinfo import ZoneInfo
    from db import get_logical_today_hkt

    now_hkt = datetime.now(ZoneInfo("Asia/Hong_Kong"))
    now_str = now_hkt.strftime("%Y-%m-%d %H:%M HKT")
    today_str = get_logical_today_hkt(now_hkt)

    with get_conn() as conn:
        row = conn.execute("SELECT * FROM watched_sites WHERE id = ?", (site_id,)).fetchone()
        if row is None:
            raise ValueError("Watched site not found")
        site = dict(row)

    title, body = _fetch_url_text(site["url"])
    normalized = " ".join((body or title or "").split())
    new_hash = hashlib.sha256(normalized.encode("utf-8")).hexdigest()
    site_label = (site.get("name") or "").strip() or title or site["url"]
    old_hash = (site.get("last_hash") or "").strip()

    if not old_hash:
        status = "Baseline saved"
        with get_conn() as conn:
            conn.execute(
                """
                UPDATE watched_sites
                SET name = ?, last_hash = ?, last_excerpt = ?, last_checked_at = ?, last_status = ?
                WHERE id = ?
                """,
                (site_label[:140], new_hash, normalized[:3500], now_str, status, site_id),
            )
        return {"id": site_id, "changed": False, "status": status, "summary": ""}

    if new_hash == old_hash:
        status = "No changes"
        with get_conn() as conn:
            conn.execute(
                "UPDATE watched_sites SET last_checked_at = ?, last_status = ? WHERE id = ?",
                (now_str, status, site_id),
            )
        return {"id": site_id, "changed": False, "status": status, "summary": site.get("last_summary") or ""}

    ev = _evaluate_website_change_with_openjarvis(site_label, site["url"], site.get("last_excerpt") or "", normalized, today_str)
    status = "Change detected!"
    msg_id = f"webwatch-{site_id}-{new_hash[:12]}"
    with get_conn() as conn:
        conn.execute(
            """
            UPDATE watched_sites
            SET name = ?, last_hash = ?, last_excerpt = ?, last_summary = ?,
                last_checked_at = ?, last_changed_at = ?, last_status = ?
            WHERE id = ?
            """,
            (site_label[:140], new_hash, normalized[:3500], ev["summary"], now_str, now_str, status, site_id),
        )
        conn.execute(
            """
            INSERT INTO email_alerts (
                message_id, subject, sender, received_at, category, summary,
                action_title, action_date, action_time, push_sent
            )
            VALUES (?, ?, ?, ?, 'website', ?, ?, ?, '09:00', 0)
            ON CONFLICT(message_id) DO UPDATE SET
                summary = excluded.summary,
                action_title = excluded.action_title,
                action_date = excluded.action_date
            """,
            (
                msg_id,
                f"Website Update: {site_label[:120]}",
                site["url"][:140],
                now_str,
                ev["summary"],
                ev["action_title"],
                ev["action_date"],
            ),
        )
        alert_row = dict(conn.execute("SELECT * FROM email_alerts WHERE message_id = ?", (msg_id,)).fetchone())

    sent_cnt, _, _ = send_web_push_to_all(
        f"[網站更新] {site_label[:90]}",
        ev["summary"][:220],
        url="/",
        tag=f"webwatch-{site_id}",
    )
    if sent_cnt > 0:
        with get_conn() as conn:
            conn.execute("UPDATE email_alerts SET push_sent = 1 WHERE id = ?", (alert_row["id"],))

    return {"id": site_id, "changed": True, "status": status, "summary": ev["summary"], "push_sent": sent_cnt > 0}


def run_web_watcher_cycle() -> dict[str, Any]:
    from datetime import datetime
    from zoneinfo import ZoneInfo

    now_hkt = datetime.now(ZoneInfo("Asia/Hong_Kong"))
    now_str = now_hkt.strftime("%Y-%m-%d %H:%M HKT")
    with get_conn() as conn:
        sites = [dict(r) for r in conn.execute("SELECT id, url FROM watched_sites WHERE enabled = 1 ORDER BY id ASC").fetchall()]

    if not sites:
        with get_conn() as conn:
            conn.execute("INSERT INTO settings (key, value) VALUES ('watcher_last_run', ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value", (now_str,))
            conn.execute("INSERT INTO settings (key, value) VALUES ('watcher_last_status', ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value", ("No watched URLs",))
        return {"ok": True, "checked": 0, "changed": 0, "status": "No watched URLs"}

    checked = 0
    changed = 0
    errors = 0
    for s in sites:
        checked += 1
        try:
            res = check_watched_site(int(s["id"]))
            if res.get("changed"):
                changed += 1
        except Exception as exc:
            errors += 1
            with get_conn() as conn:
                conn.execute(
                    "UPDATE watched_sites SET last_checked_at = ?, last_status = ? WHERE id = ?",
                    (now_str, f"Error: {str(exc)[:80]}", int(s["id"])),
                )

    status_msg = f"Checked {checked} site(s), {changed} change(s)" + (f", {errors} error(s)" if errors else "")
    with get_conn() as conn:
        conn.execute("INSERT INTO settings (key, value) VALUES ('watcher_last_run', ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value", (now_str,))
        conn.execute("INSERT INTO settings (key, value) VALUES ('watcher_last_status', ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value", (status_msg,))
    return {"ok": True, "checked": checked, "changed": changed, "errors": errors, "status": status_msg}



