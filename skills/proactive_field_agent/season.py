"""Whether a board is inside its growing season.

Disease warnings and ripening summaries describe vines that carry leaves and
fruit. Outside the season the same weather produces the same numbers, and a
message built on them tells the grower nothing. The season is defined once, in
the field repository's ``season_gate`` (leaf and season-end dates per field,
1 April to 30 September unless a field says otherwise); this module asks it
for a whole board.

Nothing here decides silently on a guess: if the season definition cannot be
read, the board counts as in season and its messages go out as before.
"""

import datetime as dt
import importlib.util
import os


def _season_gate(repo_path):
    """Load the field repository's season definition without touching sys.path."""
    path = os.path.join(repo_path or "", "season_gate.py")
    try:
        spec = importlib.util.spec_from_file_location("field_season_gate", path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module
    except Exception:
        return None


def _day(value):
    if isinstance(value, dt.datetime):
        return value.date()
    if isinstance(value, dt.date):
        return value
    if value:
        return dt.date.fromisoformat(str(value)[:10])
    return dt.date.today()


def _window_day(value):
    if not value:
        return None
    try:
        return _day(value)
    except (TypeError, ValueError):
        return None


def board_season(repo_path, profiles, day=None, lead_days=0):
    """Season status of the board: active while any of its fields is.

    ``lead_days`` opens the season that many days early, for messages built on
    a forecast that already reaches into it.
    """
    today = _day(day)
    gate = _season_gate(repo_path)
    if gate is None or not profiles:
        return {"active": True, "known": False, "day": today.isoformat()}
    windows = []
    by_field = {}
    for profile in profiles:
        metadata = profile.get("profile") or profile.get("metadata") or {}
        try:
            window = gate.active_season_window(today, None, {"metadata": metadata})
        except Exception:
            return {"active": True, "known": False, "day": today.isoformat()}
        if not isinstance(window, dict):
            continue
        start = _window_day(window.get("start"))
        end = _window_day(window.get("end"))
        if start and end:
            windows.append((start, end))
            if profile.get("field_id"):
                by_field[str(profile["field_id"])] = {
                    "start": start.isoformat(), "end": end.isoformat(),
                }
    if not windows:
        return {"active": True, "known": False, "day": today.isoformat()}
    lead = dt.timedelta(days=max(0, int(lead_days or 0)))
    active = any(start - lead <= today <= end for start, end in windows)
    return {
        "active": active,
        "known": True,
        "day": today.isoformat(),
        "start": min(start for start, _ in windows).isoformat(),
        "end": max(end for _, end in windows).isoformat(),
        "lead_days": int(lead.days),
        # Each field's own season of this year: a field is its own unit.
        "fields": by_field,
    }
