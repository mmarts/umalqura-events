"""Persistent events and scheduled reminders for the Umm al-Qura date card."""
import asyncio
from copy import deepcopy
from datetime import datetime, timedelta
import logging
from uuid import uuid4
import voluptuous as vol
from homeassistant.components import websocket_api
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.event import async_track_point_in_utc_time, async_track_time_interval
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util
from .model import last_cycle, action_list, dispatch_calls, due_at, expires_at, month_date, next_date, validate_event, visible, user_profiles

DOMAIN = "umalqura_events"
_LOGGER = logging.getLogger(__name__)
ACTION = vol.Schema({vol.Required("service"): cv.string, vol.Optional("data", default={}): dict})


def _one_target(profile):
    """One destination uses `service`; several devices at once use an `actions` list."""
    if ("service" in profile) == ("actions" in profile):
        raise vol.Invalid("reminder profile needs exactly one of service or actions")
    return profile


PROFILE = vol.All(vol.Schema({vol.Required("label"): cv.string,
    vol.Optional("users", default=[]): vol.Any("*", [cv.string]),
    vol.Optional("kind", default="phone_message"): vol.In(["phone_message", "phone_ring", "phone_speech", "alexa", "telegram", "email", "script", "whatsapp", "tv"]),
    vol.Optional("data", default={}): dict,
    vol.Optional("service"): cv.string,
    vol.Optional("actions"): vol.All(cv.ensure_list, [ACTION])}, extra=vol.ALLOW_EXTRA), _one_target)
APPOINTMANT = "umalqura_appointmant"
CONFIG_SCHEMA = vol.Schema({DOMAIN: vol.Schema({vol.Optional(APPOINTMANT, default={}): {cv.slug: PROFILE}})}, extra=vol.ALLOW_EXTRA)


def configured_profiles(settings):
    """Load only appointment notification destinations from the native YAML include."""
    if "profiles" in settings:
        raise ValueError(f"Rename 'profiles:' to '{APPOINTMANT}:' in configuration.yaml")
    return settings.get(APPOINTMANT, {})


async def async_setup(hass, config):
    profiles = configured_profiles(config[DOMAIN])
    for key, profile in profiles.items():
        try:
            action_list(profile)  # check destinations once, at start-up, not at reminder time
        except ValueError as err:
            raise ValueError(f"Reminder profile {key}: {err}") from err
    manager = Manager(hass, profiles)
    await manager.load()
    hass.data[DOMAIN] = manager
    # Recovery sweep also covers missed/early timer callbacks and clock changes.
    manager.cleanup_cancel = async_track_time_interval(hass, manager.cleanup, timedelta(seconds=30))
    websocket_api.async_register_command(hass, ws_list)
    websocket_api.async_register_command(hass, ws_save)
    websocket_api.async_register_command(hass, ws_delete)
    return True


class Manager:
    def __init__(self, hass, profiles):
        self.hass, self.profiles = hass, profiles
        self.store = Store(hass, 1, DOMAIN)
        self.events, self.cancel, self.expiry_cancel = {}, {}, {}
        self.lock = asyncio.Lock()

    async def load(self):
        saved = await self.store.async_load() or {"events": {}}
        # Retired Special records must never become ordinary reminders or schedule ON/OFF.
        # Persist their removal before arming any remaining appointment callbacks.
        self.events = {key: event for key, event in saved.get("events", {}).items()
                       if not event.get("device_timer") and not event.get("category")}
        await self.persist()
        for event in list(self.events.values()):
            if expires_at(event) <= dt_util.utcnow():
                if not event.get("recur") or last_cycle(event) or not self.advance(event):
                    del self.events[event["id"]]
                    continue
            if event["status"] == "sending":
                event["status"] = "unknown"  # delivery interrupted; do not send twice
            self.schedule(event)
        await self.persist()

    async def persist(self):
        await self.store.async_save({"events": self.events})

    async def cleanup(self, _now=None):
        for event in list(self.events.values()):
            if expires_at(event) <= dt_util.utcnow():
                await self.expire(event["id"], event["revision"])
            elif event["status"] == "pending" and event["profile"] and due_at(event) <= dt_util.utcnow():
                self.schedule(event)

    async def deliver_safely(self, event_id, revision):
        """Timer/sweep failures are logged; pending pre-dispatch failures recover next sweep."""
        try:
            await self.deliver(event_id, revision)
        except Exception:
            _LOGGER.exception("Unable to persist reminder delivery for %s", event_id)

    def schedule(self, event):
        old = self.cancel.pop(event["id"], None)
        if old:
            old()
        old_expiry = self.expiry_cancel.pop(event["id"], None)
        if old_expiry:
            old_expiry()
        async def expire(_now):
            await self.expire(event["id"], event["revision"])
        self.expiry_cancel[event["id"]] = async_track_point_in_utc_time(self.hass, expire, expires_at(event))
        if not event["profile"] or event["status"] != "pending":
            return
        due = due_at(event)
        if due >= expires_at(event):
            return  # expiration wins; never deliver a reminder for a removed event
        if due <= dt_util.utcnow():
            self.hass.async_create_task(self.deliver_safely(event["id"], event["revision"]))
        else:
            async def fire(_now):
                await self.deliver_safely(event["id"], event["revision"])
            self.cancel[event["id"]] = async_track_point_in_utc_time(self.hass, fire, due)

    def advance(self, event):
        """Move a recurring event to its next future occurrence instead of deleting it."""
        step = event.get("occurrence", 0)
        cycles = event.get("cycles", 0)
        while expires_at(event) <= dt_util.utcnow():
            step += 1
            cycles += 1
            if event.get("occurrences", 0) and cycles >= event["occurrences"]:
                return False  # limited countdown finished while Home Assistant was offline
            if event["recur"] == "monthly":
                event["date"] = month_date(event.get("anchor", event["date"]), step)
            else:
                event["date"] = next_date(event["date"], event["recur"])
                # Daily "Except" days (0=Sunday) are skipped; no reminder fires on them.
                skip = event.get("except_days") or []
                while event["recur"] == "daily" and len(skip) < 7 and (datetime.strptime(event["date"], "%Y-%m-%d").weekday() + 1) % 7 in skip:
                    event["date"] = next_date(event["date"], "daily")
            hour, minute = map(int, event["time"].split(":"))
            y, m, d = map(int, event["date"].split("-"))
            local = datetime(y, m, d, hour, minute, tzinfo=getattr(dt_util, "get_default_time_zone", lambda: dt_util.DEFAULT_TIME_ZONE)())
            event["start"] = dt_util.as_utc(local).isoformat()
        event.update(occurrence=step, cycles=cycles, delivered=0, revision=str(uuid4()),
                     status="pending" if event["profile"] else "none")
        return True

    async def expire(self, event_id, revision):
        async with self.lock:
            event = self.events.get(event_id)
            if not event or event["revision"] != revision:
                return
            if expires_at(event) > dt_util.utcnow():
                self.schedule(event)  # timer fired early; do not lose expiry
                return
            backup = dict(event)
            if event.get("recur") and not last_cycle(event) and self.advance(event):
                try:
                    await self.persist()
                except Exception:
                    self.events[event_id] = backup
                    raise
                self.schedule(event)
                return
            del self.events[event_id]
            try:
                await self.persist()
            except Exception:
                self.events[event_id] = backup
                raise
            for timers in (self.cancel, self.expiry_cancel):
                cancel = timers.pop(event_id, None)
                if cancel:
                    cancel()

    async def deliver(self, event_id, revision):
        async with self.lock:
            event = self.events.get(event_id)
            if not event or event["revision"] != revision or event["status"] != "pending":
                return
            if expires_at(event) <= dt_util.utcnow():
                return
            if dt_util.utcnow() < due_at(event):
                self.schedule(event)
                return
            if dt_util.utcnow() - due_at(event) > timedelta(minutes=15):
                event["status"] = "missed"
                try:
                    await self.persist()
                except Exception:
                    event["status"] = "pending"
                    raise
                return
            targets = event.get("profiles") or ([event["profile"]] if event["profile"] else [])
            event["status"] = "sending"  # persisted before dispatch to avoid repeats on restart
            try:
                await self.persist()
            except Exception:
                event["status"] = "pending"  # no service call has started; safe for the sweep to recover
                raise
            snapshot = deepcopy(event)
        # Device actions must not hold the global appointment lock.
        failed = False
        try:
            allowed = user_profiles(self.profiles, snapshot["owner"])
            if not targets:
                raise ValueError("Reminder has no destinations")
            today = dt_util.as_local(dt_util.utcnow()).strftime("%Y-%m-%d")
            for key in targets:
                if key not in allowed:
                    _LOGGER.error("Reminder target %s is not assigned to the appointment owner", key)
                    failed = True
                    continue
                try:
                    calls = dispatch_calls(allowed[key], snapshot, today=today)
                except Exception:
                    _LOGGER.exception("Unable to prepare reminder destination %s for %s", key, event_id)
                    failed = True
                    continue
                for domain, service, data in calls:
                    current = self.events.get(event_id)
                    if not current or current["revision"] != revision or expires_at(current) <= dt_util.utcnow():
                        return  # deleted, edited or expired while a previous device was responding
                    if key not in user_profiles(self.profiles, snapshot["owner"]):
                        _LOGGER.error("Reminder target %s assignment revoked; skipping it", key)
                        failed = True
                        break
                    try:
                        await self.hass.services.async_call(domain, service, data, blocking=True)
                    except Exception:
                        # One failed device never blocks the others; never retry an uncertain send.
                        _LOGGER.exception("Event reminder delivery to %s failed for %s; continuing", key, event_id)
                        failed = True
        except Exception:
            _LOGGER.exception("Event reminder delivery failed for %s", event_id)
            failed = True
        async with self.lock:
            event = self.events.get(event_id)
            if not event or event["revision"] != revision or event["status"] != "sending":
                return  # never overwrite or resurrect an appointment changed during dispatch
            if failed:
                event["status"] = "error"
            else:
                event["delivered"] = event.get("delivered", 0) + 1
                event["status"] = "pending" if event["delivered"] <= event.get("repeats", 0) else "sent"
            try:
                await self.persist()
            except Exception:
                event["status"] = "unknown"  # a send may have succeeded; never auto-retry it
                raise
            self.schedule(event)

    async def save(self, raw, user):
        event = validate_event(raw, user_profiles(self.profiles, user.id))
        local = dt_util.as_local(dt_util.parse_datetime(event["start"]))
        if local.strftime("%Y-%m-%d") != event["date"] or local.strftime("%H:%M") != event["time"]:
            raise ValueError("Date/time must match Home Assistant's timezone")
        if dt_util.parse_datetime(event["start"]) <= dt_util.utcnow():
            raise ValueError("Event date and time must be in the future")
        if event["profile"] and due_at(event) <= dt_util.utcnow():
            raise ValueError("Reminder time must be in the future")
        async with self.lock:
            # Recheck after waiting for another save or reminder dispatch.
            if dt_util.parse_datetime(event["start"]) <= dt_util.utcnow():
                raise ValueError("Event date and time must be in the future")
            if event["profile"] and due_at(event) <= dt_util.utcnow():
                raise ValueError("Reminder time must be in the future")
            event_id = raw.get("id") or str(uuid4())
            old = self.events.get(event_id)
            if raw.get("id") and not old:
                raise ValueError("Event no longer exists")
            if old and not visible(old, user.id, user.is_admin):
                raise ValueError("Event is not accessible")
            # Older editors omit this field: do not silently turn a saved countdown into endless.
            if old and old.get("recur") == event["recur"] and event["recur"] and "occurrences" not in raw:
                event["occurrences"] = old.get("occurrences", 0)
            same_counter = old and old.get("recur") == event["recur"] and old.get("occurrences", 0) == event["occurrences"]
            event.update(id=event_id, owner=old["owner"] if old else user.id,
                          revision=str(uuid4()), delivered=0, anchor=event["date"], occurrence=0,
                          cycles=old.get("cycles", 0) if same_counter and event["recur"] else 0, status="pending" if event["profile"] else "none")
            backup = self.events.copy()
            self.events[event_id] = event
            try:
                await self.persist()
            except Exception:
                self.events = backup
                raise
            self.schedule(event)
            return event

    async def delete(self, event_id, user):
        async with self.lock:
            old = self.events.get(event_id)
            if not old or not visible(old, user.id, user.is_admin):
                raise ValueError("Event is not accessible")
            del self.events[event_id]
            try:
                await self.persist()
            except Exception:
                self.events[event_id] = old
                raise
            for timers in (self.cancel, self.expiry_cancel):
                cancel = timers.pop(event_id, None)
                if cancel:
                    cancel()


@websocket_api.websocket_command({vol.Required("type"): f"{DOMAIN}/list"})
@websocket_api.async_response
async def ws_list(hass, connection, msg):
    manager = hass.data[DOMAIN]
    await manager.cleanup()
    connection.send_result(msg["id"], {
        "events": [e for e in manager.events.values() if visible(e, connection.user.id, connection.user.is_admin)],
        "profiles": [{"id": key, "label": p["label"], "kind": p["kind"]} for key, p in user_profiles(manager.profiles, connection.user.id).items()],
        "timezone": hass.config.time_zone})


@websocket_api.websocket_command({vol.Required("type"): f"{DOMAIN}/save", vol.Required("event"): dict})
@websocket_api.async_response
async def ws_save(hass, connection, msg):
    try:
        result = await hass.data[DOMAIN].save(msg["event"], connection.user)
        connection.send_result(msg["id"], result)
    except ValueError as err:
        connection.send_error(msg["id"], "invalid_event", str(err))
    except Exception:
        _LOGGER.exception("Unable to save event")
        connection.send_error(msg["id"], "save_failed", "Could not save event; try again")


@websocket_api.websocket_command({vol.Required("type"): f"{DOMAIN}/delete", vol.Required("event_id"): cv.string})
@websocket_api.async_response
async def ws_delete(hass, connection, msg):
    try:
        await hass.data[DOMAIN].delete(msg["event_id"], connection.user)
        connection.send_result(msg["id"], None)
    except ValueError as err:
        connection.send_error(msg["id"], "invalid_event", str(err))
    except Exception:
        _LOGGER.exception("Unable to delete event")
        connection.send_error(msg["id"], "delete_failed", "Could not delete event; try again")
