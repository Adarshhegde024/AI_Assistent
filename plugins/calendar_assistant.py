"""Calendar Assistant plugin: Google Calendar OAuth2 + zero-setup local schedule planner."""
from __future__ import annotations

import json
import sys
import uuid
from datetime import datetime, timedelta
from pathlib import Path

from memory.config_manager import get_plugin_config

_NAMESPACE = "calendar_assistant"
_SCOPES = ["https://www.googleapis.com/auth/calendar"]


def _base_dir() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys.executable).parent
    return Path(__file__).resolve().parent.parent


LOCAL_CAL_PATH = _base_dir() / "config" / "local_calendar.json"


def _local_load() -> list[dict]:
    if not LOCAL_CAL_PATH.exists():
        return []
    try:
        data = json.loads(LOCAL_CAL_PATH.read_text(encoding="utf-8"))
        return data if isinstance(data, list) else []
    except Exception:
        return []


def _local_save(events: list[dict]) -> None:
    LOCAL_CAL_PATH.parent.mkdir(parents=True, exist_ok=True)
    LOCAL_CAL_PATH.write_text(json.dumps(events, indent=2, ensure_ascii=False), encoding="utf-8")


def _parse_dt(raw: str) -> datetime:
    s = (raw or "").strip().replace("Z", "")
    for fmt in ("%Y-%m-%d %H:%M", "%Y-%m-%dT%H:%M", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d"):
        try:
            return datetime.strptime(s[:19], fmt)
        except ValueError:
            continue
    return datetime.fromisoformat(s)


def _google_service(cfg: dict, interactive: bool = False):
    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials
    from google_auth_oauthlib.flow import InstalledAppFlow
    from googleapiclient.discovery import build

    cred_path = Path(
        cfg.get("credentials_path") or (_base_dir() / "config" / "calendar_credentials.json")
    ).expanduser()
    tok_path = _base_dir() / "config" / "calendar_token.json"

    creds = Credentials.from_authorized_user_file(str(tok_path), _SCOPES) if tok_path.exists() else None
    if not creds or not creds.valid:
        if creds and creds.expired and creds.refresh_token:
            creds.refresh(Request())
        elif interactive:
            if not cred_path.exists():
                raise FileNotFoundError(f"Google OAuth client secrets not found at {cred_path}")
            flow = InstalledAppFlow.from_client_secrets_file(str(cred_path), _SCOPES)
            creds = flow.run_local_server(port=0)
        else:
            return None
        tok_path.parent.mkdir(parents=True, exist_ok=True)
        tok_path.write_text(creds.to_json(), encoding="utf-8")
    return build("calendar", "v3", credentials=creds, cache_discovery=False)


def _connect_action(values: dict) -> tuple[bool, str]:
    try:
        svc = _google_service(values, interactive=True)
        if svc is None:
            return False, "No calendar_credentials.json found — local schedule mode remains active."
        cal = svc.calendars().get(calendarId="primary").execute()
        return True, f"Connected Google Calendar: {cal.get('summary', 'primary')}"
    except Exception as exc:
        return False, f"Calendar auth check: {exc} (Local offline calendar still active!)"


PLUGIN = {
    "name": "calendar_assistant",
    "description": (
        "Schedule & Google Calendar assistant (`list_upcoming`, `create_event`, `free_slots`, "
        "`delete_event`, `status`). Uses Google Calendar OAuth2 when connected, and seamlessly "
        "falls back to persistent local scheduling (`config/local_calendar.json`) with conflict detection."
    ),
    "parameters": {
        "type": "OBJECT",
        "properties": {
            "action": {
                "type": "STRING",
                "enum": ["list_upcoming", "create_event", "free_slots", "delete_event", "status"],
                "description": "Calendar action to run.",
            },
            "title": {"type": "STRING", "description": "Event title/summary."},
            "start_time": {"type": "STRING", "description": "Event start e.g. '2026-12-31 19:00' or ISO datetime."},
            "duration_minutes": {"type": "INTEGER", "description": "Duration in minutes (default 60)."},
            "description": {"type": "STRING", "description": "Optional event notes/agenda."},
            "location": {"type": "STRING", "description": "Optional event location or meeting link."},
            "days": {"type": "INTEGER", "description": "Lookahead days for list_upcoming (default 7)."},
            "date": {"type": "STRING", "description": "Target date 'YYYY-MM-DD' for free_slots (default today)."},
            "event_id": {"type": "STRING", "description": "Event ID for delete_event."},
        },
        "required": ["action"],
    },
}

PLUGIN_SETTINGS = {
    "namespace": _NAMESPACE,
    "title": "Calendar Assistant",
    "fields": [
        {
            "key": "credentials_path",
            "label": "Google OAuth JSON (optional)",
            "type": "text",
            "default": str(_base_dir() / "config" / "calendar_credentials.json"),
        },
        {
            "key": "timezone",
            "label": "Local Timezone",
            "type": "text",
            "default": "Asia/Kolkata",
        },
    ],
    "action": {
        "label": "CONNECT GOOGLE",
        "run": _connect_action,
    },
}


def get_upcoming_events(days: int = 2, limit: int = 6) -> list[dict]:
    """Read upcoming events from Google Calendar or local calendar cleanly."""
    cfg = get_plugin_config(_NAMESPACE)
    now = datetime.now()
    end = now + timedelta(days=max(1, days))

    try:
        svc = _google_service(cfg, interactive=False)
        if svc is not None:
            res = svc.events().list(
                calendarId="primary",
                timeMin=now.isoformat() + "Z",
                timeMax=end.isoformat() + "Z",
                maxResults=limit,
                singleEvents=True,
                orderBy="startTime",
            ).execute()
            out = []
            for ev in res.get("items", []):
                st = (ev.get("start") or {}).get("dateTime") or (ev.get("start") or {}).get("date") or ""
                en = (ev.get("end") or {}).get("dateTime") or (ev.get("end") or {}).get("date") or ""
                out.append({
                    "id": ev.get("id", ""),
                    "title": ev.get("summary", "(Untitled)"),
                    "start": st[:16].replace("T", " "),
                    "end": en[:16].replace("T", " "),
                    "location": ev.get("location", ""),
                    "backend": "google",
                })
            return out
    except Exception:
        pass

    local = []
    for ev in _local_load():
        try:
            st_dt = _parse_dt(ev["start"])
            if now - timedelta(hours=1) <= st_dt <= end:
                local.append(dict(ev, backend="local"))
        except Exception:
            continue
    local.sort(key=lambda e: e.get("start", ""))
    return local[:limit]


def run(parameters: dict, player=None, session_memory=None) -> str:
    params = parameters or {}
    action = str(params.get("action") or "list_upcoming").lower().strip()
    cfg = get_plugin_config(_NAMESPACE)

    try:
        if action == "status":
            tok_exists = (_base_dir() / "config" / "calendar_token.json").exists()
            local_cnt = len(_local_load())
            return (
                f"Calendar Assistant ready. Google OAuth: {'connected' if tok_exists else 'not paired (using local planner)'}; "
                f"Local events stored: {local_cnt}."
            )

        if action == "list_upcoming":
            days = int(params.get("days") or 7)
            evs = get_upcoming_events(days=days, limit=12)
            if not evs:
                return f"No upcoming events in the next {days} day(s)."
            lines = [f"- {e['start']} -> {e['title']}" + (f" ({e['location']})" if e.get("location") else "") for e in evs]
            txt = f"Upcoming schedule (next {days} day(s)):\n" + "\n".join(lines)
            if player:
                try:
                    player.show_content("UPCOMING CALENDAR", txt)
                except Exception:
                    pass
            return txt

        if action == "create_event":
            title = (params.get("title") or "").strip()
            raw_start = (params.get("start_time") or "").strip()
            if not title or not raw_start:
                return "Provide both 'title' and 'start_time' (e.g. '2026-12-31 19:00')."
            st_dt = _parse_dt(raw_start)
            dur_m = max(15, int(params.get("duration_minutes") or 60))
            en_dt = st_dt + timedelta(minutes=dur_m)

            # Check for overlaps against upcoming schedule
            existing = get_upcoming_events(days=30, limit=50)
            for ex in existing:
                try:
                    ex_st = _parse_dt(ex["start"])
                    ex_en = _parse_dt(ex["end"])
                    if st_dt < ex_en and en_dt > ex_st:
                        return f"Schedule conflict: '{title}' overlaps with '{ex['title']}' ({ex['start']} - {ex['end']})."
                except Exception:
                    continue

            svc = None
            try:
                svc = _google_service(cfg, interactive=False)
            except Exception:
                svc = None

            if svc is not None:
                tz = str(cfg.get("timezone") or "Asia/Kolkata")
                body = {
                    "summary": title,
                    "description": str(params.get("description") or ""),
                    "location": str(params.get("location") or ""),
                    "start": {"dateTime": st_dt.strftime("%Y-%m-%dT%H:%M:%S"), "timeZone": tz},
                    "end": {"dateTime": en_dt.strftime("%Y-%m-%dT%H:%M:%S"), "timeZone": tz},
                }
                created = svc.events().insert(calendarId="primary", body=body).execute()
                return f"Created Google Calendar event '{title}' at {st_dt.strftime('%Y-%m-%d %H:%M')} (id={created.get('id')})."

            events = _local_load()
            ev_id = uuid.uuid4().hex[:8]
            events.append({
                "id": ev_id,
                "title": title,
                "start": st_dt.strftime("%Y-%m-%d %H:%M"),
                "end": en_dt.strftime("%Y-%m-%d %H:%M"),
                "description": str(params.get("description") or ""),
                "location": str(params.get("location") or ""),
            })
            _local_save(events)
            return f"Scheduled '{title}' locally for {st_dt.strftime('%Y-%m-%d %H:%M')} ({dur_m}m, id={ev_id})."

        if action == "free_slots":
            day_str = (params.get("date") or datetime.now().strftime("%Y-%m-%d")).strip()[:10]
            day_dt = datetime.strptime(day_str, "%Y-%m-%d")
            busy = []
            for e in get_upcoming_events(days=14, limit=60):
                if e.get("start", "").startswith(day_str):
                    try:
                        busy.append((_parse_dt(e["start"]), _parse_dt(e["end"])))
                    except Exception:
                        pass
            busy.sort()
            slots = []
            cur = day_dt.replace(hour=9, minute=0)
            end_of_day = day_dt.replace(hour=22, minute=0)
            for bst, ben in busy:
                if bst > cur + timedelta(minutes=45):
                    slots.append(f"{cur.strftime('%H:%M')}-{min(bst, end_of_day).strftime('%H:%M')}")
                cur = max(cur, ben)
            if end_of_day > cur + timedelta(minutes=45):
                slots.append(f"{cur.strftime('%H:%M')}-{end_of_day.strftime('%H:%M')}")
            return f"Free focus slots on {day_str}: " + (", ".join(slots) if slots else "fully booked.")

        if action == "delete_event":
            eid = (params.get("event_id") or "").strip()
            title_q = (params.get("title") or "").strip().lower()
            events = _local_load()
            kept = [e for e in events if not ((eid and e.get("id") == eid) or (title_q and title_q in e.get("title", "").lower()))]
            if len(kept) < len(events):
                _local_save(kept)
                return f"Removed {len(events) - len(kept)} matching event(s) from schedule."
            return "No matching local event found to delete."

        return f"Unknown calendar_assistant action: '{action}'"
    except Exception as exc:
        return f"calendar_assistant '{action}' failed: {exc}"
