"""
Personal Dietician — Server
Chat-first interface with food logging and on-demand recipes.
"""

from __future__ import annotations
from typing import Literal, Optional, List

import asyncio
import logging
import base64
from datetime import date, datetime, timedelta
from contextlib import asynccontextmanager
from zoneinfo import ZoneInfo

from fastapi import FastAPI, UploadFile, File, Form, HTTPException, Request, Depends
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse, Response
from fastapi.middleware.cors import CORSMiddleware
from starlette.middleware.sessions import SessionMiddleware
from pydantic import BaseModel, Field

import errors
import tools
import recipes
import energy
import photos
import planner
import usage
import meal_engine
import mcp_auth
import mcp_server
from config import HOST, PORT, ANTHROPIC_API_KEY, WORKOUTS, SOCIAL_DAYS, SESSION_SECRET, SYNC_TOKEN
from auth import login as auth_login, callback as auth_callback, me as auth_me, logout as auth_logout, require_auth
from db import get_user, update_user_targets, update_user_timezone, update_user_body, upsert_activity
from db import get_usual_events as db_get_usual_events
from db import (get_workout, get_latest_workout, set_workout, delete_workout,
    get_workouts_range, get_drinks_range, set_vacation, unset_vacation,
    is_vacation, get_vacation_range)
from db import log_weight, get_weight, get_weight_range, get_latest_weight, delete_weight
from db import (
    init_db, get_fridge_items, add_fridge_item, add_fridge_items_bulk,
    remove_fridge_item, remove_fridge_item_by_id, clear_fridge,
    update_fridge_item,
    get_fridge_id, set_fridge_group, get_fridge_group_members, migrate_fridge_items,
    add_food_log_entry, get_food_log, delete_food_log_entry, food_log_entry_exists,
    update_food_log_entry, get_food_log_totals, get_food_log_history,
    check_food_log_for_keyword,
    ack_reminder,
    save_quick_log, get_frequent_quick_logs, search_quick_logs,
    log_purchases_bulk, get_purchase_frequency,
    save_chat_message, get_chat_history,
)
from meal_engine import process_chat_message, analyze_food_photo, analyze_fridge_photo, analyze_receipt_photo, generate_meal_ideas, generate_custom_recipe

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(name)s] %(levelname)s: %(message)s", datefmt="%H:%M:%S")
logger = logging.getLogger("dietician.server")


mcp_app = mcp_server.build_app()


@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db()
    logger.info("Database initialized")
    if not ANTHROPIC_API_KEY:
        logger.warning("ANTHROPIC_API_KEY not set")
    async with mcp_server.mcp.session_manager.run():
        yield

app = FastAPI(title="Personal Dietician", lifespan=lifespan)
app.add_middleware(SessionMiddleware, secret_key=SESSION_SECRET)
app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["*"], allow_headers=["*"])


# ── Timezone Helper ──────────────────────────────

def get_client_date(request: Request, fallback: Optional[str] = None) -> str:
    if fallback:
        return fallback
    tz_name = request.headers.get("X-Timezone")
    if tz_name:
        try:
            tz = ZoneInfo(tz_name)
            return str(datetime.now(tz).date())
        except Exception:
            pass
    return str(date.today())


# ── Auth Routes ──────────────────────────────────

app.get("/auth/login")(auth_login)
app.get("/auth/callback")(auth_callback)
app.get(mcp_auth.CONSENT_PATH)(mcp_auth.consent_get)
app.post(mcp_auth.CONSENT_PATH)(mcp_auth.consent_post)
app.get("/auth/me")(auth_me)
app.get("/auth/logout")(auth_logout)


# ── Models ───────────────────────────────────────

class ChatRequest(BaseModel):
    message: str
    date: Optional[str] = None

class FridgeItemRequest(BaseModel):
    name: str
    category: str = "other"
    quantity: str = ""

class UpdateFoodLogRequest(BaseModel):
    calories: Optional[int] = None
    protein: Optional[int] = None
    fiber: Optional[int] = None
    description: Optional[str] = None
    quantity: Optional[int] = None
    re_estimate: bool = False

class BulkFridgeItem(BaseModel):
    name: str
    quantity: str = ""
    category: str = "other"

class BulkFridgeRequest(BaseModel):
    items: List[BulkFridgeItem]
    source: str = "manual"
    store: str = ""

class DirectFoodLogRequest(BaseModel):
    date: str
    description: str
    calories: int
    protein: int
    fiber: int = 0
    source: str = "photo"
    meal: Optional[Literal["breakfast", "lunch", "snack", "dinner"]] = None   # had as this meal

class UpdateFridgeItemRequest(BaseModel):
    name: Optional[str] = None
    quantity: Optional[str] = None
    category: Optional[str] = None

class UpdateProfileRequest(BaseModel):
    calories_max: Optional[int] = None
    protein_target: int
    fiber_target: int
    weight_target: Optional[float] = None
    current_weight: Optional[float] = None
    tdee: Optional[int] = None
    sex: Optional[Literal["m", "f"]] = None
    birth_year: Optional[int] = Field(None, ge=1900, le=2020)
    height_cm: Optional[float] = Field(None, ge=100, le=250)

class WorkoutRequest(BaseModel):
    time: str = ""
    duration_min: int = 45
    label: str = ""
    calories_burned: int = 0
    source: str = "manual"

class AppleHealthSyncRequest(BaseModel):
    date: str = ""
    workouts: list = []
    active_calories: float = 0
    total_duration_min: float = 0

class WeightRequest(BaseModel):
    date: Optional[str] = None
    weight: float

class MealIdeasRequest(BaseModel):
    meal_type: str = "dinner"
    servings: int = 2
    cuisine: str = ""
    query: Optional[str] = None


# ── Helper: get user targets ────────────────────

get_user_targets = tools.get_user_targets


# ── Profile ──────────────────────────────────────

@app.put("/api/profile")
async def update_profile(req: UpdateProfileRequest, request: Request):
    user_id = require_auth(request)
    current = get_user_targets(user_id)
    update_user_targets(user_id, req.calories_max or current["calories_max"], req.protein_target,
                        req.fiber_target, req.weight_target, req.tdee or current["tdee"])
    update_user_body(user_id, req.sex, req.birth_year, req.height_cm)
    if req.current_weight:
        today = get_client_date(request)
        log_weight(user_id, today, req.current_weight)
    return {"status": "updated"}


# ── Weight Tracking ─────────────────────────────

@app.post("/api/weight")
async def post_weight(req: WeightRequest, request: Request):
    user_id = require_auth(request)
    log_date = req.date or get_client_date(request)
    log_weight(user_id, log_date, req.weight)
    return {"status": "logged", "date": log_date, "weight": req.weight}

@app.get("/api/weight")
async def get_weight_history(request: Request, days: int = 30):
    user_id = require_auth(request)
    ref = get_client_date(request)
    from datetime import timedelta as td
    start = str(date.fromisoformat(ref) - td(days=days))
    entries = get_weight_range(user_id, start, ref)
    latest = get_latest_weight(user_id)
    return {"entries": entries, "latest": latest}

@app.delete("/api/weight/{log_date}")
async def remove_weight(log_date: str, request: Request):
    user_id = require_auth(request)
    delete_weight(user_id, log_date)
    return {"status": "deleted"}


# ── Chat Endpoint (main interface) ───────────────

def _day_change(before, after):
    """' Lunch is now 480 cal, dinner 560.' when logging changed the portions still to come."""
    was = {x["meal"]: x for x in before["items"] if x["kind"] == "meal" and x.get("portion") and not x["logged"]}
    changes = []
    for x in after["items"]:
        if x["kind"] == "meal" and x.get("portion") and not x["logged"] and x["meal"] in was:
            if abs(x["portion"]["calories"] - was[x["meal"]]["portion"]["calories"]) >= 20:
                changes.append(f"{x['label'].lower()} {x['portion']['calories']} cal")
    if not changes:
        return ""
    text = ", ".join(changes)
    return f" Rest of today adjusted: {text[0].upper() + text[1:]}."


@app.post("/api/chat")
async def chat(req: ChatRequest, request: Request):
    user_id = require_auth(request)
    if not ANTHROPIC_API_KEY:
        raise HTTPException(status_code=500, detail="ANTHROPIC_API_KEY not configured")
    log_date = req.date or get_client_date(request)

    try:
        result = await process_chat_message(user_id, req.message, plan_date=date.fromisoformat(log_date))

        save_chat_message(user_id, "user", req.message, log_date)
        kind = result.get("type")

        for_meal = result.get("for_meal") if result.get("for_meal") in planner.MEALS else None
        if kind == "log" and (result.get("routine") or result.get("meal")):
            # A routine item or a planned meal: log it from the plan, then say how the day changed.
            before = await asyncio.to_thread(planner.get_day, user_id, log_date)
            try:
                if result.get("routine"):
                    after = planner.log_routine(user_id, result["routine"], log_date, for_meal)
                    what = result["routine"] + (f" as your {for_meal}" if for_meal else "")
                else:
                    planner.log_planned_meal(user_id, log_date, result["meal"])
                    after = planner.get_day(user_id, log_date)
                    what = f"your {result['meal']}"
                msg = f"Logged {what}." + _day_change(before, after)
            except tools.ToolError as e:
                msg, after = f"I couldn't log that: {e}", before
            save_chat_message(user_id, "assistant", msg, log_date)
            return {"type": "log", "message": msg, "day": after}

        if kind == "swap":
            try:
                day = result.get("date") or log_date
                planner.set_slot(user_id, day, result.get("meal", ""), result.get("recipe_id"))
                msg = result.get("message") or "Plan updated."
                out = {"type": "swap", "message": msg, "date": day, "day": planner.get_day(user_id, day)}
            except (tools.ToolError, ValueError, TypeError) as e:
                msg = f"I couldn't change the plan: {e}"
                out = {"type": "chat", "message": msg}
            save_chat_message(user_id, "assistant", msg, log_date)
            return out

        if kind == "show_day":
            day = result.get("date") or log_date
            try:
                date.fromisoformat(day)
            except ValueError:
                day = log_date
            msg = result.get("message") or "Here's the plan."
            save_chat_message(user_id, "assistant", msg, log_date)
            return {"type": "show_day", "message": msg, "date": day}

        if kind == "log":
            before = await asyncio.to_thread(planner.get_day, user_id, log_date)
            cal = result.get("calories", 0)
            prot = result.get("protein", 0)
            fib = result.get("fiber", 0)
            desc = result.get("description", req.message)
            for_meal = for_meal or "snack"      # food eaten outside a meal still goes somewhere on the day
            add_food_log_entry(log_date, user_id, desc, cal, prot, fib, source="chat",
                               meal_ref=f"slot:{for_meal}")
            save_quick_log(desc, cal, prot, fib)
            after = planner.get_day(user_id, log_date)
            msg = (f"Logged: {desc} ({cal} cal, {prot}g protein, {fib}g fiber)"
                   + (f" as your {for_meal}." if for_meal else ".") + _day_change(before, after))
            save_chat_message(user_id, "assistant", msg, log_date)
            return {
                "type": "log",
                "description": desc,
                "calories": cal,
                "protein": prot,
                "fiber": fib,
                "message": msg,
                "day": after,
            }
        elif result.get("type") == "plan_event":
            try:
                tools.plan_event(user_id, result.get("label", ""), result.get("calories", 0), result.get("date"))
                msg = result.get("message") or f"Planned {result.get('label')} on {result.get('date')}."
            except tools.ToolError as e:
                msg = f"I couldn't plan that: {e}"
            save_chat_message(user_id, "assistant", msg, log_date)
            return {"type": "plan_event", "message": msg, "date": result.get("date")}
        elif result.get("type") == "suggest":
            msg = result.get("message", "")
            ids = [i for i in (result.get("recipe_ids") or []) if isinstance(i, int)][:3]
            meal = result.get("meal") if result.get("meal") in planner.MEALS else None
            # Size each card like the day plan would: that meal's portion, or what's left today.
            target, over = planner.suggestion_target(user_id, log_date, meal or "snack")
            cards = []
            for rid in ids:
                try:
                    r = recipes._get(user_id, rid)
                except tools.ToolError:
                    continue
                cards.append({"id": r["id"], "title": r["title"], "cook_minutes": r.get("cook_minutes") or 0,
                              "no_cook": recipes.no_cook(r), "per_serving": recipes.per_serving(r),
                              "portion": recipes.portion_for(r, target), "over_budget": over, "meal": meal})
            save_chat_message(user_id, "assistant", msg + "".join(f"\n• {c['title']}" for c in cards), log_date)
            return {"type": "suggest", "message": msg, "recipes": cards}
        else:
            msg = result.get("message", "")
            save_chat_message(user_id, "assistant", msg, log_date)
            return {"type": "chat", "message": msg}

    except HTTPException:
        raise
    except Exception as e:
        status, msg = errors.friendly(e, "reading your message")
        raise HTTPException(status_code=status, detail=msg)


@app.exception_handler(Exception)
async def unexpected_error(request: Request, exc: Exception):
    """Any error a route didn't handle: a plain message with a reference, never a bare 500."""
    from fastapi.responses import JSONResponse
    status, msg = errors.friendly(exc, f"handling {request.method} {request.url.path}")
    return JSONResponse({"detail": msg}, status_code=status)


# ── Health ───────────────────────────────────────

@app.get("/api/health")
async def health():
    return {"status": "ok", "time": datetime.now().isoformat()}


# ── Today Summary ────────────────────────────────

@app.get("/api/today")
async def get_today(request: Request, client_date: Optional[str] = None):
    user_id = require_auth(request)
    today = client_date or get_client_date(request)

    # Update stored timezone if sent
    tz_name = request.headers.get("X-Timezone")
    if tz_name:
        user = get_user(user_id)
        if user and user.get("timezone") != tz_name:
            update_user_timezone(user_id, tz_name)

    out = tools.compute_day(user_id, today)
    photos.attach(get_fridge_id(user_id), entries=out.get("entries"))
    return out


class DayStatusRequest(BaseModel):
    date: str = Field(..., pattern=r"^\d{4}-\d{2}-\d{2}$")
    status: Literal["complete", "untracked", "auto"]

@app.put("/api/day-status")
async def day_status(req: DayStatusRequest, request: Request):
    """Say whether a past day's log is complete (a missing meal was skipped) or not tracked."""
    user_id = require_auth(request)
    if req.date >= get_client_date(request):
        raise HTTPException(status_code=400, detail="Only past days can be marked.")
    energy.set_day_status(user_id, req.date, req.status)
    return {"ok": True}

@app.post("/api/week/reset")
async def week_reset(request: Request):
    """Start this week over: the earlier days count as on budget."""
    user_id = require_auth(request)
    return {"days": energy.reset_week(user_id, get_client_date(request))}


# ── Planned events ──────────────────────────────

class EventRequest(BaseModel):
    label: str
    calories: int

class UsualEventsRequest(BaseModel):
    events: list


def _tool(fn, *args):
    try:
        return fn(*args)
    except tools.ToolError as e:
        raise HTTPException(status_code=400, detail=str(e))


def _tool404(fn, *args):
    """Like _tool, but a missing (or someone else's) record is a 404."""
    try:
        return fn(*args)
    except tools.ToolError as e:
        raise HTTPException(status_code=404 if str(e).startswith("No recipe") else 400, detail=str(e))


@app.put("/api/events/{event_date}")
async def put_event(event_date: str, req: EventRequest, request: Request):
    user_id = require_auth(request)
    _tool(tools.plan_event, user_id, req.label, req.calories, event_date)
    return {"status": "saved"}

@app.delete("/api/events/{event_date}")
async def remove_event(event_date: str, request: Request):
    user_id = require_auth(request)
    _tool(tools.cancel_event, user_id, event_date)
    return {"status": "cancelled"}

@app.get("/api/usual-events")
async def get_usual_events_route(request: Request):
    user_id = require_auth(request)
    return {"usual_events": db_get_usual_events(user_id)}

@app.put("/api/usual-events")
async def put_usual_events(req: UsualEventsRequest, request: Request):
    user_id = require_auth(request)
    return _tool(tools.set_usual_events, user_id, req.events)


# ── Vacation ───────────────────────────────────

@app.post("/api/vacation")
async def toggle_vacation(request: Request, log_date: Optional[str] = None):
    user_id = require_auth(request)
    d = log_date or get_client_date(request)
    if is_vacation(user_id, d):
        unset_vacation(user_id, d)
        return {"status": "removed", "is_vacation": False}
    else:
        set_vacation(user_id, d)
        return {"status": "set", "is_vacation": True}


# ── Workout ─────────────────────────────────────

@app.put("/api/workout")
async def update_workout(req: WorkoutRequest, request: Request, log_date: Optional[str] = None):
    user_id = require_auth(request)
    d = log_date or get_client_date(request)
    set_workout(user_id, d, time=req.time, duration_min=req.duration_min,
                label=req.label, calories_burned=req.calories_burned, source=req.source)
    return {"status": "saved"}

@app.delete("/api/workout")
async def remove_workout(request: Request, log_date: Optional[str] = None):
    user_id = require_auth(request)
    d = log_date or get_client_date(request)
    set_workout(user_id, d, time="", duration_min=0, label="Rest Day", calories_burned=0, source="manual")
    return {"status": "rest_day"}

@app.post("/api/workout/sync")
async def sync_apple_health(request: Request, token: Optional[str] = None, user_email: Optional[str] = None):
    # Auth: either session cookie or sync token + email
    user_id = None
    try:
        user_id = require_auth(request)
    except Exception:
        pass
    if not user_id:
        if not SYNC_TOKEN or token != SYNC_TOKEN:
            raise HTTPException(status_code=401, detail="Invalid sync token")
        if not user_email:
            raise HTTPException(status_code=400, detail="user_email required with token auth")
        from db import get_conn
        conn = get_conn()
        row = conn.execute("SELECT google_id FROM users WHERE email = ?", (user_email,)).fetchone()
        conn.close()
        if not row:
            raise HTTPException(status_code=404, detail="User not found")
        user_id = row["google_id"]

    body = await request.json()
    logger.info(f"Workout sync body: {body}")
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="Expected a JSON object")

    def number(exact, fuzzy):
        # Exact keys first, then any key containing `fuzzy` (iOS Shortcuts names vary).
        for k in exact:
            if body.get(k) is not None:
                return body[k]
        for k, v in body.items():
            if fuzzy in k.lower() and isinstance(v, (int, float, str)):
                return v
        return 0

    def to_int(v):
        try:
            return max(0, int(float(v or 0)))
        except (TypeError, ValueError):
            return 0

    cal = to_int(number(("active_calories", "active calories", "active_energy"), "calori"))
    steps = to_int(number(("steps",), "step"))
    dur = to_int(body.get("total_duration_min", 0))
    raw_date = body.get("date", "")
    d = raw_date if isinstance(raw_date, str) and len(raw_date) == 10 else get_client_date(request)
    if is_vacation(user_id, d):
        return {"status": "skipped", "message": "Vacation day — sync skipped"}
    if cal <= 0 and steps <= 0:
        return {"status": "skipped", "message": "No active calories or steps to sync"}
    # Day totals (workouts + walks). Counted toward burn by energy.py.
    upsert_activity(user_id, d, cal, steps)
    workouts = body.get("workouts") or []
    if isinstance(workouts, list) and workouts:
        # Named workouts only label the day; calories come from the day's Active Energy.
        labels = [w.get("type", "Workout") if isinstance(w, dict) else str(w) for w in workouts[:3]]
        first_time = workouts[0].get("start_time", "") if isinstance(workouts[0], dict) else ""
        set_workout(user_id, d, time=first_time, duration_min=dur,
                    label=", ".join(labels), calories_burned=cal, source="apple_health")
    return {"status": "synced", "date": d, "active_calories": cal, "steps": steps}


# ── Food Log ─────────────────────────────────────

@app.get("/api/food-log")
async def get_user_food_log(request: Request, log_date: Optional[str] = None):
    user_id = require_auth(request)
    d = log_date or get_client_date(request)
    entries = get_food_log(d, user_id)
    totals = get_food_log_totals(d, user_id)
    targets = get_user_targets(user_id)
    return {
        "date": d,
        "user_id": user_id,
        "entries": entries,
        "totals": totals,
        "targets": {
            "calories": targets["calories_max"],
            "protein": targets["protein_target"],
            "fiber": targets["fiber_target"],
        },
    }

@app.post("/api/food-log")
async def direct_food_log(req: DirectFoodLogRequest, request: Request):
    user_id = require_auth(request)
    add_food_log_entry(req.date, user_id, req.description, req.calories, req.protein, req.fiber, source=req.source,
                       meal_ref=f"slot:{req.meal}" if req.meal else "")
    save_quick_log(req.description, req.calories, req.protein, req.fiber)
    return {"status": "logged"}

@app.delete("/api/food-log/{entry_id}")
async def remove_food_log(entry_id: int, request: Request):
    user_id = require_auth(request)
    if not delete_food_log_entry(user_id, entry_id):
        raise HTTPException(status_code=404, detail="Entry not found")
    return {"status": "deleted"}

@app.put("/api/food-log/{entry_id}")
async def edit_food_log(entry_id: int, req: UpdateFoodLogRequest, request: Request):
    user_id = require_auth(request)
    if not food_log_entry_exists(user_id, entry_id):
        raise HTTPException(status_code=404, detail="Entry not found")
    if req.re_estimate and req.description:
        if not ANTHROPIC_API_KEY:
            raise HTTPException(status_code=500, detail="ANTHROPIC_API_KEY not configured")
        try:
            result = await process_chat_message(user_id, f"had {req.description}")
            cal = result.get("calories", 0)
            prot = result.get("protein", 0)
            fib = result.get("fiber", 0)
            update_food_log_entry(user_id, entry_id, cal, prot, fib, description=req.description)
            return {"status": "re_estimated", "calories": cal, "protein": prot, "fiber": fib}
        except Exception as e:
            status, msg = errors.friendly(e, "re-estimating that entry")
            raise HTTPException(status_code=status, detail=msg)
    else:
        cal = req.calories or 0
        prot = req.protein or 0
        fib = req.fiber or 0
        update_food_log_entry(user_id, entry_id, cal, prot, fib, description=req.description, quantity=req.quantity)
        return {"status": "updated"}


@app.post("/api/estimate")
async def estimate_macros(req: ChatRequest, request: Request):
    user_id = require_auth(request)
    if not ANTHROPIC_API_KEY:
        raise HTTPException(status_code=500, detail="ANTHROPIC_API_KEY not configured")
    try:
        result = await process_chat_message(user_id, f"had {req.message}")
        return {"calories": result.get("calories", 0), "protein": result.get("protein", 0), "fiber": result.get("fiber", 0), "description": result.get("description", req.message)}
    except Exception as e:
        status, msg = errors.friendly(e, "estimating that")
        raise HTTPException(status_code=status, detail=msg)


# ── Analysis ─────────────────────────────────────

@app.get("/api/analysis")
async def get_analysis(request: Request, days: int = 7):
    user_id = require_auth(request)
    ref_date = get_client_date(request)
    h = tools.compute_history(user_id, days, ref_date)
    history, targets, weight_data = h["history"], h["targets"], h["weight"]
    active_history = [d for d in history if not d["is_vacation"]]

    return {
        "user_id": user_id,
        "days": days,
        "history": history,
        "active_days": len(active_history),
        "targets": {
            # Chart reference line: the average daily budget (burn minus the 500/day share).
            "calories": (round(sum(d["adjusted_target"] for d in active_history) / len(active_history)) - 500
                         if active_history else targets["calories_max"]),
            "protein": targets["protein_target"],
            "fiber": targets["fiber_target"],
        },
        "weight": weight_data,
        "trend": h["trend"],
        "calibration": h["calibration"],
    }


# ── Photo Endpoints ──────────────────────────────

@app.post("/api/photo/food")
async def photo_analyze_meal(request: Request, file: UploadFile = File(...), note: str = Form("", max_length=1000)):
    user_id = require_auth(request)
    if not ANTHROPIC_API_KEY:
        raise HTTPException(status_code=500, detail="ANTHROPIC_API_KEY not configured")
    contents = await file.read()
    b64 = base64.b64encode(contents).decode("utf-8")
    media_type = file.content_type or "image/jpeg"
    logger.info(f"Food photo from {user_id}: {len(contents)} bytes, {media_type}")
    try:
        lib = {r["id"]: r for r in recipes.db.list_recipes(get_fridge_id(user_id))}
        result = await analyze_food_photo(b64, media_type, [(i, r["title"]) for i, r in lib.items()], note=note)
        rid = result.get("recipe_id")
        match = lib.get(int(rid)) if str(rid).isdigit() else None
        result["recipe_match"] = {"id": match["id"], "title": match["title"]} if match else None
        return {"status": "analyzed", "analysis": result}
    except Exception as e:
        logger.info(f"Food photo analysis failed for {user_id} ({len(contents)} bytes, {media_type})")
        status, msg = errors.friendly(e, "reading your photo")
        raise HTTPException(status_code=status, detail=msg)

# ── Recipes ──────────────────────────────────────

class RecipeImportRequest(BaseModel):
    text: Optional[str] = Field(None, max_length=30000)
    url: Optional[str] = Field(None, max_length=2000)

class RecipeLogRequest(BaseModel):
    grams: Optional[float] = None
    servings: Optional[float] = None
    date: Optional[str] = None

class CookedWeightRequest(BaseModel):
    grams: float
    batches: float = 1


async def _draft_from(user_id, text="", image_b64="", media_type="", source=""):
    if not ANTHROPIC_API_KEY:
        raise HTTPException(status_code=500, detail="ANTHROPIC_API_KEY not configured")
    try:
        draft = await meal_engine.extract_recipe(text=text, image_b64=image_b64, media_type=media_type)
    except Exception as e:
        logger.exception(f"Recipe import failed for {user_id}: {e}")
        raise HTTPException(status_code=502, detail="Couldn't read a recipe from that. Try pasting the text.")
    if draft.get("error"):
        raise HTTPException(status_code=400, detail=str(draft["error"])[:200])
    if source and source not in (draft.get("source") or ""):
        draft["source"] = ((draft.get("source") or "") + " " + source).strip()
    # Validated and totalled, but not saved: the user reviews it first.
    return {"draft": _tool(recipes.clean_recipe, draft)}


@app.post("/api/recipes/import")
async def import_recipe(req: RecipeImportRequest, request: Request):
    user_id = require_auth(request)
    if req.url:
        text = await asyncio.to_thread(_tool, recipes.fetch_page_text, req.url.strip())
        return await _draft_from(user_id, text=text, source=req.url.strip())
    if req.text and req.text.strip():
        return await _draft_from(user_id, text=req.text)
    raise HTTPException(status_code=400, detail="Paste recipe text or a link.")

@app.post("/api/recipes/import-photo")
async def import_recipe_photo(request: Request, file: UploadFile = File(...)):
    user_id = require_auth(request)
    contents = await file.read()
    logger.info(f"Recipe photo from {user_id}: {len(contents)} bytes, {file.content_type}")
    return await _draft_from(user_id, image_b64=base64.b64encode(contents).decode("utf-8"),
                             media_type=file.content_type or "image/jpeg")

@app.get("/api/recipes")
async def get_recipes(request: Request, query: Optional[str] = None, tag: Optional[str] = None):
    user_id = require_auth(request)
    recipes.ensure_art(user_id)        # draws pictures for new recipes, in the background
    return recipes.list_recipes(user_id, query, tag)

@app.get("/api/recipes/{recipe_id}/image/{kind}")
async def recipe_image(recipe_id: int, kind: str, request: Request):
    user_id = require_auth(request)
    img = _tool404(recipes.get_image, user_id, recipe_id, kind)
    # The URL carries the version, so the picture can be cached; the CSP keeps an SVG inert even
    # if it's opened on its own.
    return Response(content=img["data"], media_type=img["mime"], headers={
        "Cache-Control": "private, max-age=31536000, immutable",
        "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; sandbox",
        "X-Content-Type-Options": "nosniff"})

@app.post("/api/recipes/{recipe_id}/photo")
async def recipe_photo(recipe_id: int, request: Request, file: UploadFile = File(...)):
    user_id = require_auth(request)
    data = await file.read(recipes.MAX_PHOTO + 1)
    return _tool404(recipes.set_photo, user_id, recipe_id, data)

@app.delete("/api/recipes/{recipe_id}/photo")
async def recipe_photo_delete(recipe_id: int, request: Request):
    user_id = require_auth(request)
    return _tool404(recipes.remove_photo, user_id, recipe_id)

@app.post("/api/food-photo")
async def food_photo_save(request: Request, name: str = Form(..., max_length=80), file: UploadFile = File(...)):
    user_id = require_auth(request)
    return _tool(photos.save_food_photo, user_id, name, await file.read(recipes.MAX_PHOTO + 1))

@app.get("/api/food-photo/{key}")
async def food_photo_get(key: str, request: Request):
    user_id = require_auth(request)
    try:
        img = photos.get_food_photo(user_id, key)
    except tools.ToolError as e:
        raise HTTPException(status_code=404, detail=str(e))
    return Response(content=img["data"], media_type=img["mime"], headers={
        "Cache-Control": "private, max-age=31536000, immutable", "X-Content-Type-Options": "nosniff",
        "Content-Security-Policy": "default-src 'none'; sandbox"})

@app.delete("/api/food-photo/{key}")
async def food_photo_delete(key: str, request: Request):
    user_id = require_auth(request)
    try:
        return photos.delete_food_photo(user_id, key)
    except tools.ToolError as e:
        raise HTTPException(status_code=404, detail=str(e))

@app.post("/api/recipes/{recipe_id}/art")
async def recipe_redraw(recipe_id: int, request: Request):
    user_id = require_auth(request)
    return _tool404(recipes.redraw_art, user_id, recipe_id)

@app.post("/api/recipes")
async def create_recipe(request: Request):
    user_id = require_auth(request)
    return _tool(recipes.save_recipe, user_id, await request.json())

@app.get("/api/recipes/{recipe_id}")
async def get_recipe_route(recipe_id: int, request: Request, meal: Optional[str] = None):
    user_id = require_auth(request)
    return _tool404(recipes.get_recipe, user_id, recipe_id, meal)

@app.put("/api/recipes/{recipe_id}")
async def edit_recipe(recipe_id: int, request: Request):
    user_id = require_auth(request)
    return _tool404(recipes.update_recipe, user_id, recipe_id, await request.json())

@app.put("/api/recipes/{recipe_id}/cooked-weight")
async def cooked_weight(recipe_id: int, req: CookedWeightRequest, request: Request):
    user_id = require_auth(request)
    return _tool404(recipes.set_cooked_weight, user_id, recipe_id, req.grams, req.batches)

@app.post("/api/recipes/{recipe_id}/log")
async def log_recipe(recipe_id: int, req: RecipeLogRequest, request: Request):
    user_id = require_auth(request)
    d = req.date or get_client_date(request)
    return _tool404(recipes.log_recipe_portion, user_id, recipe_id, req.grams, req.servings, d)

@app.delete("/api/recipes/{recipe_id}")
async def remove_recipe(recipe_id: int, request: Request):
    user_id = require_auth(request)
    return _tool404(recipes.delete_recipe, user_id, recipe_id)


# ── Meal plan ────────────────────────────────────

class PlanGenerateRequest(BaseModel):
    week_start: Optional[str] = None
    notes: str = Field("", max_length=500)
    start: Optional[str] = Field(None, pattern=r"^\d{4}-\d{2}-\d{2}$")   # plan `days` days from here
    days: Optional[int] = Field(None, ge=1, le=7)

class PlanClearRequest(BaseModel):
    start: str = Field(..., pattern=r"^\d{4}-\d{2}-\d{2}$")
    days: int = Field(1, ge=1, le=7)

class PlanSlotRequest(BaseModel):
    date: str
    meal: str
    recipe_id: Optional[int] = None

class GroceryCheckRequest(BaseModel):
    week_start: str
    name: str
    checked: bool

class PlanLogRequest(BaseModel):
    date: str
    meal: str

class PlanPrefsRequest(BaseModel):
    foods: Optional[str] = Field(None, max_length=500)
    bake_day: Optional[int] = None
    meals: Optional[list] = None


class RoutineRequest(BaseModel):
    items: list = Field(default_factory=list, max_length=10)

class RoutineActionRequest(BaseModel):
    name: str = Field(..., max_length=60)
    date: Optional[str] = None
    action: Literal["log", "skip", "unskip"] = "log"

class UnlogMealRequest(BaseModel):
    meal: str = Field(..., max_length=20)
    date: Optional[str] = None

class ImportSaveRequest(BaseModel):
    url: Optional[str] = Field(None, max_length=2000)
    text: Optional[str] = Field(None, max_length=30000)
    own: bool = False          # written or dictated by the user ("Your recipe")


@app.get("/api/day")
async def get_day_route(request: Request, date: Optional[str] = None):
    user_id = require_auth(request)
    return _tool(planner.get_day, user_id, date or get_client_date(request))

@app.get("/api/day/options")
async def day_options(request: Request, meal: str, date: Optional[str] = None):
    user_id = require_auth(request)
    return _tool(planner.meal_options, user_id, date or get_client_date(request), meal)

@app.post("/api/day/routine")
async def day_routine(req: RoutineActionRequest, request: Request):
    user_id = require_auth(request)
    day = req.date or get_client_date(request)
    if req.action == "log":
        return _tool(planner.log_routine, user_id, req.name, day)
    return _tool(planner.skip_routine, user_id, req.name, day, req.action == "skip")

@app.post("/api/day/unlog")
async def day_unlog(req: UnlogMealRequest, request: Request):
    user_id = require_auth(request)
    return _tool(planner.unlog_meal, user_id, req.date or get_client_date(request), req.meal)

@app.get("/api/routine")
async def get_routine(request: Request):
    user_id = require_auth(request)
    return {"routine": planner.get_prefs(user_id)["routine"]}

@app.put("/api/routine")
async def put_routine(req: RoutineRequest, request: Request):
    user_id = require_auth(request)
    return {"routine": _tool(planner.set_routine, user_id, req.items)}

@app.post("/api/recipes/import-save")
async def import_save(req: ImportSaveRequest, request: Request):
    """Import every recipe in a link or pasted text straight into the library."""
    user_id = require_auth(request)
    if not ANTHROPIC_API_KEY:
        raise HTTPException(status_code=500, detail="ANTHROPIC_API_KEY not configured")
    try:
        return await recipes.import_and_save(user_id, url=req.url, text=req.text, own=req.own)
    except recipes.ToolError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        logger.exception(f"Recipe import failed for {user_id}: {e}")
        raise HTTPException(status_code=502, detail="Couldn't read a recipe from that. Try pasting the text.")

@app.post("/api/recipes/import-pdf")
async def import_pdf(request: Request, file: UploadFile = File(...)):
    user_id = require_auth(request)
    if not ANTHROPIC_API_KEY:
        raise HTTPException(status_code=500, detail="ANTHROPIC_API_KEY not configured")
    data = await file.read()
    if len(data) > 40_000_000:
        raise HTTPException(status_code=400, detail="That PDF is too big (40 MB max).")
    logger.info(f"Cookbook PDF from {user_id}: {len(data)} bytes")
    return _tool(recipes.start_pdf_import, user_id, data, file.filename or "")

@app.get("/api/recipes/import-pdf/{job_id}")
async def import_pdf_status(job_id: str, request: Request):
    user_id = require_auth(request)
    return _tool404(recipes.pdf_job, user_id, job_id)


@app.get("/api/plan")
async def get_plan_route(request: Request, week: Optional[str] = None):
    user_id = require_auth(request)
    return _tool(planner.get_plan, user_id, week)

@app.post("/api/plan/generate")
async def generate_plan(req: PlanGenerateRequest, request: Request):
    user_id = require_auth(request)
    if not ANTHROPIC_API_KEY:
        raise HTTPException(status_code=500, detail="ANTHROPIC_API_KEY not configured")
    return planner.start_generate(user_id, req.week_start, req.notes, req.start, req.days)

@app.post("/api/plan/clear")
async def clear_plan(req: PlanClearRequest, request: Request):
    """Empty the plan on the chosen days. Logged food stays."""
    user_id = require_auth(request)
    return _tool(planner.clear_plan, user_id, req.start, req.days)

@app.get("/api/usage")
async def api_usage(request: Request, days: int = 30):
    user_id = require_auth(request)
    return usage.summary(user_id, max(1, min(days, 365)))

@app.get("/api/plan/generate/{job_id}")
async def generate_plan_job(job_id: str, request: Request):
    user_id = require_auth(request)
    try:
        return planner.plan_job(user_id, job_id)
    except tools.ToolError as e:
        raise HTTPException(status_code=404, detail=str(e))

@app.put("/api/plan/slot")
async def plan_slot(req: PlanSlotRequest, request: Request):
    user_id = require_auth(request)
    return _tool(planner.set_slot, user_id, req.date, req.meal, req.recipe_id)

@app.put("/api/plan/grocery")
async def plan_grocery(req: GroceryCheckRequest, request: Request):
    user_id = require_auth(request)
    return _tool(planner.check_grocery, user_id, req.week_start, req.name, req.checked)

@app.post("/api/plan/log")
async def plan_log(req: PlanLogRequest, request: Request):
    user_id = require_auth(request)
    return _tool(planner.log_planned_meal, user_id, req.date, req.meal)

@app.put("/api/plan/prefs")
async def plan_prefs(req: PlanPrefsRequest, request: Request):
    user_id = require_auth(request)
    return _tool(planner.set_prefs, user_id, req.foods, req.bake_day, req.meals)


class ClientErrorReport(BaseModel):
    where: str = Field(max_length=100)
    message: str = Field(max_length=1000)


@app.post("/api/client-error")
async def client_error(req: ClientErrorReport, request: Request):
    """The browser reports failures the server never saw (e.g. an upload blocked on the way)."""
    user_id = require_auth(request)
    logger.warning(f"Client error from {user_id} in {req.where}: {req.message}")
    return {"status": "logged"}


@app.post("/api/photo/fridge")
async def analyze_fridge(request: Request, file: UploadFile = File(...)):
    require_auth(request)
    if not ANTHROPIC_API_KEY:
        raise HTTPException(status_code=500, detail="ANTHROPIC_API_KEY not configured")
    contents = await file.read()
    b64 = base64.b64encode(contents).decode("utf-8")
    media_type = file.content_type or "image/jpeg"
    try:
        items = await analyze_fridge_photo(b64, media_type)
        return {"status": "analyzed", "items": items}
    except Exception as e:
        status, msg = errors.friendly(e, "reading your fridge photo")
        raise HTTPException(status_code=status, detail=msg)

@app.post("/api/photo/receipt")
async def scan_receipt(request: Request, file: UploadFile = File(...)):
    require_auth(request)
    if not ANTHROPIC_API_KEY:
        raise HTTPException(status_code=500, detail="ANTHROPIC_API_KEY not configured")
    contents = await file.read()
    b64 = base64.b64encode(contents).decode("utf-8")
    media_type = file.content_type or "image/jpeg"
    try:
        result = await analyze_receipt_photo(b64, media_type)
        return {"status": "analyzed", "store": result.get("store", ""), "items": result.get("items", []), "total": result.get("total", "")}
    except Exception as e:
        status, msg = errors.friendly(e, "reading your receipt")
        raise HTTPException(status_code=status, detail=msg)


# ── Fridge ───────────────────────────────────────

@app.get("/api/fridge")
async def get_fridge(request: Request):
    user_id = require_auth(request)
    fid = get_fridge_id(user_id)
    return {"items": get_fridge_items(fid)}

@app.post("/api/fridge")
async def add_to_fridge(req: FridgeItemRequest, request: Request):
    user_id = require_auth(request)
    fid = get_fridge_id(user_id)
    add_fridge_item(fid, req.name, req.category, req.quantity)
    return {"status": "added", "grocery_ticked": planner.tick_from_fridge(user_id, [{"name": req.name, "quantity": req.quantity}])}

@app.post("/api/fridge/bulk")
async def bulk_add_fridge(req: BulkFridgeRequest, request: Request):
    user_id = require_auth(request)
    fid = get_fridge_id(user_id)
    items_dicts = [{"name": i.name, "quantity": i.quantity, "category": i.category} for i in req.items]
    add_fridge_items_bulk(fid, items_dicts)
    if req.source == "receipt" and req.store:
        purchase_items = [{"name": i.name, "quantity": i.quantity} for i in req.items]
        log_purchases_bulk(purchase_items, req.store)
    return {"status": "added", "count": len(req.items), "grocery_ticked": planner.tick_from_fridge(user_id, items_dicts)}

@app.put("/api/fridge/{item_id}")
async def update_fridge(item_id: int, req: UpdateFridgeItemRequest, request: Request):
    user_id = require_auth(request)
    if not update_fridge_item(get_fridge_id(user_id), item_id, req.name, req.quantity, req.category):
        raise HTTPException(status_code=404, detail="Item not found")
    return {"status": "updated"}

@app.delete("/api/fridge/{item_name}")
async def remove_from_fridge(item_name: str, request: Request):
    user_id = require_auth(request)
    fid = get_fridge_id(user_id)
    remove_fridge_item(fid, item_name)
    return {"status": "removed"}

@app.delete("/api/fridge/id/{item_id}")
async def remove_fridge_by_id(item_id: int, request: Request):
    user_id = require_auth(request)
    if not remove_fridge_item_by_id(get_fridge_id(user_id), item_id):
        raise HTTPException(status_code=404, detail="Item not found")
    return {"status": "removed"}

@app.delete("/api/fridge")
async def clear_all_fridge(request: Request):
    user_id = require_auth(request)
    fid = get_fridge_id(user_id)
    clear_fridge(fid)
    return {"status": "cleared"}


# ── Fridge Sharing ──────────────────────────────

@app.get("/api/fridge/share")
async def get_fridge_share_info(request: Request):
    user_id = require_auth(request)
    user = get_user(user_id)
    group = user.get("fridge_group", "") if user else ""
    if group:
        members = get_fridge_group_members(group)
        return {"shared": True, "code": group, "members": [{"name": m["name"], "picture": m["picture"]} for m in members]}
    return {"shared": False, "code": "", "members": []}

@app.post("/api/fridge/share")
async def create_fridge_share(request: Request):
    import secrets
    user_id = require_auth(request)
    user = get_user(user_id)
    if user.get("fridge_group"):
        return {"code": user["fridge_group"]}
    code = secrets.token_hex(3).upper()
    old_fid = get_fridge_id(user_id)
    set_fridge_group(user_id, code)
    migrate_fridge_items(old_fid, code)
    return {"code": code}

class JoinFridgeRequest(BaseModel):
    code: str

@app.post("/api/fridge/join")
async def join_fridge_share(req: JoinFridgeRequest, request: Request):
    user_id = require_auth(request)
    code = req.code.strip().upper()
    members = get_fridge_group_members(code)
    if not members:
        raise HTTPException(status_code=404, detail="Invalid share code")
    old_fid = get_fridge_id(user_id)
    set_fridge_group(user_id, code)
    if old_fid != code:
        migrate_fridge_items(old_fid, code)
    return {"status": "joined", "members": [{"name": m["name"], "picture": m["picture"]} for m in get_fridge_group_members(code)]}

@app.post("/api/fridge/leave")
async def leave_fridge_share(request: Request):
    user_id = require_auth(request)
    set_fridge_group(user_id, "")
    return {"status": "left"}


# ── Meal Ideas ────────────────────────────────────

@app.post("/api/meals/suggest")
async def suggest_meals(req: MealIdeasRequest, request: Request):
    user_id = require_auth(request)
    if not ANTHROPIC_API_KEY:
        raise HTTPException(status_code=500, detail="ANTHROPIC_API_KEY not configured")
    try:
        log_date = get_client_date(request)
        if req.query:
            recipes = await generate_custom_recipe(user_id, req.query, req.servings)
        else:
            recipes = await generate_meal_ideas(user_id, req.meal_type, req.servings, req.cuisine, plan_date=date.fromisoformat(log_date))
        return {"recipes": recipes}
    except Exception as e:
        status, msg = errors.friendly(e, "coming up with meal ideas")
        raise HTTPException(status_code=status, detail=msg)


# ── Quick Log Suggestions ───────────────────────

@app.get("/api/suggestions")
async def quick_log_suggestions(request: Request, q: Optional[str] = None):
    require_auth(request)
    if q and len(q) >= 2:
        return {"suggestions": search_quick_logs(q)}
    return {"suggestions": get_frequent_quick_logs(10)}


# ── Serve Frontend ───────────────────────────────

import os
static_dir = os.path.join(os.path.dirname(__file__), "static")
if os.path.exists(static_dir):
    app.mount("/static", StaticFiles(directory=static_dir), name="static")
    @app.get("/")
    async def serve_frontend():
        return FileResponse(os.path.join(static_dir, "index.html"), headers={"Cache-Control": "no-cache, must-revalidate"})


# ── MCP endpoint: /mcp, OAuth (/authorize, /token, /revoke) and .well-known metadata ──
# Mounted last so every route above takes precedence.
app.mount("/", mcp_app)


if __name__ == "__main__":
    import uvicorn
    logger.info(f"Starting Personal Dietician on http://{HOST}:{PORT}")
    uvicorn.run(app, host=HOST, port=PORT)
