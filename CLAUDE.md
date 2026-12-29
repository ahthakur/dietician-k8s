# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What This Is

A personal dietician web app aimed at losing 1 lb a week (a 3,500 kcal weekly deficit) without giving up normal life. Chat-first food logging and snap-a-plate, a weekly calorie budget from burn (profile + Apple Health activity, calibrated from the weight trend), planned events (drinks, dinners out), a household recipe library with per-person portions, and a weekly meal plan with a grocery list. Plan: `docs/weekly-deficit-plan.md`. Multi-user via Google OAuth. Uses Claude API for AI features (food estimation, structured recipe generation, fridge/receipt photo analysis). Also exposed to the Claude apps as a custom MCP connector at `/mcp` (OAuth sign-in), so users can log and coach from a "Dietician" Claude Project; plan and Project instructions in `docs/mcp-agent-plan.md`.

## Running the App

```bash
pip install -r requirements.txt
ANTHROPIC_API_KEY=sk-... python server.py
```

Needs Python 3.10+ (the `mcp` package). The system `python3` on the dev Mac is 3.9; use `/opt/homebrew/bin/python3.14` (matches production) in a venv.

Server starts on `http://0.0.0.0:80` (override with `PORT` env var). No build step for the frontend — it's a single `static/index.html` file served directly by FastAPI.

Google OAuth requires `OAuth-client.json` in the project root (gitignored) or `GOOGLE_CLIENT_ID` / `GOOGLE_CLIENT_SECRET` env vars. `BASE_URL` defaults to `https://dietician.abhijitt.com`.

## Tests

```bash
pip install -r requirements.txt -r requirements-dev.txt
pytest
```

`tests/` (~90 tests, ~3s) runs fully in-process: each test gets a fresh temp SQLite DB, and HTTP tests drive the real app (website routes, `/mcp`, OAuth) via Starlette's `TestClient`. No network, Google sign-in or API key. `conftest.py` sets env vars before importing `config` (`BASE_URL=http://localhost`, since the MCP SDK only allows a plain-http OAuth issuer on localhost), fakes website sign-in by signing a session cookie with the test `SESSION_SECRET`, and starts the app once per run (the MCP session manager can only start once per process). Claude calls are stubbed where routes need them (`test_chat.py`, recipe import, plan generation). Not covered: the real Claude API calls and the frontend.

## Architecture

**Python backend (FastAPI + SQLite + Claude API), single-page HTML frontend.**

- `server.py` (~660 lines) — FastAPI app, all API routes inline (no routers). Pydantic models for request validation. `get_client_date(request)` helper reads `X-Timezone` header to compute the user's local date. `/api/today` and `/api/analysis` delegate to `tools.compute_day` / `tools.compute_history`. The MCP app is mounted at `/` *after* every other route, so website routes always win.
- `config.py` — Env vars, meal schedule, workout schedule (global defaults), social days, cuisine preference, `SYNC_TOKEN` for external API auth. User-specific targets (calories, protein, fiber, weight) live in the DB `users` table, not here.
- `meal_engine.py` (~300 lines) — Claude API integration. Calls `api.anthropic.com/v1/messages` directly via `httpx` (no SDK). Model is `claude-sonnet-5-5`; it may reply with a thinking block before the text, and thinking counts against `max_tokens` (`THINKING_ROOM` is added to every call; `_reply_text` joins the text blocks). Core functions: `_call_claude()` for text (pass `schema=` for structured outputs: the API holds the reply to that JSON schema, and any stop other than `end_turn` raises; the week plan uses `WEEK_PLAN_SCHEMA` and retries once), `_call_claude_vision()` for images, `generate_meal_ideas()` for structured recipe generation.
- `db.py` (~750 lines) — SQLite data layer. All tables created in `init_db()`. Each function opens its own connection via `get_conn()` (WAL mode). No connection pooling or shared connections.
- `auth.py` — Google OAuth via Authlib. Session-based auth; `require_auth(request)` extracts `user_id` (Google sub) from session and raises 401 if missing. The callback returns to `session["next"]` only if it's a `/mcp-auth/` path (used by the connector consent flow).
- `usage.py` — Claude API cost. Every call goes through `meal_engine._post`, which records the reply's `usage` (tokens, cache writes/reads) with a `purpose` label and an estimated cost in `api_usage`. The user comes from the `usage.current_user` ContextVar that `auth.require_auth` sets (background jobs inherit it). `GET /api/usage?days=30` and the ⋯ menu's "AI cost" show the signed-in user's spend by feature. Prices are in `usage.PRICES`; update them when the model or prices change.
- `energy.py` (~165 lines) — Calorie burn and the weekly deficit budget (plan: `docs/weekly-deficit-plan.md`). Goal is 3,500 kcal/week, Monday to Sunday. Burn = Mifflin-St Jeor BMR x 1.1 (from `users.sex`, `birth_year`, `height_cm` and latest weight) + counted activity (max of 70% of Apple Health Active Energy and a steps estimate + 70% of a manual workout). Falls back to `users.tdee` when the profile is incomplete. `week_summary(user_id, day)` gives banked/remaining deficit and the day's budget (never below a 1,500 m / 1,200 f floor); `day_burns` is used for Analysis history.
- `recipes.py` (~330 lines) — Household recipe library (household = resolved fridge ID, so a shared fridge shares recipes). `clean_recipe` validates and totals per-ingredient macros; `portion_for`/`household_portions` size each member's portion from their own day budget (`MEAL_SHARE` of it), in grams once `cooked_weight_g` is set (stored per single batch). `fetch_page_text` for link import: public hosts only, each redirect re-checked, prefers markdown, then schema.org Recipe JSON-LD, then page text. `import_and_save` saves every recipe in a link or paste straight to the library (duplicates by link or title are skipped); recipes whose source gave no amounts are saved `estimated` and kept out of plans until confirmed. Cookbook PDFs (`start_pdf_import`, pypdf) are read in overlapping chunks by a background task the page polls. Never bulk-crawl a recipe site (mealfinder.app's terms forbid scraping): import only links the user picks.
- **Recipe pictures** (`recipes.py`, bottom): each recipe gets a flat SVG illustration drawn by Claude (`meal_engine.draw_recipe`, effort low, purpose `recipe_art`). `GET /api/recipes` calls `ensure_art`, which draws missing ones in the background (2 at a time, failures retried after an hour). The SVG is cleaned by `clean_svg` (an allow-list of drawing elements and attributes; no scripts, links, images, CSS or doctypes) and served from `/api/recipes/{id}/image/{art|photo}?v=` with a sandbox CSP. A user photo (`POST/DELETE /api/recipes/{id}/photo`; the page shrinks it to 900 px JPEG; checked by magic bytes, under 2 MB) always replaces the drawing. Images live in `recipe_images`, not in `recipes`.
- **Structured outputs limits (Claude 5.5 and earlier):** at most 16 fields with union types (`anyOf` or type lists) and 24 optional fields in a schema. Going over is a 400 for every request, and the stubbed tests can't see it, so `test_week_plan_schema_within_api_limits` checks the week-plan schema.
- `planner.py` (~550 lines) — Weekly household meal plan and the day plan. `get_day` is the Today screen: routine items (`set_routine`, per user in `plan_prefs`, e.g. chai, a post-workout shake) and meal slots in order; portions of meals not yet logged share what's left of the day's budget (50%-140% of normal), so logging extra food shrinks the rest of the day. Fresh cooking is capped at `COOK_CAP` (60) minutes a day; batch dishes (plan's `batch` list, else tagged bake/batch/sheet-pan) cost 0 on weekdays and the bake day doesn't count. `meal_options` offers library recipes that fit a slot and the cooking left. Weekly plan: Claude (`meal_engine.generate_week_plan`) only picks a recipe per breakfast/lunch/dinner slot and writes the prep schedule; `assemble` computes portions, how much of each recipe to make and the grocery list (`build_grocery`, aisle-sorted, fridge items pre-ticked, ticks kept on rebuild). `get_plan` returns the user's live portions and logged state.
- `tools.py` (~430 lines) — Plain functions behind the core MCP tools (`get_today`, `get_progress`, `get_fridge`, `search_food_history`, `log_food`, `update_food`, `delete_food`, `log_workout`, `log_weight`, `set_day_type`, `plan_event`, `cancel_event`, `add_fridge_items`, `remove_fridge_items`, plus `set_usual_events` for the website). Recipe and plan tools live in `recipes.py` and `planner.py`. Each takes `user_id` first; raises `ToolError` (a `ValueError`) for bad input. Also holds `get_user_targets`, `compute_day`, `compute_history` shared with the website routes.
- `mcp_server.py` (~220 lines) — MCP endpoint using the official `mcp` SDK (v2, `MCPServer`, stateless Streamable HTTP, JSON responses). Thin wrappers over `tools.py`; tool docstrings are what Claude reads to decide when to call each tool. `user_id` comes only from the verified token (`get_access_token().subject`). Transport security allows only the `BASE_URL` host (plus localhost).
- `mcp_auth.py` (~320 lines) — OAuth authorization server for the connector, plugged into the SDK via `auth_server_provider`. The SDK serves `/authorize`, `/token`, `/revoke` and both `.well-known` documents and does PKCE/redirect/secret/expiry checks; this module does storage plus the consent page at `/mcp-auth/consent` (Google sign-in → Allow/Cancel).
- `static/index.html` (~1600 lines) — Complete SPA in a single HTML file (inline CSS + JS). Glassmorphic dark UI, mobile-first. Tabs: Today (calories left, week strip, morning-after card, the day plan as tappable meal sections with portions/swap/log, chat with snap-a-plate, log), Week (deficit, day budgets and events, meal plan, prep, grocery list), Recipes (a browse screen: search, a daily "Tonight's pick" dinner, then horizontal shelves such as quick, no cooking, most protein, by meal, batch bakes, light, needs a check; tiles are an emoji for the main ingredient on a colour for the meal, as recipes have no photos; import sits behind ＋ Add; recipe detail with portions/weighing/cook mode), Progress (charts, weight trend vs 1 lb/week pace, calibration). Fridge, the old meal-ideas generator, usual events, plan preferences and profile are in the ⋯ menu. Escape user/imported text with `esc()` before putting it in `innerHTML`. Sends `X-Timezone` header on every fetch request.

## API Route Groups

All routes are in `server.py`. Auth routes are mounted from `auth.py` functions:

- `/auth/*` — login, callback, me, logout (Google OAuth)
- `/api/chat` — Main chat interface (POST). Intent classification returns `log`, `suggest`, or `chat` JSON
- `/api/estimate` — Estimate-only endpoint (POST). Returns macros without logging. Used by re-estimate flows.
- `/api/today` — Dashboard data (GET). Returns food log, targets, workout, weight, chat history for a date
- `/api/food-log` — CRUD for food entries. PUT supports `re_estimate: true` to re-run Claude estimation
- `/api/photo/{food,fridge,receipt}` — Vision analysis endpoints. All return analysis without auto-saving
- `/api/fridge` — CRUD + bulk add. Fridge items are per-user, or shared via fridge groups
- `/api/fridge/share` — GET share info, POST to generate share code
- `/api/fridge/join` — Join a shared fridge by code
- `/api/fridge/leave` — Leave a shared fridge
- `/api/workout` — CRUD + Apple Health sync at `/api/workout/sync`
- `/api/vacation` — Toggle vacation mode (excludes day from analysis metrics)
- `/api/analysis` — Multi-day macro history with deficit calculations and weight data
- `/api/weight` — Weight tracking CRUD. POST logs/upserts, GET returns history, DELETE removes entry
- `/api/meals/suggest` — Structured recipe generation (POST). Returns 3 recipes with ingredients, steps, timers
- `/api/suggestions` — Quick log autocomplete from `quick_log_history`
- `/api/events/{date}` — PUT plans extra calories for a day, DELETE cancels (including a usual event); `/api/usual-events` GET/PUT
- `/api/recipes` — list/create; `/api/recipes/{id}` GET/PUT/DELETE; `/import` (text or url) and `/import-photo` return an unsaved draft; `/{id}/cooked-weight`; `/{id}/log`
- `/api/day` — the day plan; `/api/day/unlog` (undo a meal: a planned portion is deleted, food had in place of the meal is kept but unlinked); `/api/day/options` (other recipes for a slot); `/api/day/routine` (log / skip / unskip a routine item); `/api/routine` GET/PUT
- `/api/recipes/import-save` (link or text, saved directly), `/api/recipes/import-pdf` (+ `/{job_id}` to poll)
- `/api/plan` — GET the week's plan; `/generate` (Claude; starts a background job, poll `/generate/{job_id}`, since a plan can take longer than Cloudflare's ~100 s request limit), `/slot` (change a meal), `/grocery` (tick), `/log` (log my planned portion), `/prefs`
- `/mcp` — MCP endpoint (bearer token required). Served by the mounted MCP app, along with `/authorize`, `/token`, `/revoke`, `/.well-known/oauth-authorization-server`, `/.well-known/oauth-protected-resource/mcp`
- `/mcp-auth/consent` — GET consent page / POST approve or deny (registered in `server.py` from `mcp_auth.py`)

## Deployment

Production deploys via SCP to a GCP VM named `dietician` in `us-central1-f`, then `sudo systemctl restart dietician`. Python 3.14, venv at `~/dietician/venv`. Static file changes (index.html) don't need a restart but must be SCP'd to `~/dietician/static/index.html` (not just `~/dietician/`). The repo also contains a Helm chart (`Chart.yaml`, `values.yaml`, `templates/`) but Kubernetes is not used for production.

- **Traffic path:** Cloudflare (TLS on 443) → Caddy on `:80` (`/etc/caddy/Caddyfile`, routes by host) → app on `:8080` (`PORT=8080`). The Host header passes through, which `/mcp` transport security relies on.
- **Env vars** live in the systemd unit (`ANTHROPIC_API_KEY`, `SESSION_SECRET`, `BASE_URL`, `PORT`, `SYNC_TOKEN`). MCP client credentials (`MCP_CLIENT_ID`, `MCP_CLIENT_SECRET`) are in a root-only drop-in, `/etc/systemd/system/dietician.service.d/mcp.conf`; `sudo systemctl daemon-reload` after editing either.
- **New dependencies:** when `requirements.txt` changes, run `~/dietician/venv/bin/pip install -r requirements.txt` on the VM before restarting.
- **Debugging the connector:** `sudo journalctl -u dietician` — a working sign-in shows `/authorize` → `/mcp-auth/consent` → "MCP connector approved for user …" → `POST /token` 200 → `POST /mcp` 200s.

## Key Patterns

- **Ownership checks**: every by-ID write is scoped in SQL (`WHERE id = ? AND user_id = ?`, or the resolved fridge ID for fridge items) and returns whether a row changed; routes turn `False` into 404. Keep new by-ID functions scoped the same way.
- **User identification**: Google OAuth `sub` claim stored in session as `user_id`. Per-user targets stored in DB `users` table (calories_min, calories_max, protein_target, fiber_target, weight_target, timezone).
- **Timezone handling**: Frontend sends IANA timezone via `X-Timezone` header. Server's `get_client_date(request)` uses it to compute the correct local date. User's timezone is persisted in DB for future use.
- **Claude API responses**: Expected as raw JSON (no markdown fences). The engine strips fences as a fallback. Three chat response types: `log` (food entry), `suggest` (meal ideas), `chat` (general). The system prompt includes current macro totals and fridge inventory for context.
- **Photo scan flow**: Backend analyzes but does NOT auto-save. Frontend shows a review modal with editable item quantities (assumed portions), delete buttons, and a Re-estimate button. Re-estimate calls `/api/estimate` (not `/api/chat`) to avoid auto-logging. Applies to food photos, fridge photos, and receipt scans.
- **DB migrations**: `init_db()` uses try/except around ALTER TABLE statements to add columns idempotently — if the column already exists, the OperationalError is silently caught. New columns must be added this way.
- **Fridge sharing**: `fridge_items` table is keyed on `(user_id, name)`. Users can create a shared fridge group (6-char hex code) — members of the same `fridge_group` share one fridge. `get_fridge_id(user_id)` resolves to the group ID if set, else the user's own ID. All fridge DB functions take this resolved ID as first argument.
- **Quick log dedup**: `quick_log_history` stores descriptions lowercased, uses UPSERT to increment `times_used` on repeats. Powers the autocomplete suggestions endpoint.
- **Drink detection**: `db.py` has a `DRINK_KEYWORDS` tuple (~40 terms). `get_drinks_range()` scans food log descriptions for keyword matches to compute drink counts/calories per day for analysis.
- **Weekly budget**: the calorie target everywhere (`compute_day`, `/api/today`, MCP `get_today`, chat prompts) is the day's budget from `energy.week_summary`. Past days with no food logged count as on budget. Deficits in `week_summary` are positive (burn - eaten); `compute_history` keeps the older sign (eaten - burn, negative = deficit).
- **Workout resolution chain**: DB entry for today → most recent previous DB entry → config defaults by weekday. Supports manual entry and Apple Health sync via iOS Shortcuts.
- **Apple Health sync**: `POST /api/workout/sync` accepts token+email auth (no browser session). Uses `SYNC_TOKEN` env var. Body: `active_calories` and `steps` are the day's running totals, stored in `daily_activity` (upsert keeps the larger value, so repeated syncs are safe); a non-empty `workouts` list also labels the day in `workout_log`. Fuzzy key matching (`"calori"`, `"step"` in key) for iOS Shortcut compatibility.
- **Calorie deficit**: see Weekly budget. Analysis tab shows deficit per day vs that day's burn and a cumulative summary with weight loss estimate (3500 cal = 1 lb). Vacation days are excluded from metrics and shrink the weekly goal (500 per vacation day).
- **Weight tracking**: `weight_log` table with UNIQUE(user_id, log_date). Weight is logged from the profile modal (current weight + goal weight target). Analysis shows weight chart with goal line when 2+ entries exist. `/api/today` returns today's weight and latest weight entry.
- **Food log entries**: Support share (native Web Share API), quantity multiplier (1-4x in edit modal), and re-estimation (calls `/api/estimate` for fresh calorie estimate without logging). Ordered descending (latest at top).
- **Meals tab (guided cooking)**: Replaces the old grocery tab. `generate_meal_ideas()` in `meal_engine.py` returns 3 structured recipes with ingredients, fridge matches, and step-by-step instructions with optional `timer_seconds` per step. Frontend renders recipe cards; tapping one enters cook mode (ingredients checklist → one-step-at-a-time with visual countdown timers → log meal on completion). "More Ideas" replaces cards with fresh suggestions. Cuisine selector: Surprise me, Indian, Mexican, Thai, Italian, Chinese, American, Mediterranean.
- **MCP connector auth**: one pre-registered OAuth client (no dynamic registration), locked to Claude's callback `https://claude.ai/api/mcp/auth_callback` (override with `MCP_REDIRECT_URIS`). Codes and tokens are stored only as SHA-256 hashes (`mcp_auth_requests`, `mcp_auth_codes`, `mcp_tokens`). Access tokens last 1h; refresh tokens last 60 days and rotate on use, and reusing a rotated refresh token revokes the whole grant. `token_auth_method_shim` accepts both `client_secret_basic` and `client_secret_post`. `MCP_DEV_TOKEN` + `MCP_DEV_USER` give a static token for local testing only; never set them in production.
- **MCP tool dates**: MCP calls carry no `X-Timezone` header, so tools use `tools.get_user_today(user_id)` from the stored `users.timezone` (updated whenever the user opens the website). Entries logged through the connector have `source` `mcp_text` or `mcp_photo`.
- **MCP tools**: 21 tools. Beyond the core set: `plan_event`, `cancel_event`, `list_recipes`, `get_recipe`, `save_recipe` (Claude extracts from a screenshot in the Claude app and passes per-ingredient grams/macros), `set_cooked_weight`, `log_recipe_portion`, `get_meal_plan`, `log_planned_meal`.
- **Prompt caching**: `_call_claude(..., cache=True)` (chat, recipe import, week plan) marks the system blocks and the end of the chat history as cache breakpoints (5-minute TTL). The chat's system prompt is only the stable part (instructions, then the recipe library). Today's numbers, plan and fridge change with every message, so they go in the new user turn (`CURRENT CONTEXT ... USER MESSAGE: ...`) after the cached prefix. Keep anything that changes per message out of the system blocks, or every call pays to write the cache again.
- **Chat**: `/api/chat` sends today's earlier messages as conversation turns (`meal_engine._as_turns`) plus a week summary (`week_context`) and a morning-after note. The prompt also carries the day plan and recipe library (`_plan_context`). Reply types: `log` (food, or `routine`/`meal` to log from the plan; `for_meal` marks food or a routine item as had in place of a meal, stored as a `slot:<meal>` ref, and `food_log.meal_ref` can hold several refs separated by `|`; the reply says how the rest of the day's portions changed), `suggest` (recipe ids shown as cards), `swap` (change a planned meal), `show_day`, `plan_event`, `chat`. Replies stay short: never a whole menu as text.
- **Calibration**: `energy.calibration` compares the 28 days before the week (logged intake vs weigh-in slope) with predicted burn and scales burn within ±15%; cached per user and week for an hour. `energy.weight_trend` is an EWMA for charts.
- **MCP tool results**: tools return dicts that reach Claude as JSON text content. Writes return the updated day (totals plus `remaining`) so Claude can confirm without a second call. Raise `tools.ToolError` for anticipated bad input; `mcp_server._call` turns it into a readable `is_error` result, while any other exception shows Claude only a generic error. `log_food` takes a free-text `portion` (appended to the description) because `food_log.quantity` is a display multiplier that totals ignore; for the same reason `update_food` has no quantity input.
