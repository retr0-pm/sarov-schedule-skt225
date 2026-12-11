import json
import tempfile
import unittest
from datetime import date, datetime, timezone
from pathlib import Path

from sarov_schedule.calendar_api import event_id
from sarov_schedule.calendar_cli import load_schedule, reconcile
from sarov_schedule.calendar_sync import SyncError, build_plan, payload
from sarov_schedule.fetcher import FetchError
from sarov_schedule.profiles import SKT225, VM126
from sarov_schedule.public_schedule import fetch_public_schedule
from sarov_schedule.recognizer import write_schedule
from sarov_schedule.rules import apply_skt225_rules
from test_calendar_actions import FakeCalendar, report

TODAY = date(2026, 12, 11)
SCHEMA = Path(__file__).parents[1] / "schema" / "schedule.schema.json"


def lesson(title, *, group="ВМ", teacher="", details="", subgroups=None):
    return dict(group=group, groups=[group], title=title, teacher=teacher, room="Б202",
                slot={"number": "2", "start": "10:45:00", "end": "12:20:00"},
                public_details=details, online=False, subgroups=subgroups or [])


class ScheduleSource:
    def __init__(self, lessons=(), inconsistent_date=None):
        self.lessons = lessons
        self.inconsistent_date = inconsistent_date

    def fetch_public_date(self, course, day):
        group, prefix = (VM126.group, "ВМ") if course == 1 else (SKT225.group, "СКТ")
        return dict(date=day, course=course,
                    published_at="2026-12-10 19:25:25" if day != self.inconsistent_date else None,
                    semester={"id": 1, "name": "Осенний семестр", "academic_year": "2026/2027"},
                    groups=[{"name": group, "prefix": prefix}],
                    slots=[{"number": str(number)} for number in range(1, 7)],
                    lessons=list(self.lessons) if day == "2026-12-14" else [])


class PublicScheduleTests(unittest.TestCase):
    def test_api_filters_and_verified_output(self):
        entries = [lesson("Иностранный язык", teacher="Мордвинова Елена Анатольевна",
                          details="Начало: 11:15"),
                   lesson("Иностранный язык", teacher="Забродина Ирина Валерьевна"),
                   lesson("Спецсеминар Вычислительная гидродинамика (первый курс)"),
                   lesson("Спецсеминар Процессы переноса (первый курс)"),
                   lesson("Чужая группа", group="СКТ")]
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "schedule"
            fetch_public_schedule(path, VM126, downloader=ScheduleSource(entries), today=TODAY)
            write_schedule(path, profile=VM126)
            schedule = load_schedule(path, SCHEMA, VM126)
            self.assertEqual(len(schedule["weeks"]), 4)
            self.assertEqual(len(schedule["events"]), 2)
            self.assertEqual(schedule["events"][0]["start"], "11:15")
            self.assertEqual(len(schedule["exclusions"]), 2)

            schedule["events"][0]["teacher"] = "Другой преподаватель"
            (path / "schedule.json").write_text(json.dumps(schedule), encoding="utf-8")
            with self.assertRaisesRegex(SyncError, "schedule_does_not_match_public_snapshot"):
                load_schedule(path, SCHEMA, VM126)

    def test_missing_publication_never_replaces_previous_snapshot(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "schedule"
            entries = [lesson("Основы теории графов", group="СКТ")]
            fetch_public_schedule(path, SKT225, downloader=ScheduleSource(entries), today=TODAY)
            before = (path / "manifest.json").read_bytes()
            with self.assertRaises(FetchError):
                fetch_public_schedule(path, SKT225, downloader=ScheduleSource(inconsistent_date="2026-12-18"),
                                      today=TODAY)
            self.assertEqual((path / "manifest.json").read_bytes(), before)
            with self.assertRaisesRegex(FetchError, "пустое расписание"):
                fetch_public_schedule(path, SKT225, downloader=ScheduleSource(), today=TODAY)
            self.assertEqual((path / "manifest.json").read_bytes(), before)

    def test_old_calendar_ids_are_preserved_while_unrelated_changes_are_applied(self):
        entries = [lesson("Основы теории графов", group="СКТ", teacher="Селезнева Светлана Николаевна"),
                   lesson("СПЕЦКУРС Нелинейные дифференциальные уравнения", group="СКТ")]
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "schedule"
            fetch_public_schedule(path, SKT225, downloader=ScheduleSource(entries), today=TODAY)
            schedule = write_schedule(path, profile=SKT225)
            self.assertEqual(len(schedule["exclusions"]), 1)
            desired, = schedule["events"]
            old = {**desired, "source_id": "skt225-v3-" + "a" * 24, "week_id": "2026-12-14/2026-12-19",
                   "teacher": "С.Н. Селезнева", "room": "аудитория Б202"}
            cancelled = {**old, "source_id": "skt225-v3-" + "b" * 24, "date": "2026-12-15"}
            out_of_scope = {**old, "source_id": "skt225-v3-" + "c" * 24,
                            "date": "2027-01-05", "week_id": "2027-01-04/2027-01-09"}
            calendar = [{**payload(item), "id": event_id(item["source_id"]), "etag": '"test"', "status": "confirmed"}
                        for item in (old, cancelled, out_of_scope)]
            plan = build_plan(schedule, calendar, datetime(2026, 12, 11, tzinfo=timezone.utc))
            self.assertEqual(plan.conflicts, [])
            self.assertEqual(plan.unchanged, 1)
            self.assertEqual(plan.operations, [])
            self.assertEqual(plan.retained_legacy[0].previous.markers["source_id"], cancelled["source_id"])
            extra = {**desired, "source_id": "skt225-v3-" + "d" * 24, "date": "2026-12-16",
                     "subject": "Теория вероятностей", "series_id": "series-" + "e" * 24}
            with_extra = {**schedule, "events": [desired, extra]}
            fake = FakeCalendar(calendar)
            clock = lambda: datetime(2026, 12, 11, tzinfo=timezone.utc)
            preview = report()
            reconcile(fake, with_extra, "dry-run", preview, clock=clock)
            self.assertEqual(preview["planned"][0]["kind"], "create")
            self.assertEqual(preview["retained_legacy"][0]["kind"], "retain")
            self.assertEqual(fake.writes, [])
            with self.assertRaisesRegex(SyncError, "calendar_plan_changed_after_preview"):
                reconcile(fake, with_extra, "apply", report(), clock=clock,
                          approved_plan={**preview, "planned": []})
            self.assertEqual(fake.writes, [])
            result = report()
            reconcile(fake, with_extra, "apply", result, clock=clock, approved_plan=preview)
            self.assertEqual((result["status"], result["created"], result["deleted"]), ("success", 1, 0))
            repeat = report()
            reconcile(fake, with_extra, "apply", repeat, clock=clock)
            self.assertEqual((repeat["unchanged"], repeat["planned"]), (2, []))
            self.assertEqual(fake.writes, [("create", event_id(extra["source_id"]))])

            overlapping = {**extra, "date": "2026-12-15", "start": "11:00"}
            plan = build_plan({**schedule, "events": [desired, overlapping]}, calendar, clock())
            self.assertEqual(plan.conflicts, ["retained_legacy_event_overlaps_schedule"])

    def test_exact_slot_matches_take_priority_over_other_lessons_in_the_same_series(self):
        first = lesson("Научно-исследовательская работа", group="СКТ", details="ВНИИЭФ")
        second = {**first, "slot": {"number": "3", "start": "12:30:00", "end": "14:05:00"}}
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "schedule"
            fetch_public_schedule(path, SKT225, downloader=ScheduleSource([first, second]), today=TODAY)
            schedule = write_schedule(path, profile=SKT225)
            calendar = []
            for idx, desired in enumerate(schedule["events"], 1):
                previous = {**desired, "source_id": f"skt225-v3-{idx:024x}",
                            "week_id": "2026-12-14/2026-12-19", "public_details": None}
                calendar.append({**payload(previous), "id": f"legacy{idx}", "etag": '"test"', "status": "confirmed"})
            cutoff = datetime(2026, 12, 11, tzinfo=timezone.utc)
            plan = build_plan(schedule, calendar, cutoff)
            self.assertEqual((plan.conflicts, plan.retained_legacy), ([], []))
            self.assertEqual([op.kind for op in plan.operations], ["update", "update"])
            for op in plan.operations:
                self.assertEqual(op.desired["start"], op.previous.start.strftime("%H:%M"))
            fake = FakeCalendar(calendar)
            first_result, repeat = report(), report()
            reconcile(fake, schedule, "apply", first_result, clock=lambda: cutoff)
            reconcile(fake, schedule, "apply", repeat, clock=lambda: cutoff)
            self.assertEqual((first_result["updated"], repeat["unchanged"], repeat["planned"]), (2, 2, []))

    def test_skt225_uses_group_and_common_rows_with_existing_exclusions(self):
        common = lesson("Общая пара", group="СКТ")
        common["groups"] = ["ВМ", "СКТ"]
        duplicate = {**common, "group": "ВМ"}
        entries = [common, duplicate, lesson("Соседняя группа", group="ВМ")]
        entries.extend(lesson(title, group="СКТ") for title in (
            "Решение НДУ", "Особенности практического исполь зования нейронных сетей",
        ))
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "schedule"
            fetch_public_schedule(path, SKT225, downloader=ScheduleSource(entries), today=TODAY)
            schedule = write_schedule(path, profile=SKT225)
            self.assertEqual([item["subject"] for item in schedule["events"]], ["Общая пара"])
            self.assertEqual(len(schedule["exclusions"]), 2)
        self.assertFalse(apply_skt225_rules("Особенности нейронных сетей").include)
