# Jarvis Personal Life OS (LifeRebuild)

Minimalist dark-mode Personal Life OS powered by FastAPI, PostgreSQL / SQLite, OpenJarvis / OpenRouter, and native Web Push notifications.

## Features
- **Dashboard & Smart Day Plan:** Time-blocked tasks, repeatable routines with difficulty tiers & bare-minimum mode, dynamic academic letter grade (`A+`–`F`), youth percentile (`18–24`), 14-day lapse reflection vault, and dismissible Important Email Alerts.
- **Plan & Priority Radar:** Day/Week/Month calendar, dynamic task urgency escalation (`1–10`), Routines consistency heatmap, and Goals tracker.
- **Independent Finance Tab:** Current balance, savings transfers, custom category manager with color tags, SVG donut & 14-day daily spending charts, and transaction history.
- **More Modules:** Gym (PPL bulk editor + progressive overload targets), Nutrition & Macros, Mood/Sleep/Energy trends, Study & Skill Practice progression, Graded Monthly Executive Review, Webpage Reading Copilot, and **Smart Email Sentinel** (15-min Microsoft Graph poller + AI academic alert filter + VAPID Web Push).

## Deploy on Render.com (with PostgreSQL Persistence)

1. Create a free **PostgreSQL** database on Render (or Neon / Supabase) and copy its connection string.
2. Create a **Web Service** pointing to this repository:
   - **Build Command:** `pip install -r requirements.txt`
   - **Start Command:** `uvicorn app:app --host 0.0.0.0 --port $PORT`
   - **Health Check Path:** `/api/health`
3. Add **Environment Variables**:
   - `DATABASE_URL`: Your PostgreSQL connection string (`postgres://...` or `postgresql://...`). All tables are auto-created on startup. When `DATABASE_URL` is unset, the app falls back to local SQLite (`./jarvis.db`).
   - `LIFEREBUILD_PASSWORD`: Login gate password (defaults to `SMiLing1024` if unset).
   - `OPENROUTER_API_KEY`: Your OpenRouter API key for AI Coach, Monthly Review, Reading Copilot, and Smart Email Sentinel.
   - `OPENROUTER_MODEL` (optional): Defaults to `google/gemma-4-26b-a4b-it:free`.

## Local Development

```bash
pip install -r requirements.txt
export LIFEREBUILD_PASSWORD="your-password"
uvicorn app:app --host 0.0.0.0 --port ${PORT:-8080}
```
