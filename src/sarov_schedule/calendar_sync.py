"""Plan changes to a group's dedicated calendar."""

from __future__ import annotations

import re
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from .profiles import SKT225, Profile
from .public_schedule import PUBLIC_FORMAT
from .rules import apply_skt225_rules, is_practice, is_special_course, normalize_subject

CALENDAR_ID = "f311eb844a8fcb81b18529a77e2ce85057a80d90d467bbe3b60b4202eb586da8@group.calendar.google.com"
MOSCOW = ZoneInfo("Europe/Moscow")
HORIZON = timedelta(days=14)
FIELDS = ("managed_by", "source_id", "series_id", "week_id", "rules_version", "source_pdf_sha256")
SERIES = re.compile(r"series-[0-9a-f]{24}")
SHA = re.compile(r"[0-9a-f]{64}")
WEEK = re.compile(r"\d{4}-\d\d-\d\d/\d{4}-\d\d-\d\d")
FORMAT_SUFFIX = re.compile(r"\s*(?:\((?:online|онлайн|семинар|лекция)\)|\b(?:online|онлайн))$")


class SyncError(RuntimeError):
    """An error with a fixed, safe-to-publish message."""


class EventConflict(ValueError):
    """A fixed diagnostic for an event that cannot be managed safely."""


def week_bounds(week: str) -> tuple[date, date]:
    if not isinstance(week, str) or not WEEK.fullmatch(week):
        raise ValueError("Invalid week")
    start, end = map(date.fromisoformat, week.split("/"))
    if not timedelta(0) <= end - start <= timedelta(days=6):
        raise ValueError("Invalid week")
    return start, end


def moment(day: str, clock: str) -> datetime:
    return datetime.fromisoformat(f"{day}T{clock}").replace(tzinfo=MOSCOW)


def interval(raw: dict) -> tuple[datetime, datetime]:
    times = tuple(datetime.fromisoformat(raw[key]["dateTime"].replace("Z", "+00:00"))
                  for key in ("start", "end"))
    if any(value.utcoffset() is None for value in times) or times[0] >= times[1]:
        raise ValueError("Invalid event interval")
    return times


def window(schedule: dict) -> tuple[datetime, datetime]:
    bounds = [week_bounds(week["week_id"]) for week in schedule["weeks"]]
    tail = timedelta(days=1) if schedule.get("source_format") == PUBLIC_FORMAT else timedelta(days=1) + HORIZON
    return (datetime.combine(min(pair[0] for pair in bounds), time.min, MOSCOW),
            datetime.combine(max(pair[1] for pair in bounds), time.min, MOSCOW)
            + tail)


def markers(raw: dict, profile: Profile = SKT225) -> dict[str, str] | None:
    values: dict[str, list[str]] = defaultdict(list)
    description = raw.get("description", "")
    if not isinstance(description, str):
        raise EventConflict("unreadable_event_description")
    for line in description.splitlines():
        key, separator, value = line.partition("=")
        if separator and key.strip() in FIELDS:
            values[key.strip()].append(value.strip())
    private = raw.get("extendedProperties", {}).get("private", {})
    owner = profile.managed_by
    if private.get("managed_by") == owner and owner not in values["managed_by"]:
        raise EventConflict("managed_description_marker_missing")
    if owner not in values["managed_by"]:
        return None
    if any(len(values[key]) != 1 for key in FIELDS):
        raise EventConflict("missing_or_duplicate_managed_marker")
    result = {key: values[key][0] for key in FIELDS}
    week_bounds(result["week_id"])
    if not (re.fullmatch(fr"{re.escape(profile.rules_version)}-[0-9a-f]{{24}}", result["source_id"])
            and SERIES.fullmatch(result["series_id"])
            and SHA.fullmatch(result["source_pdf_sha256"]) and result["rules_version"] == profile.rules_version):
        raise EventConflict("invalid_managed_marker")
    if any(key in private and private[key] != result[key] for key in FIELDS):
        raise EventConflict("conflicting_private_marker")
    return result


def payload(event: dict, profile: Profile = SKT225) -> dict:
    # Keep the six legacy markers so partially imported calendars need no migration.
    lines = [f"Группа: {profile.group}", f"Преподаватель: {event['teacher'] or 'не указан'}",
             f"Тип занятия: {event['lesson_type'] or 'не указан'}",
             f"managed_by={profile.managed_by}", f"rules_version={profile.rules_version}"]
    for key, label in (("subgroup", "Подгруппа"), ("public_details", "Примечание")):
        if event.get(key):
            lines.append(f"{label}: {event[key]}")
    lines.extend(f"{key}={event[key]}" for key in ("source_id", "series_id", "week_id"))
    # Keep the existing calendar marker name while recording either source file's hash.
    lines.append(f"source_pdf_sha256={event.get('source_sha256') or event['source_pdf_sha256']}")
    return {
        "summary": event["subject"], "location": event["room"] or "",
        "description": "\n".join(lines),
        **{key: {"dateTime": moment(event["date"], event[key]).isoformat(), "timeZone": MOSCOW.key}
           for key in ("start", "end")},
    }


def subject_at_slot(title: str) -> str:
    normalized = normalize_subject(title)
    while (shorter := FORMAT_SUFFIX.sub("", normalized)) != normalized:
        normalized = shorter
    return normalized


def human_field(raw: dict, label: str) -> str:
    prefix = f"{label}:"
    values = [line[len(prefix):].strip() for line in raw["description"].splitlines() if line.startswith(prefix)]
    if len(set(values)) > 1:
        raise EventConflict("conflicting_event_description_fields")
    return "" if not values or values[0] == "не указан" else values[0]


@dataclass(frozen=True)
class Existing:
    raw: dict
    markers: dict[str, str]
    start: datetime
    end: datetime


@dataclass(frozen=True)
class Operation:
    kind: str
    desired: dict | None = None
    previous: Existing | None = None

    def public(self) -> dict:
        # Never publish any calendar-derived text, internal event IDs, or descriptions.
        change = {"kind": self.kind}
        if self.desired:
            change.update(date=self.desired["date"], start=self.desired["start"], subject=self.desired["subject"])
        elif self.previous:
            start = self.previous.start.astimezone(MOSCOW)
            change.update(date=start.date().isoformat(), start=start.strftime("%H:%M"))
        return change


@dataclass
class Plan:
    expected: int
    managed: int = 0
    unchanged: int = 0
    operations: list[Operation] = field(default_factory=list)
    conflicts: list[str] = field(default_factory=list)
    retained_legacy: list[Operation] = field(default_factory=list)
    retained_uncertain: list[Operation] = field(default_factory=list)


def matches(old: Existing, desired: dict) -> bool:
    return (
        (old.start, old.end) == (moment(desired["date"], desired["start"]), moment(desired["date"], desired["end"]))
        and old.raw["summary"] == desired["subject"]
        and (old.raw.get("location") or "") == (desired["room"] or "")
        and all(old.markers[key] == desired[key] for key in ("source_id", "series_id", "week_id"))
        and human_field(old.raw, "Преподаватель") == (desired["teacher"] or "")
        and human_field(old.raw, "Тип занятия") == (desired["lesson_type"] or "")
        and human_field(old.raw, "Подгруппа") == (desired.get("subgroup") or "")
        and human_field(old.raw, "Примечание") == (desired.get("public_details") or "")
    )


def teacher_key(teacher: str) -> str:
    name = normalize_subject(teacher)
    abbreviated = re.fullmatch(r"([а-я])\.\s*([а-я])\.\s*([а-я-]+)", name)
    if abbreviated:
        first, middle, last = abbreviated.groups()
        return f"{last} {first}{middle}"
    full = re.fullmatch(r"([а-я-]+) ([а-я])[а-я-]+ ([а-я])[а-я-]+", name)
    if full:
        last, first, middle = full.groups()
        return f"{last} {first}{middle}"
    return name


def lesson_content_key(subject: str, teacher: str, room: str, kind: str, subgroup: str, notes: str) -> tuple:
    title = subject_at_slot(subject)
    title = re.sub(r"^спецкурс\s*[:–-]?\s+", "", title)
    if not kind:
        old_kind = re.search(r"\((семинар|лекция|практика|зач[её]т|экзамен)\)\s*$", subject, re.I)
        kind = old_kind[1] if old_kind else ""
    kind = normalize_subject(kind)
    teachers = []
    online = set()
    for name in teacher.split(","):
        plain = re.sub(r"\s*\((?:онлайн|online)\)\s*$", "", name, flags=re.I)
        if plain.strip():
            key = teacher_key(plain)
            teachers.append(key)
            if plain != name:
                online.add(key)
    notes_key = normalize_subject(notes)
    if notes_key.startswith("онлайн:"):
        online_teachers = {teacher_key(name) for name in notes_key.removeprefix("онлайн:").split(",")}
        if online_teachers <= set(teachers):
            online.update(online_teachers)
            notes_key = ""
    if notes_key == kind:
        notes_key = ""
    room_key = re.sub(r"^аудитория\s+", "", normalize_subject(room))
    return title, tuple(sorted(teachers)), room_key, kind, subgroup, tuple(sorted(online)), notes_key


def keep_matching_legacy_events(plan: Plan, missing: dict[str, dict], stale: dict[str, Existing]) -> None:
    """Keep a unique PDF event when the API describes the same lesson in another format."""
    existing_by_content = defaultdict(list)
    desired_by_content = defaultdict(list)
    for key, old in stale.items():
        if week_bounds(old.markers["week_id"])[1].weekday() == 6:
            continue
        content = lesson_content_key(
            old.raw["summary"], human_field(old.raw, "Преподаватель"), old.raw.get("location") or "",
            human_field(old.raw, "Тип занятия"), human_field(old.raw, "Подгруппа"),
            human_field(old.raw, "Примечание"),
        )
        existing_by_content[old.start, old.end, content].append(key)
    for key, event in missing.items():
        content = lesson_content_key(event["subject"], event["teacher"] or "", event["room"] or "",
                                     event["lesson_type"] or "", event.get("subgroup") or "",
                                     event.get("public_details") or "")
        slot = (moment(event["date"], event["start"]), moment(event["date"], event["end"]))
        desired_by_content[slot + (content,)].append(key)
    for slot, expected in desired_by_content.items():
        previous = existing_by_content[slot]
        if len(expected) == len(previous) == 1:
            del missing[expected[0]]
            del stale[previous[0]]
            plan.unchanged += 1


def has_external_attendance(raw: dict, calendar_id: str) -> bool:
    attendees = raw.get("attendees", [])
    if raw.get("attendeesOmitted"):
        return True
    if not attendees:
        return False
    if not isinstance(attendees, list) or len(attendees) != 1 or not isinstance(attendees[0], dict):
        return True
    attendee = attendees[0]
    creator = (raw.get("creator") or {}).get("email")
    organizer = (raw.get("organizer") or {}).get("email")
    return not (
        organizer == calendar_id and creator and attendee.get("email") == creator
        and not attendee.get("resource") and not attendee.get("additionalGuests")
    )


def parse_existing(raw: dict, profile: Profile = SKT225, calendar_id: str = CALENDAR_ID) -> Existing | None:
    meta = markers(raw, profile)
    if meta is None:
        return None
    try:
        start, end = interval(raw)
    except (KeyError, ValueError, TypeError, AttributeError):
        raise EventConflict("invalid_managed_event_interval") from None
    first, last = week_bounds(meta["week_id"])
    if not first <= start.astimezone(MOSCOW).date() <= last:
        raise EventConflict("managed_event_outside_marked_week")
    if raw.get("status") != "confirmed":
        raise EventConflict("managed_event_not_confirmed")
    if raw.get("recurrence") or raw.get("recurringEventId") or raw.get("locked"):
        raise EventConflict("managed_event_recurring_or_locked")
    if has_external_attendance(raw, calendar_id) or raw.get("conferenceData") or raw.get("hangoutLink"):
        raise EventConflict("managed_event_has_guests_or_conference")
    if not raw.get("id") or not raw.get("etag") or not isinstance(raw.get("summary"), str):
        raise EventConflict("managed_event_missing_identity_or_etag")
    # Single events identify their times by RFC3339 instants. Older connector
    # writes can carry an equivalent timezone alias or serialize in UTC.
    human_field(raw, "Преподаватель")
    human_field(raw, "Тип занятия")
    human_field(raw, "Подгруппа")
    human_field(raw, "Примечание")
    return Existing(raw, meta, start, end)


def build_plan(
    schedule: dict, calendar: list[dict], now: datetime, *,
    profile: Profile = SKT225, calendar_id: str = CALENDAR_ID,
) -> Plan:
    if now.utcoffset() is None:
        raise ValueError("A timezone-aware cutoff is required")
    future = {e["source_id"]: e for e in schedule["events"] if moment(e["date"], e["start"]) >= now}
    all_desired = {e["source_id"]: e for e in schedule["events"]}
    safe_weeks = {w["week_id"] for w in schedule["weeks"]
                  if w["status"] == "verified" and w["safe_for_deletions"] is True}
    public_ranges = [week_bounds(week) for week in safe_weeks] if schedule.get("source_format") == PUBLIC_FORMAT else None
    plan = Plan(expected=len(future))
    existing: dict[str, Existing] = {}
    seen_ids: set[str] = set()
    for raw in calendar:
        try:
            old = parse_existing(raw, profile, calendar_id)
        except EventConflict as exc:
            plan.conflicts.append(str(exc))
            continue
        except (KeyError, TypeError, ValueError, AttributeError):
            plan.conflicts.append("malformed_managed_event")
            continue
        if old is None:
            continue
        if public_ranges is not None:
            day = old.start.astimezone(MOSCOW).date()
            if not any(start <= day <= end for start, end in public_ranges):
                continue
        if old.start >= now:
            plan.managed += 1
        key = old.markers["source_id"]
        if key in existing or old.raw["id"] in seen_ids:
            plan.conflicts.append("duplicate_calendar_identity")
        existing[key] = old
        seen_ids.add(old.raw["id"])

    missing = {}
    for key, desired in future.items():
        old = existing.get(key)
        if old is None:
            missing[key] = desired
        elif old.start < now:
            plan.conflicts.append("source_id_already_used_by_started_event")
        elif old.markers["series_id"] != desired["series_id"]:
            plan.conflicts.append("source_id_series_mismatch")
        elif matches(old, desired):
            plan.unchanged += 1
        else:
            plan.operations.append(Operation("update", desired, old))

    stale = {}
    for key, old in existing.items():
        if old.start < now or key in future:
            continue
        if key in all_desired or (public_ranges is None and old.markers["week_id"] not in safe_weeks):
            plan.conflicts.append("managed_event_outside_verified_scope")
        else:
            stale[key] = old

    migration = profile == SKT225 and public_ranges is not None
    if migration:
        keep_matching_legacy_events(plan, missing, stale)
        match_changes(plan, missing, stale, exact_only=True)
    match_changes(plan, missing, stale)
    if migration:
        replace_exact_slots(plan, missing, stale, future, safe_weeks, skt225_alternatives_only=True)
        uncertain_slots = [(moment(event["date"], event["start"]), moment(event["date"], event["end"]))
                           for event in future.values() if event.get("unresolved_alternative")]
        for key, old in sorted(stale.items()):
            if any(start < old.end and old.start < end for start, end in uncertain_slots):
                plan.retained_uncertain.append(Operation("retain", previous=stale.pop(key)))
            elif week_bounds(old.markers["week_id"])[1].weekday() != 6:
                plan.retained_legacy.append(Operation("retain", previous=stale.pop(key)))
    replace_exact_slots(plan, missing, stale, future, safe_weeks)
    plan.operations.extend(Operation("create", desired) for desired in missing.values())
    plan.operations.extend(Operation("delete", previous=old) for old in stale.values())
    for retained in plan.retained_legacy:
        old = retained.previous
        if any(old.start < moment(e["date"], e["end"]) and moment(e["date"], e["start"]) < old.end
               for e in future.values()):
            plan.conflicts.append("retained_legacy_event_overlaps_schedule")
            break
    plan.operations.sort(key=lambda op: (
        {"update": 0, "create": 1, "delete": 2}[op.kind],
        op.desired["source_id"] if op.desired else op.previous.markers["source_id"],
    ))
    return plan


def match_changes(plan: Plan, missing: dict[str, dict], stale: dict[str, Existing], *, exact_only: bool = False) -> None:
    by_series: dict[str, list[tuple[str, Existing]]] = defaultdict(list)
    by_slot: dict[tuple, list[tuple[str, Existing]]] = defaultdict(list)
    for key, old in stale.items():
        by_series[old.markers["series_id"]].append((key, old))
        by_slot[subject_at_slot(old.raw["summary"]), old.start, old.end].append((key, old))

    candidates = {}
    for key, desired in missing.items():
        start, end = (moment(desired["date"], desired["start"]), moment(desired["date"], desired["end"]))
        title = normalize_subject(desired["subject"])
        same_slot = by_slot[subject_at_slot(desired["subject"]), start, end]
        nearby = [] if exact_only else [
            (ident, old) for ident, old in by_series[desired["series_id"]]
            if abs(start - old.start) <= HORIZON and normalize_subject(old.raw["summary"]) == title
        ]
        candidates[key] = dict(nearby + same_slot)

    degrees = Counter(ident for pairs in candidates.values() for ident in pairs)
    for key, pairs in candidates.items():
        if len(pairs) != 1 or any(degrees[ident] != 1 for ident in pairs):
            continue
        ident, old = next(iter(pairs.items()))
        plan.operations.append(Operation("update", missing.pop(key), old))
        del stale[ident]


def replace_exact_slots(
    plan: Plan, missing: dict[str, dict], stale: dict[str, Existing],
    future: dict[str, dict], safe_weeks: set[str], *, skt225_alternatives_only: bool = False,
) -> None:
    """Use the verified schedule for a one-to-one replacement at the same time."""
    slots = {key: (moment(event["date"], event["start"]), moment(event["date"], event["end"]))
             for key, event in future.items()}
    desired_counts = Counter(slots.values())
    stale_slots: dict[tuple[str, datetime, datetime], list[str]] = defaultdict(list)
    for ident, old in stale.items():
        stale_slots[old.start, old.end].append(ident)

    for key in list(missing):
        slot = slots[key]
        candidates = stale_slots.get(slot, [])
        if desired_counts[slot] != 1 or len(candidates) != 1 or future[key]["week_id"] not in safe_weeks:
            continue
        if skt225_alternatives_only:
            desired, old = missing[key], stale[candidates[0]]
            old_subject = old.raw["summary"]
            old_type = human_field(old.raw, "Тип занятия")
            old_practice = is_practice(old_subject, old_type)
            old_course = is_special_course(old_subject)
            if not (
                (desired.get("unresolved_alternative") and (old_practice or old_course))
                or (is_special_course(desired["subject"]) and old_practice)
                or (is_practice(desired["subject"], desired["lesson_type"]) and old_course
                    and not apply_skt225_rules(old_subject, old_type).include)
            ):
                continue
        old = stale.pop(candidates[0])
        plan.operations.append(Operation("update", missing.pop(key), old))
