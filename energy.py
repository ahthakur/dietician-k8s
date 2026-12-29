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


def profile(user_id, ref_day):
    """Rest burn and floor for a user. complete=False means the old TDEE fallback is in use."""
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
    return round(max(ACTIVITY_FACTOR * ae, step_kcal + ACTIVITY_FACTOR * manual))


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


def week_summary(user_id, day):
    """The week containing `day`, seen from that day: what's banked, what's left, and the
    day's calorie budget.

    Earlier days count what was eaten against what was burned; a day with nothing logged
    counts as on budget, so a missed log neither helps nor hurts. `day` itself and later days
    use estimated burn (recent typical activity, or today's actual if it's higher already).
    The day's budget is its burn minus an equal share of the deficit still needed, never
    below the floor.
    """
    d0 = date.fromisoformat(day)
    start = d0 - timedelta(days=d0.weekday())
    end = start + timedelta(days=6)
    lookback = d0 - timedelta(days=TYPICAL_WINDOW_DAYS)
    prof = profile(user_id, str(start))   # one profile for the whole week (age ticks over on Jan 1)
    acts, wks = _ranges(user_id, str(min(start, lookback)), str(end))
    food = db.get_food_totals_range(user_id, str(start), str(end))
    vacation = db.get_vacation_range(user_id, str(start), str(end))

    def activity(ds):
        return counted_activity(prof, acts.get(ds), wks.get(ds))

    recent = [a for a in (activity(str(d0 - timedelta(days=i))) for i in range(1, TYPICAL_WINDOW_DAYS + 1))
              if a is not None]
    typical = round(sum(recent) / len(recent)) if recent else prof["sedentary"]
    daily_share = WEEKLY_DEFICIT / 7

    days, banked, active_days, ahead = [], 0, 0, []
    for i in range(7):
        cur = start + timedelta(days=i)
        ds = str(cur)
        if ds in vacation:
            days.append({"date": ds, "vacation": True})
            continue
        active_days += 1
        a = activity(ds)
        eaten = food[ds]["calories"] if ds in food else None
        if cur < d0:
            burn = prof["rest"] + (a if a is not None else prof["sedentary"])
            deficit = (burn - eaten) if eaten is not None else round(daily_share)
            banked += deficit
            days.append({"date": ds, "burn": burn, "eaten": eaten, "deficit": deficit, "logged": eaten is not None})
        else:
            est = prof["rest"] + (max(a or 0, typical) if cur == d0 else typical)
            ahead.append(ds)
            days.append({"date": ds, "burn_estimate": est, "eaten": eaten if cur == d0 else None})

    goal = round(WEEKLY_DEFICIT * active_days / 7)
    still_needed = goal - banked
    result = {
        "week_start": str(start), "week_end": str(end),
        "goal": goal, "banked": round(banked), "still_needed": round(still_needed),
        "days_left": len(ahead), "typical_activity": typical,
        "profile_complete": prof["complete"], "rest_burn": prof["rest"], "floor": prof["floor"],
        "days": days, "today": None,
    }
    if day in vacation:
        return result
    a = activity(day)
    today = next(x for x in days if x["date"] == day)
    raw = today["burn_estimate"] - still_needed / max(len(ahead), 1)
    budget = max(prof["floor"], round(raw))
    eaten = today["eaten"] or 0
    act = acts.get(day) or {}
    result["today"] = {
        "date": day,
        "burn_estimate": today["burn_estimate"],
        "activity": a or 0,
        "active_energy": act.get("active_energy", 0),
        "steps": act.get("steps", 0),
        "budget": budget,
        "eaten": eaten,
        "remaining": budget - eaten,
        "floor_applied": budget > round(raw),
    }
    return result
