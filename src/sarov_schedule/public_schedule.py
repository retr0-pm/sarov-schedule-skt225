"""Download and validate the date-based schedule published on the university site."""

from __future__ import annotations

import hashlib
import json
import re
import shutil
import tempfile
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from .fetcher import PUBLIC_API_URL, PUBLIC_SCHEDULE_URL, FetchError, ScheduleDownloader, _commit_directory
from .profiles import SKT225, Profile
from .rules import PRACTICE_TITLE, is_practice, is_special_course, normalize_subject

PUBLIC_FORMAT = "public-api"
WEEK_COUNT = 4
MOSCOW = ZoneInfo("Europe/Moscow")
LESSON_TYPES = {"лекция", "семинар", "практика", "практическое занятие", "зачет", "экзамен", "лабораторная"}


def week_dates(monday: date) -> list[date]:
    return [monday + timedelta(days=offset) for offset in range(7)]


def publication(day: dict, expected: date, profile: Profile) -> tuple[str, str, str]:
    try:
        published = day["published_at"]
        datetime.fromisoformat(published)
        semester = day["semester"]
        name, year = semester["name"], semester["academic_year"]
        semester_id = semester["id"]
        if name not in {"Осенний семестр", "Весенний семестр"} or not re.fullmatch(r"\d{4}/\d{4}", year):
            raise ValueError("unsupported semester")
        groups, slots, lessons = (day[key] for key in ("groups", "slots", "lessons"))
        if not (day["date"] == expected.isoformat() and day["course"] == profile.course
                and all(isinstance(value, list) for value in (groups, slots, lessons)) and len(slots) == 6
                and {int(slot["number"]) for slot in slots} == set(range(1, 7))):
            raise ValueError("wrong date, course or structure")
        prefix = profile.group.split("-", 1)[0]
        if [group["name"] for group in groups if group["prefix"] == prefix] != [profile.group]:
            raise ValueError("requested group is missing or ambiguous")
    except (KeyError, TypeError, ValueError, AttributeError) as exc:
        raise FetchError(f"API не подтвердил опубликованное расписание {profile.group} за {expected}") from exc
    return published, f"{name} {year} учебного года", str(semester_id)


def text_field(record: dict, key: str) -> str:
    value = record[key]
    if not isinstance(value, str):
        raise ValueError(f"invalid {key}")
    return " ".join(value.split())


def slot_time(value: str) -> str:
    parsed = time.fromisoformat(value)
    if parsed.second or parsed.microsecond or parsed.tzinfo is not None:
        raise ValueError("unsupported slot time")
    return parsed.isoformat(timespec="minutes")


def practice_in_note(note: str) -> tuple[str, str | None] | None:
    normalized = normalize_subject(note)
    known = PRACTICE_TITLE.match(normalized)
    if not known:
        return None
    title = known[0]
    tail = normalized[known.end():].lstrip(" :–-")
    if tail not in {"", "внииэф"} or (title == "практика" and not tail):
        return None
    if title in {"нир", "научно исследовательская работа", "научно-исследовательская работа"}:
        subject = "Научно-исследовательская работа"
    else:
        subject = title.capitalize()
    return subject, "ВНИИЭФ" if tail else None


def separate_course_and_practice(event: dict, details: str, *, split: bool) -> list[dict]:
    """Use explicit alternatives, preserving the visible text of unclassified combinations."""
    segments = [part.strip() for part in details.split(";") if part.strip()]
    companion = None
    if is_special_course(event["subject"]):
        practice_notes = [(index, practice_in_note(part)) for index, part in enumerate(segments)]
        recognized = [(index, value) for index, value in practice_notes if value is not None]
        candidates = [part for part in segments if re.search(
            r"\b(?:нир|научно[- ]исследовательская (?:работа|практика)|практик[аиуе]|спецкурс)\b",
            part, flags=re.I,
        ) or (normalize_subject(part) == "внииэф" and normalize_subject(event["room"] or "") != "внииэф")]
        if split and len(recognized) == len(candidates) == 1:
            index, (subject, room) = recognized[0]
            companion = {**event, "subject": subject, "teacher": None, "room": room,
                         "lesson_type": None, "public_details": room}
            del segments[index]
        elif candidates:
            return [{**event, "unresolved_alternative": True}]
    elif is_practice(event["subject"], event["lesson_type"]) and any(
        re.search(r"\bспецкурс\b", part, flags=re.I) for part in segments
    ):
        return [{**event, "unresolved_alternative": True}]

    if companion is None:
        return [event]
    original_notes = event["public_details"] or ""
    if original_notes == "Онлайн" or original_notes.startswith("Онлайн; "):
        segments.insert(0, "Онлайн")
    return [{**event, "public_details": "; ".join(segments) or None}, companion]


def daily_lessons(day: dict, profile: Profile) -> list[dict]:
    prefix = profile.group.split("-", 1)[0]
    events: list[dict] = []
    try:
        for lesson in day["lessons"]:
            if text_field(lesson, "group") != prefix:
                continue
            slot = lesson["slot"]
            number = int(slot["number"])
            if not 1 <= number <= 6:
                raise ValueError("unsupported slot number")
            start, end = (slot_time(slot[key]) for key in ("start", "end"))
            details = text_field(lesson, "public_details")
            overrides = dict(re.findall(r"(?:^|;\s*)(начало|окончание):\s*(\d{1,2}:\d{2})\b", details.casefold()))
            if "начало" in overrides:
                start = slot_time(overrides["начало"].zfill(5))
            if "окончание" in overrides:
                end = slot_time(overrides["окончание"].zfill(5))
            if start >= end:
                raise ValueError("invalid slot interval")
            subgroups = lesson["subgroups"]
            if not isinstance(subgroups, list):
                raise ValueError("invalid subgroups")
            explicit_practice = profile == SKT225 and any(
                is_practice(text_field(entry, "title")) for entry in subgroups
            )
            for entry in subgroups or [lesson]:
                subject, teacher, room = (text_field(entry, key) for key in ("title", "teacher", "room"))
                if not subject or type(entry["online"]) is not bool:
                    raise ValueError("invalid lesson")
                kind = normalize_subject(details)
                lesson_type = "спецсеминар" if normalize_subject(subject).startswith("спецсеминар") else (
                    kind if kind in LESSON_TYPES else None
                )
                subgroup = text_field(entry, "label") if subgroups else ""
                notes = "; ".join(part for part in ("Онлайн" if entry["online"] else "", details) if part)
                if not room and kind in {"внииэф", "нир: внииэф"} and "исследовательская работа" in subject.casefold():
                    room = "ВНИИЭФ"
                event = dict(group=profile.group, date=day["date"], lesson_number=number,
                             start=start, end=end, timezone="Europe/Moscow", subject=subject,
                             teacher=teacher or None, room=room or None,
                             lesson_type=lesson_type, subgroup=subgroup or None, public_details=notes or None)
                rows = [event]
                if profile == SKT225 and not explicit_practice:
                    rows = separate_course_and_practice(event, details, split=not subgroups and not overrides)
                for row in rows:
                    if row not in events:
                        events.append(row)
    except (KeyError, TypeError, ValueError, AttributeError) as exc:
        raise FetchError(f"Не удалось проверить записи {profile.group} за {day['date']}") from exc
    return events


def read_week(path: Path, item: dict, manifest: dict, profile: Profile) -> list[dict]:
    try:
        monday = date.fromisoformat(item["week_start"])
        days = json.loads(path.read_bytes())
        if monday.weekday() or not isinstance(days, list) or len(days) != 7:
            raise ValueError("incomplete week")
        events = []
        for day, expected in zip(days, week_dates(monday)):
            if publication(day, expected, profile) != (manifest["published_at"], manifest["semester"],
                                                       manifest["semester_id"]):
                raise FetchError("Расписание изменилось во время скачивания")
            events.extend(daily_lessons(day, profile))
        return events
    except (OSError, KeyError, TypeError, ValueError, AttributeError) as exc:
        raise FetchError(f"Некорректный архив API: {path.name}") from exc


def check_manifest(manifest: dict, profile: Profile) -> None:
    try:
        files = manifest["files"]
        first = date.fromisoformat(files[0]["week_start"])
        if not (manifest["source"] == PUBLIC_SCHEDULE_URL and manifest["api_url"] == PUBLIC_API_URL
                and manifest["course"] == profile.course
                and len(files) == manifest["json_count"] == WEEK_COUNT and first.weekday() == 0):
            raise ValueError("invalid provenance or coverage")
        for index, item in enumerate(files):
            monday = first + timedelta(weeks=index)
            if not (item["week_start"] == monday.isoformat() and item["week_number"] == index + 1
                    and item["file"] == f"week-{monday}.json"
                    and item["download_status"] == "success" and item["validation_status"] == "verified"):
                raise ValueError("missing week")
    except (IndexError, KeyError, TypeError, ValueError, AttributeError) as exc:
        raise FetchError("Манифест API не покрывает четыре последовательные недели") from exc


def fetch_public_schedule(output: Path, profile: Profile, *, downloader: ScheduleDownloader | None = None,
                          today: date | None = None) -> dict:
    downloader = downloader or ScheduleDownloader()
    today = today or datetime.now(MOSCOW).date()
    first = today - timedelta(days=today.weekday())
    output = output.resolve()
    output.parent.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix=f".{output.name}.staging-", dir=output.parent))
    try:
        files: list[dict] = []
        lesson_count = 0
        manifest = dict(schema_version=1, source=PUBLIC_SCHEDULE_URL, source_format=PUBLIC_FORMAT,
                        api_url=PUBLIC_API_URL, course=profile.course, json_count=WEEK_COUNT, files=files)
        for index in range(WEEK_COUNT):
            monday = first + timedelta(weeks=index)
            days = [downloader.fetch_public_date(profile.course, day.isoformat()) for day in week_dates(monday)]
            if index == 0:
                published, semester, semester_id = publication(days[0], monday, profile)
                manifest.update(published_at=published, semester=semester, semester_id=semester_id)
            data = (json.dumps(days, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
            filename = f"week-{monday}.json"
            path = staging / filename
            path.write_bytes(data)
            item = dict(file=filename, week_start=monday.isoformat(), week_number=index + 1,
                        size_bytes=len(data), sha256=hashlib.sha256(data).hexdigest(),
                        content_type="application/json", download_status="success", validation_status="verified")
            lesson_count += len(read_week(path, item, manifest, profile))
            files.append(item)
        if not lesson_count:
            raise FetchError(f"API вернул пустое расписание {profile.group} за весь проверяемый период")
        # A publish between requests must invalidate the entire snapshot.
        final_day = downloader.fetch_public_date(profile.course, first.isoformat())
        if final_day != json.loads((staging / files[0]["file"]).read_bytes())[0]:
            raise FetchError("Расписание изменилось во время скачивания, повторите запуск")
        manifest["fetched_at"] = datetime.now(timezone.utc).isoformat()
        (staging / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        _commit_directory(staging, output)
        return manifest
    finally:
        if staging.exists():
            shutil.rmtree(staging)
