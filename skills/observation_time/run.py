#!/usr/bin/env python3
"""When did it happen?

A person tells a device what they saw or did: "I saw spots yesterday",
"racked tank 4 on Monday at 10:30", "hace tres días". The device keeps the
record under a day. This skill works that day out from the person's own words
and says where the day came from, so that a record never silently carries the
moment it was typed in place of the day it happened.

It knows nothing about any application. A vineyard, a cellar, a laboratory
bench or a tank sensor log use it the same way: give it the words and the
moment they were said; get back the day, where the day came from, and one
line to show the person before anything is saved.

Where the day came from (`source`):

    given      the caller passed the day itself (a form field, another device)
    stated     the person named it: "yesterday", "el martes", "12/05", "May 12"
    assumed    the person named no day; the day of the message is proposed
    ambiguous  the person named several different days, or only a future one;
               nothing is proposed and the person has to be asked

Catalan, Spanish and English. Dates written in figures are read day first.
Standard library only.
"""

import datetime as dt
import json
import os
import re
import sys
import unicodedata


WEEKDAYS = {
    "ca": ["dilluns", "dimarts", "dimecres", "dijous", "divendres", "dissabte", "diumenge"],
    "es": ["lunes", "martes", "miercoles", "jueves", "viernes", "sabado", "domingo"],
    "en": ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"],
}
WEEKDAY_NAMES = {
    "ca": ["dilluns", "dimarts", "dimecres", "dijous", "divendres", "dissabte", "diumenge"],
    "es": ["lunes", "martes", "miércoles", "jueves", "viernes", "sábado", "domingo"],
    "en": ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"],
}
MONTHS = {
    "gener": 1, "febrer": 2, "marc": 3, "abril": 4, "maig": 5, "juny": 6,
    "juliol": 7, "agost": 8, "setembre": 9, "octubre": 10, "novembre": 11, "desembre": 12,
    "enero": 1, "febrero": 2, "marzo": 3, "mayo": 5, "junio": 6, "julio": 7,
    "agosto": 8, "septiembre": 9, "setiembre": 9, "noviembre": 11, "diciembre": 12,
    "january": 1, "february": 2, "march": 3, "april": 4, "may": 5, "june": 6,
    "july": 7, "august": 8, "september": 9, "october": 10, "november": 11, "december": 12,
    "jan": 1, "feb": 2, "apr": 4, "jun": 6, "jul": 7, "aug": 8, "sep": 9, "sept": 9,
    "oct": 10, "nov": 11, "dec": 12,
}
MONTH_NAMES_EN = [
    "January", "February", "March", "April", "May", "June", "July", "August",
    "September", "October", "November", "December",
]
NUMBER_WORDS = {
    "un": 1, "una": 1, "dos": 2, "dues": 2, "tres": 3, "quatre": 4, "cinc": 5, "sis": 6,
    "set": 7, "vuit": 8, "nou": 9, "deu": 10,
    "cuatro": 4, "cinco": 5, "seis": 6, "siete": 7, "ocho": 8, "nueve": 9, "diez": 10,
    "a": 1, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7,
    "eight": 8, "nine": 9, "ten": 10,
    "quinze": 15, "quince": 15, "fifteen": 15,
}
NUM = r"(\d{1,3}|" + "|".join(sorted(NUMBER_WORDS, key=len, reverse=True)) + r")"
MONTH = "(" + "|".join(sorted(MONTHS, key=len, reverse=True)) + ")"
# Written month first only in English. "may" is also an ordinary word, so as a
# month it has to look like one: "May 12" with its capital, "12th of May".
ENGLISH_MONTH = "(" + "|".join(sorted(
    (name for name in MONTHS if name in {
        "january", "february", "march", "april", "may", "june", "july", "august",
        "september", "october", "november", "december", "jan", "feb", "apr", "jun",
        "jul", "aug", "sep", "sept", "oct", "nov", "dec"}),
    key=len, reverse=True)) + ")"
ALL_WEEKDAYS = {name: index for names in WEEKDAYS.values() for index, name in enumerate(names)}
WEEKDAY = "(" + "|".join(sorted(ALL_WEEKDAYS, key=len, reverse=True)) + ")"

# Tried in this order; a later pattern never takes words an earlier one took,
# so "abans d'ahir" is not also read as "ahir".
PATTERNS = [
    ("iso", re.compile(r"(?<![\d-])(\d{4})-(\d{1,2})-(\d{1,2})(?![\d-])")),
    ("numeric_year", re.compile(r"(?<![\d/.-])(\d{1,2})([/.-])(\d{1,2})\2(\d{4}|\d{2})(?![\d/.-])")),
    ("day_month", re.compile(
        r"\b(\d{1,2})(st|nd|rd|th)?\s*(de\s+|d'\s*|of\s+)?" + MONTH
        + r"\b(?:\s*(?:de\s+|del\s+|,\s*)?(\d{4})\b)?")),
    ("month_day", re.compile(
        r"\b" + ENGLISH_MONTH + r"\s+(\d{1,2})(?:st|nd|rd|th)?\b(?:\s*,?\s*(\d{4})\b)?")),
    ("ago", re.compile(r"\b(?:fa|hace)\s+" + NUM + r"\s+(dia|dies|dias|setmana|setmanes|semana|semanas)\b")),
    ("ago", re.compile(r"\b" + NUM + r"\s+(day|days|week|weeks)\s+ago\b")),
    ("couple", re.compile(
        r"\b(?:fa\s+un\s+parell\s+de\s+dies|hace\s+un\s+par\s+de\s+dias|a\s+couple\s+of\s+days\s+ago)\b")),
    ("offset_2", re.compile(
        r"\b(?:abans[\s-]*d'?\s*ahir|despus[\s-]*ahir|anteayer|antes\s+de\s+ayer|antier"
        r"|(?:the\s+)?day\s+before\s+yesterday)\b")),
    # Two figures and a slash are a date only where a date is expected: at the
    # start, or after a word that announces one. "Tank 3/4 full" is not April.
    ("numeric", re.compile(
        r"(?:^\s*|\b(?:el|dia|del|al|on|the|day|date|data|fecha)\s+)(\d{1,2})/(\d{1,2})(?![\d/])"
        r"(?!\s*(?:ha|kg|g|l|ml|cc|parts?|full|ple|plena|lleno|llena|de|del|d'|of)\b)")),
    ("offset_1", re.compile(r"\b(?:ahir|ayer|yesterday|anoche|last\s+night)\b")),
    ("offset_0", re.compile(
        r"\b(?:avui|hoy|today|aquest\s+mati|esta\s+manana|this\s+morning|aquesta\s+tarda"
        r"|esta\s+tarde|this\s+afternoon|this\s+evening|ara\s+mateix|ahora\s+mismo|just\s+now)\b")),
    ("weekday", re.compile(r"\b" + WEEKDAY + r"\b")),
]
LAST_BEFORE = re.compile(r"(?:last|pasado|passat)\s+$")
LAST_AFTER = re.compile(r"^\s+(?:passat|pasado)\b")
NEXT_BEFORE = re.compile(r"(?:next|proximo|proper|vinent)\s+$")
NEXT_AFTER = re.compile(r"^\s+(?:que\s+ve|vinent|que\s+viene|proximo|proper)\b")
# A clock time has to look like one. "1:50" is also a dilution.
CLOCK = [
    re.compile(
        r"\b(?:a\s+les|a\s+las|a\s+la|at|cap\s+a\s+les|sobre\s+las|hacia\s+las|around)\s+"
        r"([01]?\d|2[0-3])(?:[:.h]([0-5]\d))?\s*(h|hores|horas|hora|o'clock|am|pm)?(?![\w:])"),
    re.compile(r"(?<![\w.,/:])([01]?\d|2[0-3])h([0-5]\d)(?!\w)()"),
    re.compile(r"(?<![\w.,/:])([01]?\d|2[0-3]):([0-5]\d)\s*(h|hores|horas|am|pm)(?!\w)"),
]

COPY = {
    "ca": {
        "label": "Dia",
        "today": "avui, ",
        "said": " (heu dit «{phrase}»)",
        "assumed": " No heu dit cap dia; si va ser un altre, digueu-lo.",
        "ambiguous": "Heu anomenat més d'un dia ({days}). Quin dia va ser?",
        "future": "El dia {days} encara no ha arribat. Quin dia va ser?",
        "at": " a les {clock}",
    },
    "es": {
        "label": "Día",
        "today": "hoy, ",
        "said": " (ha dicho «{phrase}»)",
        "assumed": " No ha dicho ningún día; si fue otro, dígalo.",
        "ambiguous": "Ha nombrado más de un día ({days}). ¿Qué día fue?",
        "future": "El día {days} aún no ha llegado. ¿Qué día fue?",
        "at": " a las {clock}",
    },
    "en": {
        "label": "Day",
        "today": "today, ",
        "said": " (you said \"{phrase}\")",
        "assumed": " You did not name a day; if it was another day, say which.",
        "ambiguous": "You named more than one day ({days}). Which day was it?",
        "future": "{days} has not come yet. Which day was it?",
        "at": " at {clock}",
    },
}
LANGUAGE_HINTS = {
    "ca": {"vaig", "avui", "ahir", "hem", "amb", "aixo", "dies", "fa", "els", "les", "aquest",
           "aquesta", "mati", "tarda", "abans", "cap", "vist", "aplicat", "tractat", "passat",
           "diposit", "camp", "vinya", "celler", "taques", "simptoma", "simptomes",
           "gener", "febrer", "marc", "maig", "juny", "juliol", "agost", "setembre",
           "novembre", "desembre"} | set(WEEKDAYS["ca"]),
    "es": {"hoy", "ayer", "hace", "hemos", "con", "dias", "los", "las", "este", "esta",
           "manana", "antes", "lo", "vi", "visto", "aplicado", "tratado", "pasado", "proximo",
           "deposito", "campo", "vina", "bodega", "manchas", "sintoma", "sintomas",
           "enero", "febrero", "marzo", "mayo", "junio", "julio", "agosto", "septiembre",
           "noviembre", "diciembre"} | set(WEEKDAYS["es"]),
}


def flatten(text):
    """Lower case without accents, one character out for each character in.

    Positions in the result are positions in the original, so the words that
    matched can be quoted back exactly as the person wrote them.
    """
    out = []
    for ch in str(text or ""):
        if ch in "\u2019\u2018`\u00b4":
            out.append("'")
            continue
        base = "".join(c for c in unicodedata.normalize("NFKD", ch) if not unicodedata.combining(c))
        out.append(base.lower() if len(base) == 1 else ch.lower() if len(ch.lower()) == 1 else " ")
    return "".join(out)


def guess_language(text):
    words = set(re.findall(r"[a-z']+", flatten(text)))
    scores = {language: len(words & hints) for language, hints in LANGUAGE_HINTS.items()}
    best = max(scores, key=scores.get)
    return best if scores[best] else "en"


def _zone(timezone):
    if not timezone:
        return None
    try:
        import zoneinfo
        return zoneinfo.ZoneInfo(str(timezone))
    except Exception as exc:
        raise ValueError(f"unknown timezone: {timezone}") from exc


def reference_moment(now=None, timezone=None):
    """The moment the words were said, in the person's own time zone.

    Without a named zone the device's local time is used, which follows `TZ`.
    """
    zone = _zone(timezone)
    if now:
        raw = str(now).strip().replace("Z", "+00:00")
        moment = dt.datetime.fromisoformat(raw) if len(raw) > 10 else dt.datetime.combine(
            dt.date.fromisoformat(raw), dt.time(12, 0))
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=zone) if zone else moment.astimezone()
        elif zone:
            moment = moment.astimezone(zone)
        return moment
    return dt.datetime.now(zone) if zone else dt.datetime.now().astimezone()


def _number(word):
    return int(word) if word.isdigit() else NUMBER_WORDS.get(word)


def _nearest_past(today, month, day, year=None):
    """The date meant when the year is not said: the latest one not after today.

    A date a few weeks ahead is kept as it is. It is a plan or a slip, and
    the person is asked, where last year's date would be a silent guess.
    """
    if year is not None:
        try:
            return dt.date(year, month, day)
        except ValueError:
            return None
    try:
        ahead = dt.date(today.year, month, day)
        if 0 < (ahead - today).days <= 60:
            return ahead
    except ValueError:
        pass
    for back in range(0, 5):
        try:
            candidate = dt.date(today.year - back, month, day)
        except ValueError:
            continue
        if candidate <= today:
            return candidate
    return None


def _year(raw):
    if raw is None:
        return None
    value = int(raw)
    return value + 2000 if value < 100 else value


def find_days(text, today):
    """Every day the words name, in the order they appear."""
    flat = flatten(text)
    taken = []
    found = []

    def free(start, end):
        return all(end <= a or start >= b for a, b in taken)

    for kind, pattern in PATTERNS:
        for match in pattern.finditer(flat):
            start, end = match.span()
            if not free(start, end):
                continue
            day = None
            if kind == "iso":
                day = _nearest_past(today, int(match.group(2)), int(match.group(3)), int(match.group(1)))
            elif kind == "numeric_year":
                day = _nearest_past(today, int(match.group(3)), int(match.group(1)), _year(match.group(4)))
            elif kind == "day_month":
                if match.group(4) == "may" and not (match.group(2) or match.group(3) or match.group(5)):
                    continue
                day = _nearest_past(today, MONTHS[match.group(4)], int(match.group(1)), _year(match.group(5)))
            elif kind == "month_day":
                if match.group(1) == "may" and str(text)[start] != "M":
                    continue
                day = _nearest_past(today, MONTHS[match.group(1)], int(match.group(2)), _year(match.group(3)))
            elif kind == "numeric":
                start = match.start(1)
                day = _nearest_past(today, int(match.group(2)), int(match.group(1)))
            elif kind == "ago":
                count = _number(match.group(1))
                if count is not None:
                    span = count * (7 if match.group(2).startswith(("setman", "seman", "week")) else 1)
                    if span <= 366:
                        day = today - dt.timedelta(days=span)
            elif kind == "couple":
                day = today - dt.timedelta(days=2)
            elif kind.startswith("offset_"):
                day = today - dt.timedelta(days=int(kind[-1]))
            elif kind == "weekday":
                before, after = flat[max(0, start - 12):start], flat[end:end + 14]
                if NEXT_BEFORE.search(before) or NEXT_AFTER.search(after):
                    taken.append((start, end))
                    continue
                said_before, said_after = LAST_BEFORE.search(before), LAST_AFTER.search(after)
                back = (today.weekday() - ALL_WEEKDAYS[match.group(1)]) % 7
                day = today - dt.timedelta(days=back or (7 if (said_before or said_after) else 0))
                if said_before:
                    start = max(0, start - 12) + said_before.start()
                if said_after:
                    end += said_after.end()
            if day is None:
                continue
            taken.append((start, end))
            found.append({"day": day, "phrase": str(text)[start:end].strip(), "at": start})
    found.sort(key=lambda item: item["at"])
    return found


def find_clock(text):
    """A clock time, when exactly one is said. Otherwise the day is all we know."""
    flat = flatten(text)
    times = []
    for pattern in CLOCK:
        for match in pattern.finditer(flat):
            minutes, unit = match.group(2), match.group(3)
            if minutes is None and not unit:
                continue  # "at 10" alone may be ten of anything
            hour = int(match.group(1))
            if unit == "pm" and hour < 12:
                hour += 12
            if unit == "am" and hour == 12:
                hour = 0
            times.append((hour, int(minutes or 0)))
    times = sorted(set(times))
    return times[0] if len(times) == 1 else None


def _given(explicit, moment):
    raw = str(explicit).strip().replace("Z", "+00:00")
    if len(raw) <= 10:
        return dt.date.fromisoformat(raw), None
    stamp = dt.datetime.fromisoformat(raw)
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=moment.tzinfo)
    stamp = stamp.astimezone(moment.tzinfo)
    return stamp.date(), stamp


def resolve(text="", now=None, timezone=None, explicit=None):
    """The day a statement is about, and where that day came from."""
    moment = reference_moment(now, timezone)
    today = moment.date()
    result = {
        "source": "assumed",
        "day": today.isoformat(),
        "observed_at": moment.isoformat(timespec="seconds"),
        "precision": "message",
        "is_message_day": True,
        "matched": [],
        "candidates": [],
        "needs_question": False,
        "message_at": moment.isoformat(timespec="seconds"),
    }
    if explicit:
        try:
            day, stamp = _given(explicit, moment)
        except ValueError:
            day, stamp = None, None
        if day is not None:
            # When the person's own words name that same day, the day is theirs.
            words = [item for item in find_days(text, today) if item["day"] == day]
            result.update({
                "source": "stated" if words else "given",
                "day": day.isoformat(),
                "observed_at": stamp.isoformat(timespec="seconds") if stamp else day.isoformat(),
                "precision": "minute" if stamp else "day",
                "is_message_day": day == today,
                "matched": [item["phrase"] for item in words],
            })
            return result

    found = find_days(text, today)
    days = sorted({item["day"] for item in found})
    future_days = [item for item in found if item["day"] > today]
    result["matched"] = [item["phrase"] for item in found]
    result["candidates"] = [
        {"day": item["day"].isoformat(), "phrase": item["phrase"], "future": item["day"] > today}
        for item in found
    ]
    if len(days) == 1 and not future_days:
        day = days[0]
        clock = find_clock(text)
        observed = day.isoformat()
        precision = "day"
        if clock:
            stamp = dt.datetime.combine(day, dt.time(*clock), tzinfo=moment.tzinfo)
            if stamp <= moment:
                observed, precision = stamp.isoformat(timespec="seconds"), "minute"
        result.update({
            "source": "stated",
            "day": day.isoformat(),
            "observed_at": observed,
            "precision": precision,
            "is_message_day": day == today,
        })
    elif days:
        result.update({
            "source": "ambiguous",
            "day": None,
            "observed_at": None,
            "precision": None,
            "is_message_day": False,
            "needs_question": True,
        })
    return result


def _show_day(day, language):
    weekday = WEEKDAY_NAMES[language][day.weekday()]
    if language == "en":
        return f"{weekday} {day.day} {MONTH_NAMES_EN[day.month - 1]} {day.year}"
    return f"{weekday} {day.day:02d}/{day.month:02d}/{day.year}"


def line(result, language="en"):
    """One sentence for the person, to read before anything is saved."""
    language = language if language in COPY else "en"
    copy = COPY[language]
    if result.get("source") == "ambiguous":
        candidates = result.get("candidates") or []
        only_future = bool(candidates) and all(item.get("future") for item in candidates)
        shown = "; ".join(
            f"«{item['phrase']}» = {_show_day(dt.date.fromisoformat(item['day']), language)}"
            for item in candidates
        )
        return copy["future" if only_future else "ambiguous"].format(days=shown)
    day = dt.date.fromisoformat(result["day"])
    text = f"{copy['label']}: {copy['today'] if result.get('is_message_day') else ''}{_show_day(day, language)}"
    if result.get("source") != "assumed" and result.get("precision") == "minute":
        text += copy["at"].format(clock=str(result["observed_at"])[11:16])
    if result.get("source") == "stated" and result.get("matched"):
        text += copy["said"].format(phrase=result["matched"][0])
    text += "."
    if result.get("source") == "assumed":
        text += copy["assumed"]
    return text


def env(name, default=""):
    return os.environ.get(f"SKILL_{name}", os.environ.get(name, default)).strip()


def main():
    text = env("TEXT") or env("RAW_TEXT") or env("MESSAGE")
    try:
        result = resolve(text, env("NOW") or None, env("TIMEZONE") or None, env("OBSERVED_AT") or None)
    except ValueError as exc:
        print(json.dumps({"status": "error", "message": str(exc)}, ensure_ascii=False))
        sys.exit(1)
    language = env("LANGUAGE") or guess_language(text)
    result["language"] = language if language in COPY else "en"
    result["line"] = line(result, result["language"])
    print(json.dumps({"status": "success", "result": result}, ensure_ascii=False))


if __name__ == "__main__":
    main()
