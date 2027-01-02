"""SY-C lecture reminders.

Setup (Python 3.9+):
    python -m venv .venv
    .venv\\Scripts\\Activate.ps1    # Windows PowerShell
    # source .venv/bin/activate    # macOS/Linux
    pip install "Flask>=3.0,<4" "pdfplumber>=0.11,<1"

Place "SY Timetable Sem-II 2026-27 Version 1.pdf" beside this file, then run:
    python app.py

If the PDF is absent, a clearly labeled sample schedule is used instead.
"""

import logging
import os
import re
from datetime import datetime, time, timedelta, timezone
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import pdfplumber
from flask import Flask, jsonify, render_template_string, request


APP_DIR = Path(__file__).resolve().parent
PDF_PATH = APP_DIR / "SY Timetable Sem-II 2026-27 Version 1.pdf"
DAY_NAMES = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")
DAY_INDEX = {day: index for index, day in enumerate(DAY_NAMES)}
REMINDER_WINDOW_SECONDS = 20
REMINDER_LEAD_SECONDS = 5 * 60
APP_TIMEZONE = timezone(timedelta(hours=5, minutes=30), name="IST")
TIME_RANGE_PATTERN = re.compile(
    r"(\d{1,2})\s*[:.]\s*(\d{2})\s*(am|pm)?\s*to\s*"
    r"(\d{1,2})\s*[:.]\s*(\d{2})\s*(am|pm)?",
    re.IGNORECASE,
)
BATCH_PATTERN = re.compile(r"\(([A-E][1-4])\)", re.IGNORECASE)

MOCK_SCHEDULE = [
    {"day": "Monday", "start": time(9, 0), "end": time(10, 0), "subject": "Sample lecture — replace with the university PDF"},
    {"day": "Monday", "start": time(10, 15), "end": time(11, 15), "subject": "Sample lab — replace with the university PDF"},
    {"day": "Wednesday", "start": time(13, 30), "end": time(14, 30), "subject": "Sample lecture — replace with the university PDF"},
    {"day": "Friday", "start": time(15, 45), "end": time(16, 45), "subject": "Sample lecture — replace with the university PDF"},
]


def _cell_text(value: Optional[str]) -> str:
    return re.sub(r"\s+", " ", value or "").strip()


def _day_name(value: Optional[str]) -> Optional[str]:
    text = _cell_text(value)
    if not text:
        return None
    for candidate in (text, text[::-1]):
        for day in DAY_NAMES[:-1]:
            if candidate.casefold() == day.casefold():
                return day
    return None


def _time_from_parts(hour: int, minute: int, meridiem: str) -> time:
    normalized_hour = hour % 12
    if meridiem.lower() == "pm":
        normalized_hour += 12
    return time(normalized_hour, minute)


def _parse_time_range(value: Optional[str]) -> Optional[Tuple[time, time]]:
    match = TIME_RANGE_PATTERN.search(_cell_text(value))
    if not match:
        return None

    start_hour, start_minute = int(match.group(1)), int(match.group(2))
    start_period = (match.group(3) or "").lower()
    end_hour, end_minute = int(match.group(4)), int(match.group(5))
    end_period = (match.group(6) or start_period).lower()

    if not start_period:
        start_period = "pm" if start_hour == 12 else "am"
    if end_hour == 12 and end_period == "am" and start_period == "am" and start_hour < 12:
        end_period = "pm"

    start = _time_from_parts(start_hour, start_minute, start_period)
    end = _time_from_parts(end_hour, end_minute, end_period)
    if end <= start:
        return None
    return start, end


def _header_details(table, rows):
    for row_index, row in enumerate(rows):
        if len(row) < 12 or "time" not in _cell_text(row[1]).casefold():
            continue

        header_cells = table.rows[row_index].cells
        following_row = rows[row_index + 1] if row_index + 1 < len(rows) else []
        break_columns = {
            index
            for index, value in enumerate(following_row)
            if _cell_text(value).casefold() in {"sb", "lb"}
        }
        slots = {}
        for column in range(2, min(len(row), len(header_cells))):
            time_range = _parse_time_range(row[column])
            cell = header_cells[column]
            if time_range and cell and column not in break_columns:
                slots[column] = {
                    "start": time_range[0],
                    "end": time_range[1],
                    "x0": cell[0],
                    "x1": cell[2],
                }
        if slots:
            return row_index, slots
    return None


def _nearest_slot(slots, x_position, edge):
    column = min(slots, key=lambda item: abs(slots[item][edge] - x_position))
    if abs(slots[column][edge] - x_position) > 4:
        return None
    return column


def extract_schedules(pdf_path: Path) -> Dict[str, List[Dict[str, object]]]:
    """Extract each SY division's entries from the timetable grid."""
    extracted_by_division = {}
    active_slots = None

    with pdfplumber.open(str(pdf_path)) as pdf:
        for page in pdf.pages:
            for table in page.find_tables():
                rows = table.extract()
                if not rows:
                    continue
                header = _header_details(table, rows)
                if header:
                    active_slots = header[1]

                if not active_slots:
                    continue

                current_day = None
                for row_index, row in enumerate(rows):
                    if not row:
                        continue
                    current_day = _day_name(row[0]) or current_day
                    if not current_day or len(row) < 2:
                        continue
                    division_match = re.fullmatch(
                        r"SY[\s-]*([A-E])", _cell_text(row[1]), re.IGNORECASE
                    )
                    if division_match is None:
                        continue

                    division = "SY-" + division_match.group(1).upper()
                    division_cell = table.rows[row_index].cells[1]
                    if not division_cell:
                        continue
                    division_top, division_bottom = division_cell[1], division_cell[3]
                    row_events = []
                    seen_cells = set()

                    for source_row_index, source_row in enumerate(rows):
                        source_cells = table.rows[source_row_index].cells
                        for column in active_slots:
                            if column >= len(source_row) or column >= len(source_cells):
                                continue
                            subject = source_row[column]
                            cell = source_cells[column]
                            if not subject or not cell:
                                continue
                            x0, top, x1, bottom = cell
                            if min(bottom, division_bottom) - max(top, division_top) <= 0.1:
                                continue

                            cell_key = (round(x0, 2), round(top, 2), round(x1, 2), round(bottom, 2))
                            if cell_key in seen_cells:
                                continue
                            seen_cells.add(cell_key)

                            start_column = _nearest_slot(active_slots, x0, "x0")
                            end_column = _nearest_slot(active_slots, x1, "x1")
                            if start_column is None or end_column is None:
                                continue

                            subject_parts = [
                                _cell_text(part)
                                for part in str(subject).splitlines()
                                if _cell_text(part)
                            ]
                            label = " · ".join(subject_parts)
                            if not label:
                                continue
                            row_events.append(
                                {
                                    "day": current_day,
                                    "start": active_slots[start_column]["start"],
                                    "end": active_slots[end_column]["end"],
                                    "subject": label,
                                }
                            )

                    row_events.sort(key=lambda event: event["start"])
                    merged_events = []
                    for event in row_events:
                        if re.fullmatch(r"\([^()]+\)", event["subject"]) and merged_events:
                            merged_events[-1]["subject"] += event["subject"]
                            continue
                        merged_events.append(event)
                    extracted_by_division.setdefault(division, []).extend(merged_events)

    if not extracted_by_division:
        raise ValueError("The PDF was read, but no SY division timetable entries could be extracted.")

    schedules = {}
    for division, extracted in extracted_by_division.items():
        unique = {}
        for event in extracted:
            key = (event["day"], event["start"], event["end"], event["subject"])
            unique[key] = event
        schedules[division] = sorted(
            unique.values(),
            key=lambda event: (DAY_INDEX[event["day"]], event["start"], event["subject"]),
        )
    return schedules


def load_schedules():
    if not PDF_PATH.is_file():
        logging.warning("Timetable PDF not found at %s; using the sample schedule.", PDF_PATH)
        return {"SY-C": MOCK_SCHEDULE}, True, "PDF not found; showing a sample schedule."
    return extract_schedules(PDF_PATH), False, ""


SCHEDULES, USING_MOCK_SCHEDULE, SOURCE_NOTICE = load_schedules()
AVAILABLE_DIVISIONS = tuple(sorted(SCHEDULES))
DEFAULT_DIVISION = "SY-C" if "SY-C" in SCHEDULES else AVAILABLE_DIVISIONS[0]
BATCHES_BY_DIVISION = {
    division: tuple(
        sorted(
            {
                match.group(1).upper()
                for lecture in SCHEDULES[division]
                for match in BATCH_PATTERN.finditer(lecture["subject"])
            }
        )
    )
    or tuple(f"{division[-1]}{number}" for number in range(1, 5))
    for division in AVAILABLE_DIVISIONS
}
DEFAULT_BATCH = (
    f"{DEFAULT_DIVISION[-1]}1"
    if f"{DEFAULT_DIVISION[-1]}1" in BATCHES_BY_DIVISION[DEFAULT_DIVISION]
    else BATCHES_BY_DIVISION[DEFAULT_DIVISION][0]
)
def app_now() -> datetime:
    return datetime.now(APP_TIMEZONE)


def schedule_for_batch(division: str, batch: str):
    schedule_by_day = {day: [] for day in DAY_NAMES}
    for lecture in SCHEDULES[division]:
        subjects = []
        for subject in lecture["subject"].split(" · "):
            batch_match = BATCH_PATTERN.search(subject)
            if batch_match and batch_match.group(1).upper() != batch:
                continue
            subjects.append(subject)
        if subjects:
            schedule_by_day[lecture["day"]].append(
                {**lecture, "subject": " · ".join(subjects)}
            )
    return schedule_by_day

app = Flask(__name__)


PAGE = r"""
<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>SY-C Lecture Reminders</title>
  <style>
    :root {
      color-scheme: light;
      --ink: #17243b;
      --muted: #64748b;
      --paper: #f3f6fb;
      --line: #e2e8f0;
      --blue: #3559dc;
      --blue-soft: #edf2ff;
    }
    * { box-sizing: border-box; }
    body {
      margin: 0;
      background: var(--paper);
      color: var(--ink);
      font: 15px/1.5 Inter, ui-sans-serif, system-ui, -apple-system, "Segoe UI", sans-serif;
    }
    .shell { max-width: 1160px; margin: 0 auto; padding: 36px 22px 56px; }
    header { display: flex; justify-content: space-between; align-items: flex-start; gap: 20px; margin-bottom: 26px; }
    .header-controls { display: flex; flex-wrap: wrap; align-items: center; justify-content: flex-end; gap: 10px; }
    .division-picker { display: flex; align-items: center; gap: 8px; color: var(--muted); font-size: 12px; font-weight: 700; }
    select { border: 1px solid var(--line); border-radius: 999px; padding: 9px 30px 9px 12px; background: white; color: var(--ink); font: inherit; font-size: 12px; font-weight: 700; }
    .eyebrow { color: var(--blue); font-size: 12px; font-weight: 800; letter-spacing: .12em; text-transform: uppercase; }
    h1 { margin: 5px 0 4px; font-size: clamp(26px, 4vw, 36px); letter-spacing: -.04em; }
    .subtitle { margin: 0; color: var(--muted); }
    .source-pill { display: inline-flex; align-items: center; gap: 8px; padding: 8px 12px; border: 1px solid var(--line); border-radius: 999px; background: white; color: var(--muted); font-size: 12px; font-weight: 700; white-space: nowrap; }
    .source-dot { width: 8px; height: 8px; border-radius: 50%; background: {% if using_mock %}#d97706{% else %}#16a36a{% endif %}; }
    .notice { margin: 0 0 18px; padding: 13px 16px; border: 1px solid #f4d28c; border-radius: 12px; background: #fff8e8; color: #82530a; }
    .live-grid { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 14px; }
    .hero { min-height: 150px; display: grid; grid-template-columns: minmax(0, 1fr) auto; align-items: center; gap: 16px; padding: 22px 24px; border-radius: 18px; background: linear-gradient(120deg, #1d327f, #385cdd); color: white; box-shadow: 0 14px 35px #2446aa24; }
    .hero.current { background: linear-gradient(120deg, #176b58, #19a278); }
    .hero-empty { opacity: .8; }
    .hero h2 { margin: 2px 0 5px; font-size: 19px; }
    .hero p { margin: 0; color: #dce5ff; }
    .hero-label { color: #b9c9ff; font-size: 11px; font-weight: 800; letter-spacing: .13em; text-transform: uppercase; }
    .hero-info { margin-top: 12px; font-size: 13px; color: #dce5ff; }
    .notification-controls { display: flex; justify-content: space-between; align-items: center; gap: 15px; margin-top: 12px; padding: 12px 15px; border: 1px solid var(--line); border-radius: 12px; background: white; color: var(--muted); font-size: 13px; }
    .notification-controls button { border: 1px solid var(--line); }
    button { border: 0; border-radius: 10px; padding: 11px 15px; background: white; color: #2544b4; font: inherit; font-size: 13px; font-weight: 800; cursor: pointer; }
    button:hover { background: #eef2ff; }
    .section-heading { display: flex; justify-content: space-between; align-items: baseline; gap: 14px; margin: 32px 0 14px; }
    .section-heading h2 { margin: 0; font-size: 20px; letter-spacing: -.02em; }
    .section-heading p { margin: 0; color: var(--muted); font-size: 13px; }
    #local-clock { font-weight: 700; }
    .week { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 14px; }
    .day-card { overflow: hidden; border: 1px solid var(--line); border-radius: 14px; background: white; }
    .day-title { display: flex; justify-content: space-between; align-items: center; padding: 13px 16px; border-bottom: 1px solid var(--line); }
    .day-title h3 { margin: 0; font-size: 15px; }
    .count { color: var(--muted); font-size: 12px; }
    .lecture-list { list-style: none; margin: 0; padding: 0; }
    .lecture { display: grid; grid-template-columns: minmax(126px, 136px) minmax(0, 1fr); gap: 10px; padding: 13px 16px; }
    .lecture + .lecture { border-top: 1px solid #f0f3f8; }
    .lecture-time { color: var(--blue); font-size: 11px; font-weight: 800; white-space: nowrap; font-variant-numeric: tabular-nums; }
    .lecture-subject { color: var(--ink); font-size: 13px; font-weight: 650; overflow-wrap: anywhere; }
    .empty { padding: 15px 16px; color: var(--muted); font-size: 13px; }
    .footer-note { margin: 20px 2px 0; color: var(--muted); font-size: 12px; }
    .sr-only { position: absolute; width: 1px; height: 1px; padding: 0; margin: -1px; overflow: hidden; clip: rect(0,0,0,0); white-space: nowrap; border: 0; }
    @media (max-width: 680px) {
      .shell { padding: 25px 14px 40px; }
      header { flex-direction: column; }
      .header-controls { justify-content: flex-start; }
      .live-grid { grid-template-columns: 1fr; }
      .hero { grid-template-columns: minmax(0, 1fr) auto; }
      .hero button { justify-self: start; }
      .notification-controls { align-items: flex-start; flex-direction: column; }
      .week { grid-template-columns: 1fr; }
      .section-heading { align-items: flex-start; flex-direction: column; }
    }
  </style>
</head>
<body>
  <main class="shell">
    <header>
      <div>
        <div class="eyebrow">Student timetable · Division SY-C</div>
        <h1>Your week, at a glance.</h1>
        <p class="subtitle">A five-minute heads-up for your next lecture.</p>
      </div>
      <div class="header-controls">
        <form class="division-picker" method="get">
          <label for="division">Class</label>
          <select id="division" name="division" onchange="this.form.submit()">
            {% for division in divisions %}
            <option value="{{ division }}" {% if division == selected_division %}selected{% endif %}>{{ division }}</option>
            {% endfor %}
          </select>
          <label for="batch">Batch</label>
          <select id="batch" name="batch" onchange="this.form.submit()">
            {% for batch in batches %}
            <option value="{{ batch }}" {% if batch == selected_batch %}selected{% endif %}>{{ batch }}</option>
            {% endfor %}
          </select>
        </form>
        <div class="source-pill"><span class="source-dot"></span>{{ "Sample schedule" if using_mock else "PDF timetable loaded" }}</div>
      </div>
    </header>

    {% if source_notice %}
    <div class="notice" role="status">{{ source_notice }}</div>
    {% endif %}

    <section class="live-grid" aria-live="polite">
      <article class="hero current">
        <div>
          <div class="hero-label">Current lecture</div>
          <h2 id="current-subject">Checking the schedule…</h2>
          <p id="current-details">Looking up what is happening now.</p>
        </div>
      </article>
      <article class="hero">
        <div>
          <div class="hero-label" id="next-label">Next lecture</div>
          <h2 id="next-subject">Checking the schedule…</h2>
          <p id="next-details">The reminder service checks every 10 seconds.</p>
        </div>
      </article>
    </section>
    <div class="notification-controls">
      <span id="notification-status">Enable browser notifications to receive a desktop alert.</span>
      <button id="enable-notifications" type="button">Enable notifications</button>
    </div>
    <div id="reminder-banner" class="sr-only" role="alert"></div>

    <div class="section-heading">
      <h2>Weekly timetable</h2>
      <p>App time (IST): <span id="local-clock">Checking…</span></p>
    </div>
    <section class="week" aria-label="Weekly SY-C timetable">
      {% for day in days %}
      <article class="day-card">
        <div class="day-title">
          <h3>{{ day }}</h3>
          <span class="count">{{ schedule_by_day[day]|length }} {{ "lecture" if schedule_by_day[day]|length == 1 else "lectures" }}</span>
        </div>
        {% if schedule_by_day[day] %}
        <ul class="lecture-list">
          {% for lecture in schedule_by_day[day] %}
          <li class="lecture">
            <time class="lecture-time">{{ lecture.start.strftime('%I:%M %p') }}–{{ lecture.end.strftime('%I:%M %p') }}</time>
            <span class="lecture-subject">{{ lecture.subject }}</span>
          </li>
          {% endfor %}
        </ul>
        {% else %}
        <div class="empty">No classes listed.</div>
        {% endif %}
      </article>
      {% endfor %}
    </section>
    <p class="footer-note">Keep this page open for reminders. Browser notification permission is requested only when you choose to enable it.</p>
  </main>
  <script>
    const nextLabel = document.getElementById("next-label");
    const nextSubject = document.getElementById("next-subject");
    const nextDetails = document.getElementById("next-details");
    const currentSubject = document.getElementById("current-subject");
    const currentDetails = document.getElementById("current-details");
    const localClock = document.getElementById("local-clock");
    const notificationStatus = document.getElementById("notification-status");
    const enableButton = document.getElementById("enable-notifications");
    const reminderBanner = document.getElementById("reminder-banner");
    const notifiedLectures = new Set();
    let notificationsEnabled = false;

    function formatLecture(lecture) {
      const start = new Date(lecture.scheduled_at);
      const dayAndDate = start.toLocaleDateString(undefined, { weekday: "long", month: "short", day: "numeric", timeZone: "Asia/Kolkata" });
      const time = start.toLocaleTimeString(undefined, { hour: "numeric", minute: "2-digit", timeZone: "Asia/Kolkata" });
      return { dayAndDate, time };
    }

    function showLecture(lecture, isReminder) {
      const formatted = formatLecture(lecture);
      nextLabel.textContent = isReminder ? "Starting in about 5 minutes" : "Next lecture";
      nextSubject.textContent = lecture.subject;
      nextDetails.textContent = `${formatted.dayAndDate} · ${formatted.time}`;
    }

    async function checkForLecture() {
      try {
        const response = await fetch("/api/next_lecture?division={{ selected_division }}&batch={{ selected_batch }}", { cache: "no-store" });
        if (!response.ok) throw new Error(`Reminder service returned ${response.status}`);
        const data = await response.json();
        localClock.textContent = new Date(data.server_time).toLocaleTimeString(undefined, {
          hour: "numeric",
          minute: "2-digit",
          second: "2-digit",
          timeZone: "Asia/Kolkata",
        });

        if (data.current_lecture) {
          const currentTime = formatLecture(data.current_lecture);
          currentSubject.textContent = data.current_lecture.subject;
          currentDetails.textContent = `${currentTime.dayAndDate} · ${currentTime.time}–${new Date(data.current_lecture.ends_at).toLocaleTimeString(undefined, { hour: "numeric", minute: "2-digit", timeZone: "Asia/Kolkata" })}`;
        } else {
          currentSubject.textContent = "No lecture in progress.";
          currentDetails.textContent = "You're between classes right now.";
        }

        if (data.reminder) {
          showLecture(data.reminder, true);
          const key = `${data.reminder.date}|${data.reminder.start_time}|${data.reminder.subject}`;
          reminderBanner.textContent = `Lecture starting in about five minutes: ${data.reminder.subject} at ${data.reminder.start_time}.`;
          reminderBanner.className = "notice";
          if (!notifiedLectures.has(key)) {
            notifiedLectures.add(key);
            if (notificationsEnabled && "Notification" in window && Notification.permission === "granted") {
              new Notification("Lecture starting in about 5 minutes", {
                body: `${data.reminder.subject} · ${formatLecture(data.reminder).time}`,
              });
            }
          }
        } else {
          reminderBanner.textContent = "";
          reminderBanner.className = "sr-only";
          if (data.next_lecture) showLecture(data.next_lecture, false);
          else {
            nextLabel.textContent = "No upcoming lectures";
            nextSubject.textContent = "Your timetable is clear.";
            nextDetails.textContent = "There are no classes in the next seven days.";
          }
        }
      } catch (error) {
        notificationStatus.textContent = `Could not check for reminders: ${error.message}`;
      }
    }

    enableButton.addEventListener("click", async () => {
      if (!("Notification" in window)) {
        notificationStatus.textContent = "This browser does not support desktop notifications.";
        return;
      }
      const permission = await Notification.requestPermission();
      notificationsEnabled = permission === "granted";
      notificationStatus.textContent = notificationsEnabled
        ? "Desktop notifications are enabled."
        : "Notifications are blocked. The on-page reminder will still appear.";
      enableButton.textContent = notificationsEnabled ? "Notifications enabled" : "Try notifications again";
      enableButton.disabled = notificationsEnabled;
    });

    checkForLecture();
    window.setInterval(checkForLecture, 10000);
  </script>
</body>
</html>
"""


@app.get("/")
def dashboard():
    requested_division = request.args.get("division", DEFAULT_DIVISION).upper()
    selected_division = (
        requested_division if requested_division in SCHEDULES else DEFAULT_DIVISION
    )
    available_batches = BATCHES_BY_DIVISION[selected_division]
    requested_batch = request.args.get("batch", DEFAULT_BATCH).upper()
    selected_batch = (
        requested_batch if requested_batch in available_batches else available_batches[0]
    )
    return render_template_string(
        PAGE,
        days=DAY_NAMES[:-1],
        schedule_by_day=schedule_for_batch(selected_division, selected_batch),
        divisions=AVAILABLE_DIVISIONS,
        selected_division=selected_division,
        batches=available_batches,
        selected_batch=selected_batch,
        using_mock=USING_MOCK_SCHEDULE,
        source_notice=SOURCE_NOTICE,
    )


@app.get("/api/next_lecture")
def next_lecture():
    now = app_now()
    today = now.date()
    selected_division = request.args.get("division", DEFAULT_DIVISION).upper()
    if selected_division not in SCHEDULES:
        return jsonify({"error": "Choose a division listed in the timetable."}), 400

    available_batches = BATCHES_BY_DIVISION[selected_division]
    selected_batch = request.args.get(
        "batch", DEFAULT_BATCH if selected_division == DEFAULT_DIVISION else available_batches[0]
    ).upper()
    if selected_batch not in available_batches:
        return jsonify({"error": "Choose a batch listed for the selected division."}), 400

    schedule_by_day = schedule_for_batch(selected_division, selected_batch)
    current = None
    next_item = None
    next_starts_at = None
    reminder = None

    for day_offset in range(8):
        lecture_date = today + timedelta(days=day_offset)
        day = DAY_NAMES[lecture_date.weekday()]
        for lecture in schedule_by_day[day]:
            starts_at = datetime.combine(lecture_date, lecture["start"]).replace(
                tzinfo=APP_TIMEZONE
            )
            ends_at = datetime.combine(lecture_date, lecture["end"]).replace(
                tzinfo=APP_TIMEZONE
            )
            item = {
                "day": day,
                "date": lecture_date.isoformat(),
                "start_time": lecture["start"].strftime("%H:%M"),
                "end_time": lecture["end"].strftime("%H:%M"),
                "scheduled_at": starts_at.isoformat(timespec="seconds"),
                "ends_at": ends_at.isoformat(timespec="seconds"),
                "subject": lecture["subject"],
            }
            if starts_at <= now < ends_at:
                if current is None:
                    current = item
            elif starts_at > now and next_item is None:
                seconds_until = (starts_at - now).total_seconds()
                item["minutes_until"] = int((seconds_until + 59) // 60)
                next_item = item
                next_starts_at = starts_at
        if next_item is not None:
            break

    if next_item is not None:
        seconds_until = (next_starts_at - now).total_seconds()
        if REMINDER_LEAD_SECONDS - REMINDER_WINDOW_SECONDS < seconds_until <= REMINDER_LEAD_SECONDS:
            reminder = next_item

    return jsonify(
        {
            "server_time": now.isoformat(timespec="seconds"),
            "division": selected_division,
            "batch": selected_batch,
            "reminder_window_seconds": REMINDER_WINDOW_SECONDS,
            "current_lecture": current,
            "reminder": reminder,
            "next_lecture": next_item,
        }
    )


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    app.run(host="0.0.0.0", port=port, debug=False)
