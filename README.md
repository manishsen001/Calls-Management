# Driver Pickup Reminder Agent (v1)

An automated agent that calls a driver 30 minutes before their scheduled
pickup and plays a voice reminder to confirm with the customer and be on
time — so this doesn't rely on the fleet manager chasing drivers manually.

## How it works

The agent runs on a simple loop:

1. **Read** every row of the rides sheet (driver name, phone, pickup
   location, scheduled pickup time).
2. **Skip** any row that already has a `Reminder Status` — this is what
   guarantees a driver is never called twice for the same ride, even if
   the script restarts.
3. For every remaining row, **check** how many minutes away the pickup
   time is. If it falls inside the current polling window around the
   30-minute mark, it's due.
4. **Call** the driver through Twilio and play a short text-to-speech
   message via TwiML's `<Say>`:

   > "Hello [Driver Name]. This is a reminder from Dispatch. Your pickup
   > is in thirty minutes. Please call or message the customer now to
   > confirm, and head to the pickup location on time. Thank you."

5. **Check the call outcome** (answered vs. no-answer/busy/failed) and
   **write it back** to the sheet — `Reminder Sent` or
   `Not Answered (no-answer)` / `Call Failed`, so the operations team can
   see it at a glance.
6. Sleep, then repeat.

```
 ┌────────────┐     ┌───────────────┐     ┌─────────────────┐     ┌──────────────┐
 │  Rides     │ --> │  Is any row   │ --> │  Call driver via │ --> │  Write status│
 │  sheet     │     │  ~30 min out  │     │  Twilio, wait    │     │  back to the │
 │  (poll)    │     │  & unhandled? │     │  for outcome     │     │  sheet row   │
 └────────────┘     └───────────────┘     └─────────────────┘     └──────────────┘
```

### One design decision worth calling out

The sheet-reading logic is behind a small interface (`RideSource`) with
two implementations: `CSVSource` and `GoogleSheetSource`. Both expose the
same `get_rows()` / `update_status()` methods, so the rest of the agent
doesn't know or care which one it's talking to — it's a one-line env
var switch (`DATA_SOURCE=csv` vs `DATA_SOURCE=google_sheets`).

I did this because setting up a Google Cloud service account, sharing the
sheet with it, and wiring up `gspread` credentials adds real setup time
and another point of failure, purely for a demo. Being able to develop
and test the entire calling/status logic against a local CSV first —
before ever touching the real sheet — was a better use of the 2 days.
The production path (`google_sheets`) is fully implemented, just needs
your service account JSON dropped in.

## File structure

```
driver-reminder-agent/
├── reminder_agent.py     # the agent
├── sample_rides.csv      # local copy of the sample sheet's data, for testing
├── requirements.txt
├── .env.example           # copy to .env and fill in your values
└── README.md
```

## Setup

### 1. Twilio (free trial)

1. Sign up at [twilio.com/try-twilio](https://www.twilio.com/try-twilio) —
   no payment needed for the trial.
2. Verify your own phone number as the "test driver" number (trial
   accounts can only call numbers you've verified) — this is under
   **Phone Numbers → Verified Caller IDs** in the console.
3. From the Twilio Console dashboard, copy your **Account SID** and
   **Auth Token**, and note the **Twilio phone number** assigned to your
   trial account (this is your `TWILIO_FROM_NUMBER` — not your own
   number).
4. Put a row in `sample_rides.csv` with your verified number as the
   `Driver Phone Number`, and a pickup time you can control (see "Demo"
   below for how to avoid waiting around for a real 30-minute window).

### 2. Python environment

```bash
python3 -m venv venv
source venv/bin/activate        # on Windows: venv\Scripts\activate
pip install -r requirements.txt
cp .env.example .env
# edit .env with your Twilio SID / auth token / from-number
```

### 3. (Only for the real Google Sheet) Google Cloud service account

1. In [Google Cloud Console](https://console.cloud.google.com/), create a
   project (or use an existing one) and enable the **Google Sheets API**.
2. Create a **Service Account**, then a JSON key for it — download it as
   `service_account.json` into this folder.
3. Open the target Google Sheet and **share** it with the service
   account's email address (found inside the JSON file, looks like
   `xxxx@xxxx.iam.gserviceaccount.com`) with **Editor** access — this is
   the step people most often forget, and the agent will fail to open the
   sheet without it.
4. In `.env`, set `DATA_SOURCE=google_sheets`, `SPREADSHEET_ID` (from the
   sheet's URL), and `WORKSHEET_NAME` (the tab name — the sample file's
   tab is `sample_rides_sheet`).

## Running it

**For the demo (recommended):** don't wait around for a real clock to
hit the 30-minute mark. Run a single pass and force it to call every
un-reminded row immediately:

```bash
python reminder_agent.py --once --force
```

**To see the logic without spending Twilio credits:** set `DRY_RUN=true`
in `.env` — it logs exactly what it would say and to which number,
without placing a real call.

**Normal / production mode** — polls every `POLL_INTERVAL_MINUTES`
(default 5) and only calls rows that are genuinely inside the 30-minute
window:

```bash
python reminder_agent.py
```

Each run appends to `reminder_agent.log` (also printed to the console),
so there's an audit trail of every check, call, and outcome.

## What I'd improve with more time (v2)

- **Event-driven instead of polling.** Right now the agent wakes up
  every 5 minutes and scans the whole sheet. At real fleet scale, a
  Google Apps Script trigger (or a Cloud Function on a Sheets change
  webhook) that only evaluates rows as they're added would be cheaper
  and lower-latency than polling.
- **Retry + escalation for no-answers.** v1 just logs a missed call. A
  real v2 would retry once after a couple of minutes, and if still
  unanswered, escalate to the fleet manager (SMS or a second call) —
  explicitly called out as out-of-scope for this version, but it's the
  most obvious next step.
- **Time-zone and format robustness.** The parser currently tries a
  fixed list of date formats. A production version should either pin the
  sheet to one strict format (best), or use a more forgiving parser like
  `dateutil.parser` with validation and a clear error surfaced back into
  the sheet rather than a silent skip.
- **Concurrent/overlapping rides per driver.** Not handled per the spec
  — if a driver has two pickups close together, both would just get
  independent reminder calls right now, which could be confusing. Worth
  grouping by driver and either merging the reminder or flagging the
  conflict to ops.
- **Idempotency under concurrent runs.** The status-column check
  prevents double-calls in a single-process world, but if two instances
  of the agent ever ran at once there's a small race window between
  reading a row as "unhandled" and writing "Reminder Sent" back. A
  production version would use a Sheets-level lock (or move to a small
  database with row-level locking) instead.
- **Live GPS check before calling.** Out of scope per the brief, but the
  natural v3: only fire the reminder if the driver isn't already near the
  pickup location, to cut down on noise for drivers who are already
  headed there.
- **Structured logging / alerting.** Right now it's a flat log file.
  At fleet scale I'd want failed-call rates and no-answer rates fed into
  a dashboard or Slack alert so ops notices a pattern (e.g., one driver
  never answers) rather than reading logs.

## Known limitations (v1, by design)

- Time-based trigger only — no live location awareness.
- Scripted TTS message, not conversational AI.
- No escalation to the fleet manager on no-answer — just logged.
- No handling for a driver with two overlapping rides.

These match what the brief explicitly marked out of scope for v1.
