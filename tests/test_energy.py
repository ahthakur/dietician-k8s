"""Burn estimates and the weekly deficit budget (energy.py)."""

from datetime import date, timedelta

import db
import energy
import tools
from conftest import login

MONDAY = "2026-12-28"


def day(offset):
    return str(date.fromisoformat(MONDAY) + timedelta(days=offset))


def set_profile(uid="alice", sex="m", birth_year=1986, height_cm=184, weight=205):
    db.update_user_body(uid, sex, birth_year, height_cm)
    db.log_weight(uid, day(-30), weight)


def test_profile_bmr_matches_mifflin_st_jeor():
    set_profile()                                       # 40 y, 184 cm, 205 lb (93.0 kg), male
    p = energy.profile("alice", MONDAY)
    bmr = 10 * 205 * 0.45359237 + 6.25 * 184 - 5 * 40 + 5
    assert p["complete"] and p["bmr"] == round(bmr) == 1885 and p["rest"] == round(bmr * 1.1)
    assert p["sedentary"] == round(bmr * 0.1) and p["floor"] == 1500
    set_profile("bob", "f", 1989, 162.56, 180)          # 37 y, 5'4", 180 lb, female
    assert energy.profile("bob", MONDAY)["bmr"] == 1486


def test_fallback_profile_uses_tdee():
    p = energy.profile("alice", MONDAY)                 # conftest: TDEE 2300, no body data
    assert not p["complete"] and p["rest"] == 2300 and p["sedentary"] == 0


def test_activity_counts_70_percent_or_steps_whichever_is_higher():
    set_profile()
    p = energy.profile("alice", MONDAY)
    assert energy.counted_activity(p, None, None) is None
    assert energy.counted_activity(p, {"active_energy": 600, "steps": 0}, None) == 420
    steps_only = energy.counted_activity(p, {"active_energy": 0, "steps": 10000}, None)
    assert steps_only == round(10000 * 0.000762 * 0.5 * 205 * 0.45359237)        # ~354, no watch
    # A low phone-only Active Energy doesn't beat the steps estimate.
    assert energy.counted_activity(p, {"active_energy": 100, "steps": 10000}, None) == steps_only
    # Manual workout on top of steps; older Apple Health rows are treated as Active Energy.
    assert energy.counted_activity(p, {"steps": 0}, {"calories_burned": 400, "source": "manual"}) == 280
    assert energy.counted_activity(p, None, {"calories_burned": 500, "source": "apple_health"}) == 350


def test_monday_budget_is_burn_minus_500():
    set_profile()
    p = energy.profile("alice", MONDAY)
    w = energy.week_summary("alice", MONDAY)
    rest, sed = p["rest"], p["sedentary"]               # no activity data: sedentary day
    assert w["goal"] == 3500 and w["banked"] == 0 and w["days_left"] == 7
    assert w["today"]["burn_estimate"] == rest + sed
    assert w["today"]["budget"] == rest + sed - 500


def test_big_friday_lowers_the_weekend_and_unlogged_days_are_neutral():
    set_profile()
    p = energy.profile("alice", MONDAY)
    burn = p["rest"] + p["sedentary"]
    for i in range(4):                                  # Mon-Thu on budget
        db.add_food_log_entry(day(i), "alice", "meals", burn - 500, 100)
    db.add_food_log_entry(day(4), "alice", "drinks and dinner", burn + 700, 40)   # Friday: 700 over burn
    w = energy.week_summary("alice", day(5))            # Saturday morning
    assert w["banked"] == 4 * 500 - 700 and w["still_needed"] == 3500 - 1300
    # 2,200 still needed over Sat + Sun would mean eating 1,161: below the 1,500 floor.
    assert w["today"]["budget"] == 1500 and w["today"]["floor_applied"]
    # A milder Friday (ate exactly what was burned): 1,500 left over two days.
    # (Mon-Thu not logged for bob: those days count as on budget.)
    db.add_food_log_entry(day(4), "bob", "dinner", burn, 40)
    set_profile("bob")
    w = energy.week_summary("bob", day(5))
    assert w["banked"] == 4 * 500 and w["today"]["budget"] == burn - 750


def test_budget_never_goes_below_floor():
    set_profile("bob", "f", 1989, 162.56, 180)
    db.add_food_log_entry(day(5), "bob", "party", 5000, 50)
    t = energy.week_summary("bob", day(6))["today"]
    assert t["budget"] == 1200 and t["floor_applied"]


def test_typical_activity_raises_future_days_and_vacation_shrinks_goal():
    set_profile()
    for i in range(1, 8):
        db.upsert_activity("alice", day(-i), 600, 0)     # last week: 600 Active Energy daily
    w = energy.week_summary("alice", MONDAY)
    assert w["typical_activity"] == 420
    assert w["today"]["burn_estimate"] == energy.profile("alice", MONDAY)["rest"] + 420
    db.set_vacation("alice", day(6))
    assert energy.week_summary("alice", MONDAY)["goal"] == 3000


def test_sync_stores_day_totals_and_only_labels_named_workouts(client, monkeypatch):
    import server
    monkeypatch.setattr(server, "SYNC_TOKEN", "tok")
    url = "/api/workout/sync?token=tok&user_email=alice@example.com"
    r = client.post(url, json={"date": MONDAY, "active_calories": 350, "steps": "6200"})
    assert r.json() == {"status": "synced", "date": MONDAY, "active_calories": 350, "steps": 6200}
    assert db.get_workout("alice", MONDAY) is None                       # no fake "Workout"
    client.post(url, json={"date": MONDAY, "Active Calories": 300, "Step Count": 5000})   # stale, lower
    client.post(url, json={"date": MONDAY, "active_calories": 720, "steps": 9100,
                           "workouts": [{"type": "Strength", "start_time": "07:00"}]})
    assert db.get_activity_range("alice", MONDAY, MONDAY)[MONDAY] == {"active_energy": 720, "steps": 9100}
    assert db.get_workout("alice", MONDAY)["label"] == "Strength"
    assert client.post(url, json={"date": MONDAY}).json()["status"] == "skipped"


def test_profile_route_and_today_include_week(client):
    login(client, "alice")
    r = client.put("/api/profile", json={"protein_target": 160, "fiber_target": 35, "current_weight": 205,
                                         "sex": "m", "birth_year": 1986, "height_cm": 184})
    assert r.status_code == 200
    u = db.get_user("alice")
    assert (u["sex"], u["birth_year"], u["height_cm"], u["calories_max"], u["tdee"]) == ("m", 1986, 184, 1800, 2300)
    today = client.get("/api/today", headers={"X-Timezone": "America/Chicago"}).json()
    assert today["week"]["profile_complete"] and today["targets"]["calories"] == today["week"]["today"]["budget"]
    assert client.put("/api/profile", json={"protein_target": 1, "fiber_target": 1, "height_cm": 20}).status_code == 422
    mcp_day = tools.get_today("alice")
    assert mcp_day["week"]["goal_deficit"] == 3500 and mcp_day["remaining"]["calories"] == mcp_day["targets"]["calories"]
