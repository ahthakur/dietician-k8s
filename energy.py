"""Calorie burn and the weekly deficit budget (docs/weekly-deficit-plan.md, phase 1).

The goal is a 3,500 kcal deficit per week (about 1 lb). It is counted over the week, Monday
to Sunday, so a big day is paid back by the days after it instead of being a failure.

Burn for a day = rest burn + counted activity:
- Rest burn is Mifflin-St Jeor BMR x 1.1 (resting plus digesting food), from the profile's
  sex, birth year and height and the latest logged weight (lbs). Without a full profile it
  falls back to the old manually entered TDEE.
- Counted activity is the larger of 70% of Apple Health Active Energy (watches overestimate
  exercise burn, by ~28% on average in a 2025 meta-analysis) and an estimate from steps plus
  70% of any manually logged workout. The steps path covers days without a watch.
- A day with no activity data counts as sedentary (BMR x 0.1).

Deficits here are positive numbers (burn - eaten). compute_history keeps its older sign
(eaten - burn, negative = deficit) for the Analysis tab.
"""

import time
from datetime import date, timedelta

import db

LB_TO_KG = 0.45359237
WEEKLY_DEFICIT = 3500
ACTIVITY_FACTOR = 0.7
WALK_KCAL_PER_KG_KM = 0.5     # net cost of walking, above rest
STRIDE_KM = 0.000762          # ~1,300 steps per km
REST_FACTOR = 1.1             # BMR + thermic effect of food
SEDENTARY_FACTOR = 0.1        # activity assumed (x BMR) on a day with no activity data
FLOORS = {"m": 1500, "f": 1200}
DEFAULT_FLOOR = 1200
TYPICAL_WINDOW_DAYS = 14      # recent days averaged to estimate the rest of the week's activity
CARRY_MAX = 1000              # most of last week's shortfall carried into this week
CALIBRATION_DAYS = 28         # window before the week used to check burn against the weight trend
CALIBRATION_MIN_LOGGED = 14   # logged food days needed in the window
CALIBRATION_MIN_WEIGHINS = 4
CALIBRATION_LIMIT = 0.15      # burn is never adjusted by more than +-15%
TREND_ALPHA = 0.1             # weight trend smoothing (exponential moving average per day)


def profile(user_id, ref_day, calibrate=True):
    """Rest burn and floor for a user. complete=False means the old TDEE fallback is in use.

    With calibrate, rest burn and counted activity are scaled by calibration() (learned
    from the weight trend), reported as "adjust".
    """
    prof = _base_profile(user_id, ref_day)
    adjust = calibration(user_id, ref_day)["adjust"] if calibrate and prof["complete"] else 1.0
    prof["adjust"] = adjust
    if adjust != 1.0:
        prof["rest"] = round(prof["rest"] * adjust)
        prof["sedentary"] = round(prof["sedentary"] * adjust)
    return prof


def _base_profile(user_id, ref_day):
    user = db.get_user(user_id) or {}
    w = db.get_latest_weight(user_id)
    kg = w["weight"] * LB_TO_KG if w and w["weight"] else None
    sex = user.get("sex") or ""
    birth_year = user.get("birth_year") or 0
    height_cm = user.get("height_cm") or 0
    floor = FLOORS.get(sex, DEFAULT_FLOOR)
    if kg and sex in FLOORS and birth_year and height_cm:
        age = date.fromisoformat(ref_day).year - birth_year
        bmr = 10 * kg + 6.25 * height_cm - 5 * age + (5 if sex == "m" else -161)
        return {"complete": True, "bmr": round(bmr), "rest": round(bmr * REST_FACTOR),
                "sedentary": round(bmr * SEDENTARY_FACTOR), "kg": kg, "floor": floor}
    tdee = user.get("tdee") or user.get("calories_max") or 2000
    return {"complete": False, "bmr": None, "rest": tdee, "sedentary": 0, "kg": kg, "floor": floor}


_calibration_cache = {}


def calibration(user_id, ref_day):
    """How far off the burn estimate has been, from the 28 days before ref_day's week.

    Implied burn = average logged intake - (weight trend slope x 3,500 per lb). The
    adjustment moves halfway from 1.0 toward implied / predicted, scaled down when fewer
    days were logged, and stays within +-15%. Needs 14 logged days and 4 weigh-ins over at
    least 14 days; otherwise 1.0. Cached per user and week for an hour.
    """
    d0 = date.fromisoformat(ref_day)
    week_start = d0 - timedelta(days=d0.weekday())
    key = (db.DB_PATH, user_id, str(week_start))
    hit = _calibration_cache.get(key)
    if hit and time.time() - hit[0] < 3600:      # late logs for last week still count within the hour
        return hit[1]
    end = week_start - timedelta(days=1)
    start = end - timedelta(days=CALIBRATION_DAYS - 1)
    result = {"adjust": 1.0, "status": "learning", "logged_days": 0, "weigh_ins": 0}
    weights = db.get_weight_range(user_id, str(start), str(end))
    food = db.get_food_totals_range(user_id, str(start), str(end))
    vacation = db.get_vacation_range(user_id, str(start), str(end))
    gaps = incomplete_days(user_id, str(start), str(end))
    logged = {d: v["calories"] for d, v in food.items() if d not in vacation and d not in gaps}
    result.update(logged_days=len(logged), weigh_ins=len(weights))
    span = ((date.fromisoformat(weights[-1]["log_date"]) - date.fromisoformat(weights[0]["log_date"])).days
            if len(weights) >= 2 else 0)
    if len(logged) >= CALIBRATION_MIN_LOGGED and len(weights) >= CALIBRATION_MIN_WEIGHINS and span >= 14:
        xs = [(date.fromisoformat(w["log_date"]) - start).days for w in weights]
        ys = [w["weight"] for w in weights]
        mx, my = sum(xs) / len(xs), sum(ys) / len(ys)
        slope = sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / sum((x - mx) ** 2 for x in xs)   # lb/day
        base = _base_profile(user_id, str(week_start))
        base["adjust"] = 1.0
        burns = day_burns(user_id, str(start), str(end), base)
        predicted = sum(burns[d]["burn"] for d in logged) / len(logged)
        implied = sum(logged.values()) / len(logged) - slope * 3500
        ratio = implied / predicted if predicted else 1.0
        confidence = min(1.0, len(logged) / 21)
        adjust = 1 + 0.5 * confidence * (ratio - 1)
        adjust = max(1 - CALIBRATION_LIMIT, min(1 + CALIBRATION_LIMIT, adjust))
        result.update(adjust=round(adjust, 3), status="calibrated", lb_per_week=round(slope * 7, 2),
                      predicted_burn=round(predicted), implied_burn=round(implied))
    _calibration_cache[key] = (time.time(), result)
    return result


def weight_trend(user_id, start, end):
    """Smoothed daily weight (exponential moving average; days between weigh-ins carry the
    last weight), so one salty or boozy day doesn't read as a gain."""
    first = db.get_weight_range(user_id, "0000-01-01", end)
    if not first:
        return []
    trend, last, out = None, None, []
    by_day = {w["log_date"]: w["weight"] for w in first}
    d, stop = date.fromisoformat(first[0]["log_date"]), date.fromisoformat(end)
    while d <= stop:
        ds = str(d)
        if ds in by_day:
            last = by_day[ds]
        trend = last if trend is None else trend + TREND_ALPHA * (last - trend)
        if ds >= start:
            out.append({"date": ds, "trend": round(trend, 1)})
        d += timedelta(days=1)
    return out


def counted_activity(prof, activity, workout):
    """Activity calories to count for a day, or None if the day has no activity data."""
    ae = (activity or {}).get("active_energy") or 0
    steps = (activity or {}).get("steps") or 0
    manual = 0
    if workout and workout.get("calories_burned"):
        if workout.get("source") == "apple_health":
            ae = max(ae, workout["calories_burned"])   # older syncs stored Active Energy here
        else:
            manual = workout["calories_burned"]
    if not (ae or steps or manual):
        return None
    step_kcal = steps * STRIDE_KM * WALK_KCAL_PER_KG_KM * prof["kg"] if prof["kg"] else 0
    return round(max(ACTIVITY_FACTOR * ae, step_kcal + ACTIVITY_FACTOR * manual) * prof.get("adjust", 1.0))


def _ranges(user_id, start, end):
    return db.get_activity_range(user_id, start, end), db.get_workout_rows_range(user_id, start, end)


def day_burns(user_id, start, end, prof=None):
    """{date: {"burn", "activity", "active_energy", "steps"}} for every day in [start, end]."""
    prof = prof or profile(user_id, end)
    acts, wks = _ranges(user_id, start, end)
    out = {}
    d, last = date.fromisoformat(start), date.fromisoformat(end)
    while d <= last:
        ds = str(d)
        a = counted_activity(prof, acts.get(ds), wks.get(ds))
        out[ds] = {"burn": prof["rest"] + (a if a is not None else prof["sedentary"]),
                   "activity": a or 0,
                   "active_energy": (acts.get(ds) or {}).get("active_energy", 0),
                   "steps": (acts.get(ds) or {}).get("steps", 0)}
        d += timedelta(days=1)
    return out


def events_for(user_id, start, end):
    """{date: {"label", "calories"}} of planned extra calories in [start, end].

    An event saved for a date wins over the user's usual weekly events (users.usual_events);
    one saved with 0 calories cancels the usual event that day.
    """
    usual = db.get_usual_events(user_id)
    saved = db.get_events_range(user_id, start, end)
    out = {}
    d, last = date.fromisoformat(start), date.fromisoformat(end)
    while d <= last:
        ds = str(d)
        ev = saved.get(ds)
        if ev is None:
            u = next((e for e in usual if e.get("weekday") == d.weekday()), None)
            ev = {"label": u["label"], "calories": u["calories"], "usual": True} if u else None
        if ev and ev["calories"] > 0:
            out[ds] = ev
        d += timedelta(days=1)
    return out


MAIN_MEALS = ("lunch", "dinner")   # a day missing one of these (when planned) wasn't fully logged


def incomplete_days(user_id, start, end):
    """{date: reason} for days whose log can't be trusted as complete: "untracked" (the user said
    so) or a list of main meals with nothing logged for them. Days the user marked complete, and
    days with no plan links at all (logged before meals were linked), are trusted."""
    import planner
    planned = [m for m in MAIN_MEALS if m in planner.get_prefs(user_id)["meals"]]
    status = db.get_day_status_range(user_id, start, end)
    out = {}
    for ds, meals in db.get_meals_logged_range(user_id, start, end).items():
        missing = [m for m in planned if m not in meals]
        if missing and status.get(ds) != "complete":
            out[ds] = missing
    out.update({ds: "untracked" for ds, st in status.items() if st == "untracked"})
    return out


def _past_deficit(prof, a, eaten, incomplete=False):
    """A past day's burn and deficit. Nothing logged counts as on budget; so does a day not fully
    logged, unless what was logged is already over (then the overage counts)."""
    burn = prof["rest"] + (a if a is not None else prof["sedentary"])
    on_budget = round(WEEKLY_DEFICIT / 7)
    if eaten is None:
        return burn, on_budget
    return burn, min(burn - eaten, on_budget) if incomplete else burn - eaten


def week_summary(user_id, day):
    """The week containing `day`, seen from that day: what's banked, what's left, and the
    budgets for that day and the rest of the week.

    Earlier days count what was eaten against what was burned; a day with nothing logged, or
    not fully logged (incomplete_days), counts as on budget, so a missed log neither helps nor
    hurts (an overage logged before the gap still counts). A day marked not tracked (or reset)
    is left out of the week, like a vacation day: the goal shrinks by its 500. `day` and later days use
    estimated burn (recent typical activity, or the day's actual if already higher).

    The deficit still needed is this week's goal minus what's banked, plus last week's
    shortfall (capped at CARRY_MAX). It's shared equally across the days left, and planned
    events (drinks, dinner out) get their extra calories on their own day, paid for by all
    the days left. No budget goes below the floor.
    """
    d0 = date.fromisoformat(day)
    start = d0 - timedelta(days=d0.weekday())
    end = start + timedelta(days=6)
    prev_start = start - timedelta(days=7)
    lookback = d0 - timedelta(days=TYPICAL_WINDOW_DAYS)
    lo = min(prev_start, lookback)
    prof = profile(user_id, str(start))   # one profile for the whole week (age ticks over on Jan 1)
    acts, wks = _ranges(user_id, str(lo), str(end))
    food = db.get_food_totals_range(user_id, str(prev_start), str(end))
    vacation = db.get_vacation_range(user_id, str(prev_start), str(end))
    events = events_for(user_id, str(start), str(end))
    gaps = incomplete_days(user_id, str(prev_start), str(d0 - timedelta(days=1)))
    # A day the user marked not tracked (or reset) is left out of the week, like a vacation day.
    skipped = set(vacation) | {ds for ds, g in gaps.items() if g == "untracked"}

    def activity(ds):
        return counted_activity(prof, acts.get(ds), wks.get(ds))

    recent = [a for a in (activity(str(d0 - timedelta(days=i))) for i in range(1, TYPICAL_WINDOW_DAYS + 1))
              if a is not None]
    typical = round(sum(recent) / len(recent)) if recent else prof["sedentary"]

    # Last week's shortfall against its own goal (its own carry isn't compounded).
    prev_banked, prev_days = 0, 0
    for i in range(7):
        ds = str(prev_start + timedelta(days=i))
        if ds in skipped:
            continue
        prev_days += 1
        prev_banked += _past_deficit(prof, activity(ds), food[ds]["calories"] if ds in food else None, ds in gaps)[1]
    carry = min(CARRY_MAX, max(0, round(WEEKLY_DEFICIT * prev_days / 7 - prev_banked)))

    days, banked, active_days, ahead = [], 0, 0, []
    for i in range(7):
        cur = start + timedelta(days=i)
        ds = str(cur)
        if ds in vacation:
            days.append({"date": ds, "vacation": True})
            continue
        if ds in skipped:
            days.append({"date": ds, "untracked": True, "eaten": food[ds]["calories"] if ds in food else None})
            continue
        active_days += 1
        a = activity(ds)
        eaten = food[ds]["calories"] if ds in food else None
        if cur < d0:
            burn, deficit = _past_deficit(prof, a, eaten, ds in gaps)
            banked += deficit
            gap = gaps.get(ds)
            days.append({"date": ds, "burn": burn, "eaten": eaten, "deficit": deficit, "logged": eaten is not None,
                         "event": events.get(ds), "untracked": gap == "untracked",
                         "missing": gap if isinstance(gap, list) else []})
        else:
            est = prof["rest"] + (max(a or 0, typical) if cur == d0 else typical)
            ahead.append(ds)
            days.append({"date": ds, "burn_estimate": est, "eaten": eaten if cur == d0 else None,
                         "event": events.get(ds)})

    goal = round(WEEKLY_DEFICIT * active_days / 7)
    still_needed = goal + carry - banked
    extra = sum(events[ds]["calories"] for ds in ahead if ds in events)
    share = (still_needed + extra) / max(len(ahead), 1)
    for x in days:
        if x["date"] in ahead:
            raw = x["burn_estimate"] - share + (events[x["date"]]["calories"] if x["date"] in events else 0)
            x["budget"] = max(prof["floor"], round(raw))
            x["floor_applied"] = x["budget"] > round(raw)
    result = {
        "week_start": str(start), "week_end": str(end),
        "goal": goal, "carried": carry, "banked": round(banked), "still_needed": round(still_needed),
        "days_left": len(ahead), "typical_activity": typical,
        "profile_complete": prof["complete"], "rest_burn": prof["rest"], "floor": prof["floor"],
        "burn_adjust": prof.get("adjust", 1.0),
        "days": days, "today": None,
    }
    if day in vacation:
        return result
    a = activity(day)
    today = next(x for x in days if x["date"] == day)
    eaten = today["eaten"] or 0
    act = acts.get(day) or {}
    result["today"] = {
        "date": day,
        "burn_estimate": today["burn_estimate"],
        "activity": a or 0,
        "active_energy": act.get("active_energy", 0),
        "steps": act.get("steps", 0),
        "budget": today["budget"],
        "eaten": eaten,
        "remaining": today["budget"] - eaten,
        "floor_applied": today["floor_applied"],
        "event": today["event"],
    }
    return result


def set_day_status(user_id, day, status):
    """Mark a past day's log "complete" (a missing meal was skipped), "untracked" (counts as on
    budget), or "auto" (judge it from what was logged)."""
    db.set_day_status(user_id, day, None if status == "auto" else status)
    for k in [k for k in _calibration_cache if k[1] == user_id]:
        _calibration_cache.pop(k, None)


def reset_week(user_id, today):
    """Start the week over: every earlier day this week is left out, so the goal covers only
    today and the days after it."""
    d0 = date.fromisoformat(today)
    start = d0 - timedelta(days=d0.weekday())
    days = [str(start + timedelta(days=i)) for i in range((d0 - start).days)]
    for ds in days:
        set_day_status(user_id, ds, "untracked")
    return days
