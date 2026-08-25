"""
Driver Pickup Reminder Agent (v1)
----------------------------------
For every scheduled ride, calls the driver ~30 minutes before pickup time
and plays a text-to-speech reminder telling them to confirm with the
customer and head to the pickup location on time.

Design notes:
- Data source is an abstraction (RideSource) with two implementations:
  CSVSource (for local testing/demo, no Google Cloud setup needed) and
  GoogleSheetSource (the real production source). Both expose the same
  get_rows() / update_status() interface, so swapping between them is a
  one-line config change (DATA_SOURCE env var).
- A "Reminder Status" column is used as the idempotency guard: once a row
  has any status written to it, it's never processed again -> no duplicate
  calls even if the script restarts or the poll loop overlaps a row.
- This is a polling agent (checks the sheet every POLL_INTERVAL_MINUTES).
  See README "What I'd improve" for why, and the event-driven alternative.
"""

import argparse
import csv
import logging
import os
import time
from abc import ABC, abstractmethod
from datetime import datetime

import pytz
from twilio.rest import Client
from twilio.base.exceptions import TwilioRestException

try:
    import gspread
    from google.oauth2.service_account import Credentials
    GSPREAD_AVAILABLE = True
except ImportError:
    GSPREAD_AVAILABLE = False


# ---------------------------------------------------------------------------
# Configuration (all overridable via environment variables / .env)
# ---------------------------------------------------------------------------
DATA_SOURCE = os.environ.get("DATA_SOURCE", "csv")          # "csv" or "google_sheets"
CSV_PATH = os.environ.get("CSV_PATH", "sample_rides.csv")

SPREADSHEET_ID = os.environ.get("SPREADSHEET_ID", "")
WORKSHEET_NAME = os.environ.get("WORKSHEET_NAME", "sample_rides_sheet")
GOOGLE_CREDS_FILE = os.environ.get("GOOGLE_CREDS_FILE", "service_account.json")

TWILIO_ACCOUNT_SID = os.environ.get("TWILIO_ACCOUNT_SID", "")
TWILIO_AUTH_TOKEN = os.environ.get("TWILIO_AUTH_TOKEN", "")
TWILIO_FROM_NUMBER = os.environ.get("TWILIO_FROM_NUMBER", "")

TIMEZONE = os.environ.get("TIMEZONE", "Asia/Kolkata")
REMINDER_LEAD_MINUTES = 30
POLL_INTERVAL_MINUTES = int(os.environ.get("POLL_INTERVAL_MINUTES", "5"))
CALL_STATUS_WAIT_SECONDS = int(os.environ.get("CALL_STATUS_WAIT_SECONDS", "20"))
DRY_RUN = os.environ.get("DRY_RUN", "false").lower() == "true"

# Column names -- must match the header row of the sheet/CSV exactly
COL_DRIVER_NAME = "Driver Name"
COL_DRIVER_PHONE = "Driver Phone Number"
COL_PICKUP_LOCATION = "Pickup Location"
COL_PICKUP_TIME = "Scheduled Pickup Time"
COL_STATUS = "Reminder Status"   # added automatically if not present

# Accepted formats for "Scheduled Pickup Time". First one matches the
# sample sheet ("21-Aug-2026 09:00 am"); others are here defensively in
# case the real sheet is formatted differently.
TIME_FORMATS = [
    "%d-%b-%Y %I:%M %p",
    "%Y-%m-%d %H:%M",
    "%d-%m-%Y %H:%M",
    "%m/%d/%Y %H:%M",
    "%Y-%m-%d %H:%M:%S",
]

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[logging.FileHandler("reminder_agent.log"), logging.StreamHandler()],
)
log = logging.getLogger("reminder_agent")


# ---------------------------------------------------------------------------
# Data source abstraction
# ---------------------------------------------------------------------------
class RideSource(ABC):
    @abstractmethod
    def get_rows(self):
        """Return a list of dicts (one per ride row), each including '_row_num'."""

    @abstractmethod
    def update_status(self, row_num, status):
        """Write the reminder status back to that row."""


class CSVSource(RideSource):
    """Local-file data source. Used for development and for the demo, so the
    agent can be exercised end-to-end without needing Google Cloud access."""

    def __init__(self, path):
        self.path = path

    def _read_all(self):
        with open(self.path, newline="", encoding="utf-8") as f:
            reader = csv.DictReader(f)
            fieldnames = list(reader.fieldnames or [])
            rows = list(reader)
        if COL_STATUS not in fieldnames:
            fieldnames.append(COL_STATUS)
        for row in rows:
            row.setdefault(COL_STATUS, "")
        return fieldnames, rows

    def _write_all(self, fieldnames, rows):
        with open(self.path, "w", newline="", encoding="utf-8") as f:
            writer = csv.DictWriter(f, fieldnames=fieldnames)
            writer.writeheader()
            for row in rows:
                writer.writerow({k: row.get(k, "") for k in fieldnames})

    def get_rows(self):
        _, rows = self._read_all()
        out = []
        for i, row in enumerate(rows, start=2):  # row 1 is the header
            row["_row_num"] = i
            out.append(row)
        return out

    def update_status(self, row_num, status):
        fieldnames, rows = self._read_all()
        rows[row_num - 2][COL_STATUS] = status
        self._write_all(fieldnames, rows)


class GoogleSheetSource(RideSource):
    """Production data source -- reads/writes the live Google Sheet."""

    def __init__(self, spreadsheet_id, worksheet_name, creds_file):
        if not GSPREAD_AVAILABLE:
            raise RuntimeError("gspread is not installed. Run: pip install gspread google-auth")
        scopes = ["https://www.googleapis.com/auth/spreadsheets"]
        creds = Credentials.from_service_account_file(creds_file, scopes=scopes)
        client = gspread.authorize(creds)
        self.ws = client.open_by_key(spreadsheet_id).worksheet(worksheet_name)
        self.headers = self.ws.row_values(1)
        if COL_STATUS not in self.headers:
            self.ws.update_cell(1, len(self.headers) + 1, COL_STATUS)
            self.headers.append(COL_STATUS)

    def get_rows(self):
        values = self.ws.get_all_values()[1:]  # skip header row
        rows = []
        for i, raw in enumerate(values, start=2):
            if not any(cell.strip() for cell in raw):
                continue  # skip blank rows
            raw = raw + [""] * (len(self.headers) - len(raw))  # pad short rows
            row = dict(zip(self.headers, raw))
            row["_row_num"] = i
            rows.append(row)
        return rows

    def update_status(self, row_num, status):
        col = self.headers.index(COL_STATUS) + 1
        self.ws.update_cell(row_num, col, status)


def get_source():
    if DATA_SOURCE == "google_sheets":
        return GoogleSheetSource(SPREADSHEET_ID, WORKSHEET_NAME, GOOGLE_CREDS_FILE)
    return CSVSource(CSV_PATH)


# ---------------------------------------------------------------------------
# Core logic
# ---------------------------------------------------------------------------
def parse_pickup_time(raw_value, tz):
    if not raw_value:
        return None
    for fmt in TIME_FORMATS:
        try:
            naive = datetime.strptime(raw_value.strip(), fmt)
            return tz.localize(naive)
        except ValueError:
            continue
    log.warning(f"Could not parse pickup time: '{raw_value}'")
    return None


def build_message(driver_name):
    return (
        f"Hello {driver_name}. This is a reminder from Dispatch. "
        "Your pickup is in thirty minutes. "
        "Please call or message the customer now to confirm, "
        "and head to the pickup location on time. Thank you."
    )


def place_call(twilio_client, driver_name, phone_number):
    if DRY_RUN:
        log.info(f"[DRY_RUN] Would call {phone_number} with message: {build_message(driver_name)!r}")
        return "DRY_RUN_SID"
    twiml = f'<Response><Say voice="alice">{build_message(driver_name)}</Say></Response>'
    try:
        call = twilio_client.calls.create(twiml=twiml, to=phone_number, from_=TWILIO_FROM_NUMBER)
        return call.sid
    except TwilioRestException as e:
        log.error(f"Twilio error calling {phone_number}: {e}")
        return None


def get_call_outcome(twilio_client, call_sid):
    if DRY_RUN:
        return "completed"
    time.sleep(CALL_STATUS_WAIT_SECONDS)
    try:
        return twilio_client.calls(call_sid).fetch().status
    except TwilioRestException as e:
        log.error(f"Could not fetch call status for {call_sid}: {e}")
        return "unknown"


def run_once(source, twilio_client, tz, force=False):
    """One pass: check every un-reminded row, call the ones due now."""
    now = datetime.now(tz)
    rows = source.get_rows()
    half_window = POLL_INTERVAL_MINUTES / 2
    window_low = REMINDER_LEAD_MINUTES - half_window
    window_high = REMINDER_LEAD_MINUTES + half_window

    checked, called = 0, 0
    for row in rows:
        status = (row.get(COL_STATUS) or "").strip()
        if status:
            continue  # already handled -- this is what prevents double-calling

        driver_name = (row.get(COL_DRIVER_NAME) or "").strip()
        phone = (row.get(COL_DRIVER_PHONE) or "").strip()
        pickup_dt = parse_pickup_time(row.get(COL_PICKUP_TIME, ""), tz)
        checked += 1

        if not pickup_dt or not phone:
            continue

        minutes_until = (pickup_dt - now).total_seconds() / 60
        due = force or (window_low <= minutes_until <= window_high)

        if due:
            log.info(f"Row {row['_row_num']}: {driver_name} pickup in {minutes_until:.1f} min -> calling {phone}")
            call_sid = place_call(twilio_client, driver_name, phone)
            if call_sid:
                outcome = get_call_outcome(twilio_client, call_sid)
                new_status = "Reminder Sent" if outcome in ("completed", "in-progress") else f"Not Answered ({outcome})"
            else:
                new_status = "Call Failed"
            source.update_status(row["_row_num"], new_status)
            log.info(f"Row {row['_row_num']}: status set to '{new_status}'")
            called += 1

    log.info(f"Pass complete: {checked} pending row(s) checked, {called} call(s) triggered.")


def parse_args():
    p = argparse.ArgumentParser(description="Driver Pickup Reminder Agent")
    p.add_argument("--once", action="store_true",
                    help="Run a single check-and-call pass, then exit (use this for the demo).")
    p.add_argument("--force", action="store_true",
                    help="Ignore the pickup-time window and call every un-reminded row immediately. "
                         "For demo/testing only -- the sample sheet has fixed dates/times, so a normal "
                         "run on any other day would never find a row 'due'.")
    return p.parse_args()


def main():
    args = parse_args()
    log.info(f"Driver Pickup Reminder Agent starting. DATA_SOURCE={DATA_SOURCE} DRY_RUN={DRY_RUN}")
    tz = pytz.timezone(TIMEZONE)
    source = get_source()
    twilio_client = Client(TWILIO_ACCOUNT_SID, TWILIO_AUTH_TOKEN) if not DRY_RUN else None

    if args.once:
        run_once(source, twilio_client, tz, force=args.force)
        return

    while True:
        try:
            run_once(source, twilio_client, tz, force=args.force)
        except Exception:
            log.exception("Unexpected error during run_once")
        time.sleep(POLL_INTERVAL_MINUTES * 60)


if __name__ == "__main__":
    main()
