# Plan: Weekly Deficit, Meal Plans and Recipes

**Status:** All six phases built on branch `weekly-deficit` (2026-12-28) and tested locally; not deployed yet. After deploying: both of us fill in sex, birth year and height in Profile, set the usual week (Fri/Sat drinks), and update the Apple Health Shortcuts (see below).

## Goal

Each of us loses 1 lb a week, about 50 lb over the year, without the plan running our lives.
1 lb is roughly 3,500 kcal, so the target is a **3,500 kcal deficit per person per week**.
The deficit is counted over the week, not each day, so a Friday with drinks is fine as long
as the rest of the week makes up for it.

## What we learned from using the app

| Feature | Verdict | What to do |
|---|---|---|
| Snap a plate | Used most | Keep it as the main way to log food |
| Chat | Valuable | Make it the center of the app, and let it see the plan and the weekly budget |
| Recipe generator | Not used | Replace it with recipes we choose (see below) |
| Fridge / receipt scan | Not used | Keep it, but move it out of the main navigation |
| Meal planning | Missing | This is the real gap, and the reason weight loss has stalled |

## How the good apps do it (research)

- **MacroFactor** works out your real calorie burn from your logged intake and your smoothed
  weight trend, then resets your targets every week. It doesn't rely on exercise trackers.
  If you miss logging a day, it carries on without penalizing you.
- **Eat This Much** builds a week of meals and a grocery list that updates when the plan
  changes. It can scale portions for a family and plan leftovers (for example, "cook Sunday,
  eat it for the next few days"). The common complaint is that it uses too many different
  ingredients, so the grocery list gets long.
- **Lose It / Noom** use calorie "banking": you can save calories on some days and spend them
  on others, as long as the week balances.
- **Watch calorie numbers are inflated.** A 2025 meta-analysis of 56 Apple Watch studies found
  an average energy-expenditure error of about 28%, and a 2026 study found smartwatches
  overestimate exercise burn more as body fat goes up. If we count watch calories at face
  value, the app will promise a deficit that isn't real. That is the most likely reason 1 lb a
  week fails even when the logging looks right.

## Core ideas

### 1. The week is the unit

```
weekly budget = (7 × daily burn) − 3,500
daily burn    = base burn + counted activity
```

- **Base burn** is resting metabolism (Mifflin-St Jeor, from sex, age, height and weight)
  × 1.2 for a sedentary baseline. It updates as weight drops.
- **Counted activity** is Apple Health *Active Energy* for the whole day, which includes
  workouts and walks, **discounted to 70%** to correct for watch overestimation. The factor
  adjusts later (see idea 5).
- **Today's budget** = (weekly budget − eaten so far this week − calories already set aside
  for planned events) ÷ days left. It changes every day.
- **Floor:** the app never sets a day below a safe minimum (about 1,200 kcal for women and
  1,500 for men). If the week can't be rebalanced without going under it, the app says so and
  moves the leftover deficit into the next week rather than starving the weekend.

Today: `compute_history` uses a manually entered `tdee` plus full workout calories, and
`workout_log` keeps one row per day that each sync overwrites. If that `tdee` already
includes activity, workouts are counted twice. Walks have nowhere to go.

### 2. Plan for real life

- **Planned events:** "drinks Friday" or "dinner out Saturday" can be entered ahead of time,
  in chat or on the week view. The app sets aside an estimate (for example 800 kcal) and
  lowers the other days a little, so the event doesn't feel like failing.
- **The morning after:** there is no real "cleanse"; the liver does that on its own. What helps
  the day after drinks is plenty of water, high protein, high fiber, fewer salty and processed
  foods, and a lighter day to pay back the budget. The app suggests foods and recipes from our
  own library that fit. The scale usually jumps 1–3 lb after drinks or a salty meal because
  of water. The app should say that's water, not fat, so a bad Saturday weigh-in doesn't
  derail the week.

### 3. Recipes we choose, portioned for each of us

- **Recipe library:** recipes we actually like, mostly from the influencer we follow, plus
  some we already cook.
- **Instagram:** the official API doesn't give an app access to another account's posts or
  captions, and scraping is against Instagram's terms, so the app won't pull from a feed
  automatically. These do work and are quick:
  1. Screenshot the post or the recipe card, or copy the caption, and share it to the app or
     to Claude. Claude reads it and saves a structured recipe (ingredients in grams, steps,
     servings). Claude already does this from photos.
  2. If the influencer also posts recipes on a website, paste the URL and the app imports it
     from the recipe data most recipe sites include.
- **Macros come from the ingredients**, not guesses. For baking and batch cooking, the most
  accurate approach is to **weigh the finished dish** once. The app then knows kcal per gram
  and gives each of us our own portion by weight ("you: 340 g, wife: 260 g"). Logging it
  later is one tap.

### 4. A weekly meal plan built around one baking day

- Each week the app proposes a plan for both of us: 3–4 batch recipes (bakes, sheet pans,
  casseroles, egg muffins, overnight oats), plus a buffer for snaps and meals out.
- **Few ingredients:** the plan deliberately reuses ingredients across recipes to keep the
  grocery list short (the main complaint about Eat This Much).
- **One grocery list for both of us** with combined quantities, grouped by store section.
- **A prep-day schedule:** what to bake first and what can share the oven, then how to divide
  and store it.
- Portions for each person are sized to their own weekly budget and protein target. Same
  food, different amounts.
- During the week the plan is a guide, not a rule. Whatever we actually eat, by snap, chat or
  one-tap portion, is what counts.

### 5. Learning our real burn (later)

After 3–4 weeks of logging and weigh-ins, the app compares the expected loss with the actual
trend and adjusts the activity factor and base burn, the way MacroFactor does. This is what
makes the 1 lb a week real rather than theoretical. It also needs a smoothed weight trend line,
not raw daily weigh-ins.

## Redesigned app (4 tabs)

1. **Today:** chat plus snap a plate at the top. A strip shows today's budget, protein and
   fiber, and the plan's next meal with a one-tap log.
2. **Week:** a weekly deficit meter (for example "−2,100 of −3,500, 3 days left"), each day's
   budget, planned events, and this week's meal plan, grocery list and prep schedule.
3. **Recipes:** our library, an import button, and per-person portions.
4. **Progress:** weight trend vs. the 1 lb a week line, weekly deficits, and activity.

Fridge and receipt scan move into a menu. The Claude connector gets matching tools (week
budget, plan an event, recipes, log a portion), so the same things work from the Claude app.

## Build phases

1. **Burn and weekly budget:** add profile fields (sex, birth year, height). Apple Health sync
   sends the day's total Active Energy and steps, and syncing several times a day updates the
   same day instead of overwriting a workout. Workouts become their own list. Add the
   activity discount, weekly budget, today's budget, the Week card and the floor, and update
   `get_today` and `get_progress` in the connector.
2. **Planned events and the morning after:** add events to the week, rebalance, give
   suggestions the day after, and add a note about water weight.
3. **Recipe library:** import from a screenshot, caption, URL or photo, store ingredients in
   grams, weigh the finished dish, give per-person portions, and log a portion in one tap.
   Add connector tools for this.
4. **Weekly meal plan:** generate the plan from the library, the shared grocery list and the
   prep schedule, and add a Week tab.
5. **Adaptive burn:** a smoothed weight trend and a weekly correction from weight change.
6. **Nav cleanup:** the 4-tab layout, with the recipe generator and fridge moved out of the
   main navigation.

Phase 1 comes first because every later number depends on it. Phase 5 needs a few weeks of
data, so it naturally comes last.

## Our household (answers, 2026-12-28)

- **Him:** 40, 205 lb, 184 cm. BMR ~1,885, sedentary burn ~2,260, so ~1,760 + activity to lose 1 lb/week. Wears a watch most days.
- **Her:** 37, 180 lb, 5'4". BMR ~1,486, sedentary burn ~1,785, so ~1,285 + activity. That's close to the 1,200 floor,
  so walking matters most for her. Doesn't always wear a watch, so iPhone steps count as a fallback.
- **Meals:** we work from home and eat breakfast, lunch and dinner together. Same recipes, different portions.
- **Food:** mostly vegetarian, plus chicken and branzino; goat sometimes.
- **Baking day:** Sunday.
- **Usual week:** drinks Friday and Saturday evenings; eating out maybe one Thursday. These should be the default
  planned events in phase 2.
- **Recipe source:** Adam Hoad's channel on mealfinder.app (https://mealfinder.app/channels/adam-hoad). Check in
  phase 3 how recipes there can be imported (structured data, terms of use) before building around it.
  Checked: the site indexes creators' YouTube videos; recipe pages are public and serve the full caption (grams,
  steps, nutrition) as markdown, so link import works one recipe at a time. Its terms forbid scraping, so the app
  never bulk-imports a channel.

## Phase 1 as built

- `energy.py` holds the math: `profile`, `counted_activity`, `day_burns`, `week_summary`. Numbers as in idea 1,
  with rest burn = BMR x 1.1, no activity data = BMR x 0.1, and activity = max(70% of Active Energy,
  steps x 0.5 kcal/kg/km at ~1,300 steps/km + 70% of a manual workout).
- Without sex, birth year, height and a logged weight, rest burn falls back to the old TDEE field.
- Past days with nothing logged count as on budget. The profile is fixed at the week's Monday (age changes on Jan 1).
- `daily_activity` table holds each day's Active Energy and steps. Syncs keep the larger value.
- **The floor in practice:** for him, a Friday that's 700 over burn leaves the weekend needing 1,100 below burn
  per day, which hits the 1,500 floor; the week then ends short of 3,500. Phase 2 adds planning ahead (set
  aside calories Monday to Thursday for Friday) and carrying a shortfall into the next week.

### Apple Health Shortcut (both phones)

`POST https://dietician.abhijitt.com/api/workout/sync?token=<SYNC_TOKEN>&user_email=<email>` with JSON:

```json
{"date": "2026-12-28", "active_calories": 612, "steps": 8450, "workouts": [{"type": "Strength", "start_time": "07:00"}]}
```

- `active_calories`: Find Health Samples → Active Energy, today, Sum. `steps`: Steps, today, Sum.
- `workouts` is optional and only labels the day; leave it out for a walking-only day.
- Run it from a Personal Automation at several times of day (e.g. noon, 6 pm, 10 pm), plus a 10 pm run for yesterday
  if late data matters. Each run sends the day's running totals; repeating is safe.
