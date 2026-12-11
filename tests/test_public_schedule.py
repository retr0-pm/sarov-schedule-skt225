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

    def test_skt225_keeps_practice_from_notes_for_the_filtered_course(self):
        excluded = lesson("СПЕЦКУРС Нелинейные дифференциальные уравнения", group="СКТ",
                          teacher="Аристов Анатолий Игоревич", details="Научно-исследовательская работа ВНИИЭФ")
        practice = lesson("Научно-исследовательская работа", group="СКТ", details="ВНИИЭФ")
        practice.update(room="", slot={"number": "4", "start": "15:00:00", "end": "16:35:00"})
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "schedule"
            fetch_public_schedule(path, SKT225, downloader=ScheduleSource([excluded, practice]), today=TODAY)
            write_schedule(path, profile=SKT225)
            schedule = load_schedule(path, SCHEMA, SKT225)
        self.assertEqual([(item["subject"], item["start"], item["room"], item["teacher"])
                          for item in schedule["events"]], [
            ("Научно-исследовательская работа", "10:45", "ВНИИЭФ", None),
            ("Научно-исследовательская работа", "15:00", "ВНИИЭФ", None),
        ])
        self.assertEqual([item["reason"] for item in schedule["exclusions"]], ["excluded_subject"])

    def test_skt225_prefers_allowed_course_only_in_its_slot(self):
        course = lesson("СПЕЦКУРС Основы теории графов", group="СКТ",
                        details="Научно-исследовательская работа ВНИИЭФ")
        practice = lesson("Научно-исследовательская работа", group="СКТ", details="ВНИИЭФ")
        practice["room"] = ""
        later = {**practice, "slot": {"number": "4", "start": "15:00:00", "end": "16:35:00"}}
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "schedule"
            fetch_public_schedule(path, SKT225, downloader=ScheduleSource([course, practice, later]), today=TODAY)
            write_schedule(path, profile=SKT225)
            schedule = load_schedule(path, SCHEMA, SKT225)
        self.assertEqual([(item["subject"], item["start"]) for item in schedule["events"]], [
            ("СПЕЦКУРС Основы теории графов", "10:45"), ("Научно-исследовательская работа", "15:00"),
        ])
        self.assertEqual([item["reason"] for item in schedule["exclusions"]], ["special_course_has_priority"])
        desired = schedule["events"][0]
        old = {**desired, "source_id": "skt225-v3-" + "a" * 24,
               "week_id": "2026-12-14/2026-12-19", "subject": "Научно-исследовательская работа"}
        current = [{**payload(old), "id": "legacy", "etag": '"test"', "status": "confirmed"}]
        plan = build_plan(schedule, current, datetime(2026, 12, 11, tzinfo=timezone.utc))
        self.assertEqual(plan.conflicts, [])
        self.assertEqual([operation.kind for operation in plan.operations], ["update", "create"])
        self.assertEqual(plan.operations[0].previous.raw["id"], "legacy")

    def test_skt225_preserves_the_full_entry_when_practice_cannot_be_separated(self):
        notes = "Возможно, практика или НИР для части группы; уточнение будет позже"
        combined = lesson("СПЕЦКУРС Решение НДУ", group="СКТ", details=notes, teacher="Аристов Анатолий Игоревич")
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "schedule"
            fetch_public_schedule(path, SKT225, downloader=ScheduleSource([combined]), today=TODAY)
            write_schedule(path, profile=SKT225)
            schedule = load_schedule(path, SCHEMA, SKT225)
        event, = schedule["events"]
        self.assertTrue(event["unresolved_alternative"])
        self.assertEqual(event["subject"], combined["title"])
        body = payload(event)
        for value in (notes, combined["teacher"], combined["room"]):
            self.assertIn(value, str(body))
        self.assertEqual(schedule["exclusions"], [])

        current = []
        for index, title in enumerate(("Научно-исследовательская работа", "Производственная практика"), 1):
            old = {**event, "source_id": f"skt225-v3-{index:024x}", "subject": title,
                   "week_id": "2026-12-14/2026-12-19", "public_details": None}
            current.append({**payload(old), "id": f"legacy{index}", "etag": '"test"', "status": "confirmed"})
        fake = FakeCalendar(current)
        clock = lambda: datetime(2026, 12, 11, tzinfo=timezone.utc)
        result, again = report(), report()
        reconcile(fake, schedule, "apply", result, clock=clock)
        reconcile(fake, schedule, "apply", again, clock=clock)
        self.assertEqual((result["status"], result["created"], result["deleted"]), ("success", 1, 0))
        self.assertEqual(len(result["retained_uncertain"]), 2)
        self.assertEqual(again["planned"], [])
