# Eli: a health assistant you text

The production backend for **Eli**, the AI companion in the Entropy app. Members chat with Eli in the app or over iMessage, in plain language, by voice note or with a photo, and Eli acts on their real data: it logs, looks things up, reminds and coaches.

Python · FastAPI · Gemini · Supabase Postgres · Cloud Run

[![Eli demo: an iMessage conversation with Eli, end to end](docs/media/eli-showcase.gif)](docs/media/eli-showcase.mp4)

*A 50-second walkthrough: logging a meal by text and by photo, two logs in one message, a question about the member's own data, and a reminder that follows up. The GIF is silent; [watch the MP4 with voice-over](docs/media/eli-showcase.mp4).*

> Published as a code sample. It runs in production against private infrastructure, so it won't start without credentials. The test suite (1,270+ tests) runs offline.

## For reviewers: a 10-minute reading path

1. **[`scripts/assistant_eval.py`](scripts/assistant_eval.py)**: evaluation against the real model, prompt and tool loop, with only tool execution stubbed. It's tagged, repeatable to catch flakiness, and exits 1 to block a deploy. The docstring says what it can't catch. **Latest run: 30 of 31 cases passed all 3 repeats, 1 flaky ([results](evals/RESULTS.md)).**
2. **[`app/services/ai_gateway.py`](app/services/ai_gateway.py)**: the single gateway every model call goes through. It handles consent, strips identifying details and logs what is sent. A test fails the build if anything bypasses it.
3. **[`app/services/assistant.py`](app/services/assistant.py) → `run()`**: the agent loop. It's bounded by `MAX_ROUNDS`, the tools offered depend on who is calling, and it always replies.
4. **[`docs/2026-10-24-eli-ai-privacy-gateway.md`](docs/2026-10-24-eli-ai-privacy-gateway.md)**: the design doc behind #2. It starts from an audit of what was actually reaching the model.
5. **Two production debugging write-ups, in commit messages:**
   - [`49f51ff`](../../commit/49f51ff9bdd2bd2d0e8c1376fc087ee3367eb000): the error "couldn't find the food item" on real photos. Gemini's thinking tokens were using up the output budget and cutting the JSON off mid-object, and a prompt that mixed up "not food" with "no reference data" made the model call a curry "not food".
   - [`d0bde37`](../../commit/d0bde37ea2cddc859dc9e1ea6f05f0aea7806496): "you slept 0 minutes". When a member had no sleep data, the context block left that section empty, so the model reported the nearest numbers it could see as readings. The fix states the gap explicitly, for each kind of data, in the one place both code paths read.

## What members do with Eli

**"Had two eggs and toast with butter"**
Eli estimates the meal, shows a draft, and logs it once the member confirms. A photo of the plate works too. Meals a member eats often can be saved and logged again with one message.

**"Log the dal for me, Maya and @sam"**
Eli logs one meal for several people in a challenge. It works out who "Maya" or "me and Maya" means, and follows the same sharing rules as the app.

**"Two glasses of water" · "slept 7 hours" · "82.5 kg" · "45 min walk outside"**
One-line logging for water, sleep, weight, workouts and sun exposure. Eli can estimate vitamin D from an outdoor activity it already has from the member's wearable.

**[screenshot of a Strava run] "why was this run bad?"**
Eli matches the screenshot to the session already synced from the member's watch and answers from the exact data, not from reading numbers off an image.

**"How has my sleep been this month?" · "Does my step count affect my sleep?"**
Trends and correlations over the member's wearable data. The arithmetic is done in code, so the numbers are exact; the model explains them.

**"What's my day outlook?"**
A readiness-based plan for the day, prepared before the member asks so the answer comes back instantly.

**"Remind me to stretch at 9pm on weekdays"**
Creates, lists, completes and cancels reminders. Delivery respects waking hours and quiet hours, and sends a push first with iMessage as a follow-up.

**[scans a skincare product] "is this okay for sensitive skin?"**
Chat grounded in the product's score, its flagged ingredients, the member's recent scans and their goals.

**Group chats and challenges**
Eli sits in group challenges: it shows how teammates are doing (only to people who share a challenge), sends a nudge, and reviews logged workouts. Members' health data stays private in groups by default.

**First text from an unknown number**
Eli onboards the person by text and links the number to their account.

## How it's built to be trusted

- **The agent only gets the tools it should have.** It has 43 tools, 29 of which change data. Members who aren't verified are never shown the tools that change data, so the model can't be talked into using them.
- **Nothing reaches the model without consent or with identifying details.** Every model call goes through one gateway that checks consent, strips photo location and device metadata, and replaces names, emails, phone numbers and IDs with placeholders. A test fails the build if any code calls the model directly.
- **Changes are tested against the real model.** `scripts/assistant_eval.py` sends real messages through the live model and prompt, checks that the right tools were chosen, and fails the deploy if any case regresses.
- **Code does the parts code is better at.** Simple replies ("done", "skip", "stop"), trend arithmetic and product scoring are handled in code, without a model call.

Design docs for each major feature are in `docs/`.
