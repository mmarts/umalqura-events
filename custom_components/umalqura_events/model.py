"""Browser-independent validation and reminder time calculations."""
from datetime import datetime, timedelta, timezone
import calendar
import re

RECUR = ("", "daily", "weekly", "monthly")


def occurrence_count(value):
    """Persist the entered limit, not the remaining counter (zero means endless)."""
    if type(value) is not int or not 0 <= value <= 9999:
        raise ValueError("Occurrence count must be between 0 and 9999")
    return value


def profile_visible(profile, user_id):
    """`users: "*"` shares a destination with every user; otherwise only listed users see it.

    Unassigned destinations are private by default; administrators have no bypass.
    """
    users = profile.get("users", [])
    if users == "*":
        return True
    return isinstance(users, list) and user_id in users


def user_profiles(profiles, user_id):
    return {key: profile for key, profile in profiles.items() if profile_visible(profile, user_id)}


def validate_event(raw, profiles):
    if raw.get("device_timer") or raw.get("category"):
        raise ValueError("Special events have been removed")
    event_id = raw.get("id")
    if event_id is not None and (not isinstance(event_id, str) or not event_id):
        raise ValueError("Invalid event identifier")
    date = raw.get("date", "")
    time = raw.get("time", "")
    if not isinstance(date, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", date):
        raise ValueError("Choose a valid date")
    if not isinstance(time, str) or not re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", time):
        raise ValueError("Time must be HH:MM (00:00–23:59)")
    datetime.fromisoformat(f"{date}T{time}")
    description = raw.get("description", "")
    if not isinstance(description, str) or not description.strip() or len(description) > 2000:
        raise ValueError("Description is required (maximum 2000 characters)")
    language = raw.get("language")
    if language is None:  # appointments saved before the card recorded its language
        language = "ar" if re.search(r"[\u0600-\u06ff]", description) else "en"
    if language not in ("ar", "en"):
        raise ValueError("Appointment language must be Arabic or English")
    selected = raw.get("profiles")
    if selected is None:  # older editors send a single profile key
        legacy = raw.get("profile", "")
        selected = [legacy] if legacy else []
    if (not isinstance(selected, list) or len(selected) > 12
            or any(not isinstance(key, str) for key in selected) or len(set(selected)) != len(selected)):
        raise ValueError("Invalid reminder selection")
    for key in selected:
        if not isinstance(key, str) or key not in profiles:
            raise ValueError("Reminder target is not configured")
    profile = selected[0] if selected else ""
    minutes = raw.get("minutes", 0)
    if type(minutes) is not int or not 0 <= minutes <= 5256000:
        raise ValueError("Invalid reminder lead time")
    delete_minutes = raw.get("delete_minutes", 5)
    # Older saved events use extra repeats; new editors send total deliveries.
    if "reminder_count" in raw:
        count = raw["reminder_count"]
    else:
        legacy_repeats = raw.get("repeats", 0)
        if type(legacy_repeats) is not int:
            raise ValueError("Invalid reminder repeat count")
        count = legacy_repeats + 1
    repeat_minutes = raw.get("repeat_minutes", 1)
    if type(delete_minutes) is not int or not 0 <= delete_minutes <= 5256000:
        raise ValueError("Invalid automatic deletion delay")
    if type(count) is not int or not 1 <= count <= 9:
        raise ValueError("Reminder count must be between 1 and 9")
    repeats = count - 1
    if type(repeat_minutes) is not int or not 1 <= repeat_minutes <= 5256000:
        raise ValueError("Repeat interval must be at least one minute")
    recur = raw.get("recur", "")
    if recur not in RECUR:
        raise ValueError("Invalid repeat option")
    occurrences = occurrence_count(raw.get("occurrences", 0))
    if not recur:
        occurrences = 0
    except_days = raw.get("except_days", []) if recur == "daily" else []
    if not isinstance(except_days, list) or any(type(d) is not int or not 0 <= d <= 6 for d in except_days):
        raise ValueError("Invalid excepted days")
    except_days = sorted(set(except_days))
    if len(except_days) == 7:
        raise ValueError("All days are excepted; nothing to save")
    start = raw.get("start", "")
    if not isinstance(start, str):
        raise ValueError("Invalid event time")
    parsed = datetime.fromisoformat(start.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        raise ValueError("Event time must include a timezone")
    return dict(date=date, time=time, description=description.strip(), language=language, profile=profile,
                profiles=selected, minutes=minutes, delete_minutes=delete_minutes, repeats=repeats,
                repeat_minutes=repeat_minutes, recur=recur, occurrences=occurrences, except_days=except_days, start=parsed.astimezone(timezone.utc).isoformat())


def due_at(event):
    return (datetime.fromisoformat(event["start"]) - timedelta(minutes=event["minutes"])
            + timedelta(minutes=event.get("delivered", 0) * event.get("repeat_minutes", 1)))


def expires_at(event):
    return datetime.fromisoformat(event["start"]) + timedelta(minutes=event.get("delete_minutes", 5))


def visible(event, user_id, admin):
    return event["owner"] == user_id


def spoken_text(event, today=None, language=None):
    """Reminder sentence shared by text and speech; the description is used unchanged."""
    description = " ".join(event.get("description", "").split())
    language = language or event.get("language")
    if language not in ("ar", "en"):
        language = "ar" if re.search(r"[\u0600-\u06ff]", description) else "en"
    date = datetime.strptime(event["date"], "%Y-%m-%d").date()
    time = event["time"]
    if not re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", time):
        raise ValueError("Invalid appointment time")
    hour = int(time[:2])
    clock = f"{(hour % 12) or 12:02d}:{time[3:]}"
    same_day = today == event["date"]
    if language == "ar":
        months = ["يناير", "فبراير", "مارس", "أبريل", "مايو", "يونيو",
                  "يوليو", "أغسطس", "سبتمبر", "أكتوبر", "نوفمبر", "ديسمبر"]
        period = "مساءً" if hour >= 12 else "صباحًا"
        when = "اليوم" if same_day else f"يوم {date.day} {months[date.month - 1]} {date.year}"
        return f"تذكير: لديك {description or 'موعد'} {when}، الساعة {clock} {period}."
    months = ["January", "February", "March", "April", "May", "June",
              "July", "August", "September", "October", "November", "December"]
    period = "PM" if hour >= 12 else "AM"
    when = "today" if same_day else f"on {months[date.month - 1]} {date.day}, {date.year}"
    return f"Reminder: you have {description or 'an appointment'} {when}, at {clock} {period}."


def placeholders(event, today=None):
    """Text and speech share appointment wording; description remains the saved original."""
    time = event.get("time", "")
    description = event["description"]
    values = {"message": description, "description": description, "title": "Umm al-Qura reminder",
              "date": event.get("date", ""), "time": time, "time12": "", "time12_ar": "",
              "speech": description, "speech_ar": description, "speech_en": description}
    try:
        values["speech"] = spoken_text(event, today=today)
        values["speech_ar"] = spoken_text(event, today=today, language="ar")
        values["speech_en"] = spoken_text(event, today=today, language="en")
        values["message"] = values["speech"]
    except (KeyError, TypeError, ValueError):
        pass  # generic rendering helpers also accept partial example events
    if re.fullmatch(r"\d{2}:\d{2}", time):
        hour, minute = int(time[:2]), time[3:]
        clock = f"{(hour % 12) or 12:02d}:{minute}"
        values["time12"] = f"{clock} {'PM' if hour >= 12 else 'AM'}"
        values["time12_ar"] = f"{clock} {'م' if hour >= 12 else 'ص'}"
    return values


def render_data(value, event, today=None, speech=False):
    if isinstance(value, dict):
        return {key: render_data(item, event, today=today, speech=speech) for key, item in value.items()}
    if isinstance(value, list):
        return [render_data(item, event, today=today, speech=speech) for item in value]
    if isinstance(value, str):
        values = placeholders(event, today=today)
        if speech:
            values["message"] = values["speech"]
        for key, item in values.items():
            value = value.replace("{" + key + "}", item)
        return value
    return value


def action_list(profile):
    """Ordered service calls a profile dispatches: one `service`, or an `actions` list for several devices."""
    items = profile.get("actions")
    if items is None:
        items = [{"service": profile.get("service"), "data": profile.get("data", {})}]
    if not isinstance(items, list) or not items:
        raise ValueError("Reminder profile needs service or a non-empty actions list")
    for item in items:
        if not isinstance(item, dict):
            raise ValueError("Each reminder action needs a service and optional data")
        service = item.get("service")
        if not isinstance(service, str) or not re.fullmatch(r"[A-Za-z0-9_]+\.[A-Za-z0-9_]+", service):
            raise ValueError("Each reminder action needs a service such as notify.mobile_app_phone")
        if not isinstance(item.get("data", {}), dict):
            raise ValueError("Reminder action data must be key/value pairs")
    return items


def dispatch_calls(profile, event, today=None):
    """Render full appointment messages without changing literals or nested device settings."""
    calls = []
    for item in action_list(profile):
        service = item["service"]
        domain, name = service.split(".", 1)
        data = item.get("data", {})
        # Phone speech and Alexa announcements both speak the full appointment sentence.
        speak = profile.get("kind") in ("phone_speech", "alexa") or service == "notify.alexa_media"
        data = render_data(data, event, today=today, speech=speak)
        if domain == "notify":
            data.setdefault("message", placeholders(event, today=today)["message"])
        calls.append((domain, name, data))
    return calls


def next_date(date, recur, step=1):
    """Next local calendar date for a recurring event (monthly clamps to month end, anchored on the original day)."""
    d = datetime.strptime(date, "%Y-%m-%d").date()
    if recur == "daily":
        return (d + timedelta(days=step)).isoformat()
    if recur == "weekly":
        return (d + timedelta(weeks=step)).isoformat()
    if recur == "monthly":
        return month_date(date, step)
    raise ValueError("Event does not repeat")


def month_date(anchor, months):
    d = datetime.strptime(anchor, "%Y-%m-%d").date()
    total = d.year * 12 + d.month - 1 + months
    year, month = divmod(total, 12)
    month += 1
    return d.replace(year=year, month=month, day=min(d.day, calendar.monthrange(year, month)[1])).isoformat()


def last_cycle(event):
    """A limited recurring event (occurrences > 0) ends after its final counted occurrence."""
    limit = event.get("occurrences", 0)
    return bool(event.get("recur")) and limit > 0 and event.get("cycles", 0) + 1 >= limit


def counter(event):
    """List counter: counts up from 1 when unlimited, counts down to 1 when limited; None for once."""
    if not event.get("recur"):
        return None
    limit, done = event.get("occurrences", 0), event.get("cycles", 0)
    return done + 1 if limit == 0 else max(1, limit - done)
