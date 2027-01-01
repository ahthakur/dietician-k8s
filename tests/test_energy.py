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


# ── Phase 2: planned events, usual events, carryover, morning after ──

def test_planned_event_gets_its_calories_and_other_days_pay_for_it():
    set_profile()
    burn = energy.profile("alice", MONDAY)["rest"] + energy.profile("alice", MONDAY)["sedentary"]
    tools.plan_event("alice", "Drinks", 700, day(4))
    w = energy.week_summary("alice", MONDAY)
    budgets = {x["date"]: x["budget"] for x in w["days"]}
    share = (3500 + 700) / 7
    assert budgets[MONDAY] == round(burn - share)
    assert budgets[day(4)] == round(burn - share + 700)
    assert sum(budgets.values()) == 7 * burn - 3500 + (budgets[day(4)] - round(burn - share + 700))  # totals hold
    assert w["today"]["event"] is None and w["days"][4]["event"]["label"] == "Drinks"


def test_usual_events_and_skipping_one():
    set_profile()
    tools.set_usual_events("alice", [{"weekday": 4, "label": "Drinks", "calories": 500},
                                     {"weekday": 5, "label": "Drinks", "calories": 500}])
    w = energy.week_summary("alice", MONDAY)
    assert [x["date"] for x in w["days"] if x.get("event")] == [day(4), day(5)]
    tools.cancel_event("alice", day(5))                 # "no drinks this Saturday"
    w = energy.week_summary("alice", MONDAY)
    assert [x["date"] for x in w["days"] if x.get("event")] == [day(4)]
    nxt = energy.week_summary("alice", day(7))          # next week: usual events are back
    assert [x["date"] for x in nxt["days"] if x.get("event")] == [day(11), day(12)]
    import pytest
    with pytest.raises(tools.ToolError):
        tools.set_usual_events("alice", [{"weekday": 9, "label": "x", "calories": 100}])
    with pytest.raises(tools.ToolError):
        tools.cancel_event("bob", MONDAY)


def test_last_weeks_shortfall_carries_over_capped():
    set_profile()
    p = energy.profile("alice", MONDAY)
    burn = p["rest"] + p["sedentary"]
    db.add_food_log_entry(day(-3), "alice", "big friday", burn + 300, 50)   # last week: -300 instead of +500
    w = energy.week_summary("alice", MONDAY)
    assert w["carried"] == 800 and w["still_needed"] == 4300
    db.add_food_log_entry(day(-2), "alice", "big saturday", burn + 2000, 50)
    assert energy.week_summary("alice", MONDAY)["carried"] == energy.CARRY_MAX


def test_morning_after_drinks():
    today = date.fromisoformat(tools.get_user_today("alice"))
    yesterday = str(today - timedelta(days=1))
    assert tools.get_today("alice")["morning_after_drinks"] is False
    db.add_food_log_entry(yesterday, "alice", "kale salad", 300, 10)
    assert tools.get_today("alice")["morning_after_drinks"] is False
    db.add_food_log_entry(yesterday, "alice", "2 glasses of wine", 250, 0)
    assert tools.get_today("alice")["morning_after_drinks"] is True


def test_event_routes(client):
    login(client, "alice")
    assert client.put(f"/api/events/{day(4)}", json={"label": "Dinner out", "calories": 900}).status_code == 200
    assert db.get_events_range("alice", day(4), day(4))[day(4)]["calories"] == 900
    assert client.put(f"/api/events/{day(4)}", json={"label": "", "calories": 900}).status_code == 400
    assert client.delete(f"/api/events/{day(4)}").status_code == 200
    assert client.delete(f"/api/events/{day(4)}").status_code == 400
    r = client.put("/api/usual-events", json={"events": [{"weekday": 4, "label": "Drinks", "calories": 600}]})
    assert r.json()["usual_events"] == [{"weekday": 4, "label": "Drinks", "calories": 600}]
    assert client.get("/api/usual-events").json()["usual_events"][0]["label"] == "Drinks"


# ── Phase 5: calibration from the weight trend ──

def _history(uid, eat, lb_per_week, days=28):
    """`days` of logs before MONDAY: eating `eat` a day, weight falling `lb_per_week`."""
    for i in range(1, days + 1):
        db.add_food_log_entry(day(-i), uid, "meals", eat, 120)
    for i in range(days, 0, -4):
        db.log_weight(uid, day(-i), round(205 - lb_per_week / 7 * (days - i), 2))


def test_calibration_learns_a_higher_or_lower_burn():
    set_profile()
    base = energy.profile("alice", MONDAY, calibrate=False)
    burn = base["rest"] + base["sedentary"]
    # Losing 1.5 lb/week while eating 500 under the estimate: real burn is ~250/day higher.
    _history("alice", burn - 500, 1.5)
    c = energy.calibration("alice", MONDAY)
    assert c["status"] == "calibrated" and c["adjust"] > 1
    assert abs(c["implied_burn"] - (burn - 500 + 750)) < 15
    now = energy.profile("alice", MONDAY, calibrate=False)          # latest weight is lower now
    assert energy.profile("alice", MONDAY)["rest"] == round(now["rest"] * c["adjust"])
    # Not losing at all on the same intake: burn is lower than estimated, capped at -15%.
    set_profile("bob")
    _history("bob", burn - 1500, 0.0)
    assert energy.calibration("bob", MONDAY)["adjust"] == 0.85


def test_calibration_waits_for_enough_data():
    set_profile()
    _history("alice", 1800, 1.0, days=10)
    c = energy.calibration("alice", MONDAY)
    assert c["status"] == "learning" and c["adjust"] == 1.0


def test_weight_trend_smooths_a_spike():
    set_profile()                                        # 205 on day(-30)
    db.log_weight("alice", day(-2), 209)                 # salty dinner spike
    db.log_weight("alice", day(-1), 205)
    t = energy.weight_trend("alice", day(-3), day(-1))
    assert [x["date"] for x in t] == [day(-3), day(-2), day(-1)]
    assert t[0]["trend"] == 205 and t[1]["trend"] == 205.4 and t[2]["trend"] <= 205.4   # a 4 lb spike moves the trend 0.4


def test_a_day_missing_dinner_counts_as_on_budget_until_confirmed(client):
    set_profile()
    p = energy.profile("alice", MONDAY)
    burn = p["rest"] + p["sedentary"]
    db.add_food_log_entry(day(0), "alice", "lunch", 600, 40, meal_ref="slot:lunch")   # Monday: no dinner logged
    w = energy.week_summary("alice", day(1))
    assert w["banked"] == 500 and w["days"][0]["missing"] == ["dinner"]
    # over budget before the gap: the overage still counts
    db.add_food_log_entry(day(0), "alice", "big lunch", burn, 40, meal_ref="slot:lunch")
    assert energy.week_summary("alice", day(1))["banked"] == -600
    # "I skipped dinner": the day counts as logged
    login(client, "alice")
    h = {"X-Timezone": "UTC"}
    r = client.put("/api/day-status", json={"date": day(0), "status": "complete"}, headers=h)
    assert r.status_code == 200
    w = energy.week_summary("alice", day(1))
    assert w["banked"] == burn - (burn + 600) and w["days"][0]["missing"] == []
    # days logged before meals were linked are trusted as they are
    db.add_food_log_entry(day(1), "bob", "everything", burn - 900, 40)
    set_profile("bob")
    assert energy.week_summary("bob", day(2))["banked"] == 500 + 900     # Monday unlogged, Tuesday as logged


def test_reset_week_makes_earlier_days_on_budget(client):
    set_profile()
    for i in range(3):
        db.add_food_log_entry(day(i), "alice", "half a day", 700, 40, meal_ref="slot:lunch|slot:dinner")
    assert energy.week_summary("alice", day(3))["banked"] > 3 * 500
    assert energy.reset_week("alice", day(3)) == [day(0), day(1), day(2)]
    w = energy.week_summary("alice", day(3))
    # the three days are left out: the goal is the four days left, nothing banked yet
    assert w["goal"] == 2000 and w["banked"] == 0 and w["still_needed"] == 2000
    assert all(d["untracked"] for d in w["days"][:3])
    db.add_food_log_entry(day(0), "alice", "huge", 5000, 40)           # even an overage is left out
    assert energy.week_summary("alice", day(3))["banked"] == 0
    energy.set_day_status("alice", day(1), "auto")
    w = energy.week_summary("alice", day(3))
    assert not w["days"][1].get("untracked") and w["goal"] == 2500
    login(client, "alice")
    assert client.put("/api/day-status", json={"date": "2999-01-01", "status": "complete"}).status_code == 400
