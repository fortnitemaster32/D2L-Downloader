import asyncio
import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import Main  # noqa: E402


class FakeResponse:
    def __init__(self, status=200, json_data=None, body=b"", headers=None):
        self.status = status
        self._json_data = json_data
        self._body = body
        self.headers = headers or {}

    @property
    def ok(self):
        return 200 <= self.status < 300

    async def json(self):
        if isinstance(self._json_data, Exception):
            raise self._json_data
        return self._json_data

    async def body(self):
        return self._body

    async def text(self):
        if isinstance(self._body, bytes):
            return self._body.decode("utf-8", "replace")
        return str(self._body)


class FakeAPI:
    def __init__(self, handler):
        self.handler = handler
        self.calls = []

    async def get(self, url, headers=None):
        self.calls.append((url, headers))
        result = self.handler(url, headers)
        if isinstance(result, Exception):
            raise result
        return result


class FakePage:
    def __init__(self, url):
        self.url = url

    async def goto(self, url, wait_until=None):
        self.url = url


class FakeContext:
    def __init__(self, api, url):
        self.pages = [FakePage(url)]
        self.request = api
        self.closed = False

    async def new_page(self):
        return self.pages[0]

    async def close(self):
        self.closed = True


class FakePlaywright:
    def __init__(self, context):
        self.chromium = self
        self._context = context

    async def launch_persistent_context(self, user_data_dir=None, headless=False):
        return self._context


class FakePlaywrightCM:
    def __init__(self, context):
        self._context = context

    async def __aenter__(self):
        return FakePlaywright(self._context)

    async def __aexit__(self, *args):
        return False


def make_grade_handler(course_items=True):
    def handler(url, _headers):
        if "/enrollments/myenrollments/" in url:
            return FakeResponse(200, {"Items": []})
        if url.endswith("/values/myGradeValues/"):
            return FakeResponse(200, [
                {
                    "GradeObjectIdentifier": "10",
                    "PointsNumerator": 9,
                    "PointsDenominator": 10,
                    "WeightedNumerator": 4.5,
                    "WeightedDenominator": 5,
                    "DisplayedGrade": "9/10",
                }
            ])
        if url.endswith("/grades/"):
            return FakeResponse(200, [
                {"Id": 10, "Name": "Lab 1", "CategoryId": 5, "MaxPoints": 10, "Weight": 50},
                {"Id": 11, "Name": "Exam", "CategoryId": 5, "MaxPoints": 50, "Weight": 50},
            ])
        if url.endswith("/grades/categories/"):
            return FakeResponse(200, [
                {"Id": 5, "Name": "Labs", "Weight": 20, "MaxPoints": 10}
            ])
        if url.endswith("/grades/final/values/myGradeValue"):
            return FakeResponse(200, {
                "PointsNumerator": 45,
                "PointsDenominator": 50,
                "DisplayedGrade": "90%",
            })
        return FakeResponse(404)
    return handler


class PureFunctionTests(unittest.TestCase):
    def test_sanitize_name(self):
        self.assertEqual(Main.sanitize_name('a<b>:c/d\\e|f?g*"h'), "a_b__c_d_e_f_g__h")
        self.assertEqual(Main.sanitize_name("   "), "Untitled")

    def test_extract_filename(self):
        self.assertEqual(
            Main.extract_filename("Slides", "attachment; filename=\"slides.pdf\""),
            "Slides.pdf",
        )
        self.assertEqual(
            Main.extract_filename("Slides.pdf", "attachment; filename=\"slides.pdf\""),
            "Slides.pdf",
        )
        self.assertEqual(
            Main.extract_filename("Slides", "attachment; filename*=UTF-8''notes%20one.pdf"),
            "Slides.pdf",
        )

    def test_to_int(self):
        self.assertEqual(Main.to_int("42"), 42)
        self.assertEqual(Main.to_int(7), 7)
        self.assertIsNone(Main.to_int("not-an-int"))
        self.assertIsNone(Main.to_int(None))

    def test_detect_semester(self):
        cases = {
            "2026_FA_CHEM_1046_SJ04A": "Fall 2026",
            "2027_WI_CHEM_1077_SJ04B": "Winter 2027",
            "(2026FA) STAT 1793 Intro to Prob. & Stats I": "Fall 2026",
            "CHEM 1041 - General Chemistry I - Fall 2026": "Fall 2026",
            "MATH 2203 Fall 2026": "Fall 2026",
            "Course Name - Winter 2027": "Winter 2027",
            "Course Name - Spring 2027": "Spring 2027",
            "Course Name - Summer 2027": "Summer 2027",
            "2027SP Example": "Spring 2027",
            "FA2027 Example": "Fall 2027",
            "No Term Here": "Other",
        }
        for name, expected in cases.items():
            with self.subTest(name=name):
                self.assertEqual(Main.detect_semester(name), expected)

        self.assertEqual(
            Main.detect_semester("Course", {"StartDate": "2027-01-05T00:00:00Z"}),
            "Winter 2027",
        )
        self.assertEqual(
            Main.detect_semester("Course", {"StartDate": "2026-09-08T00:00:00Z"}),
            "Fall 2026",
        )

    def test_migrate_legacy_layout_moves_folders_and_grade_exports(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            out = root / "d2l_downloads"
            grades_dir = out / "grades"
            courses_dir = grades_dir / "courses"
            legacy_course = out / "Legacy Course - Fall 2026"
            (legacy_course / "Week 1").mkdir(parents=True)
            (legacy_course / "Week 1" / "notes.pdf").write_bytes(b"data")
            courses_dir.mkdir(parents=True)
            legacy_grade = courses_dir / "101_Legacy Course - Fall 2026.json"
            legacy_grade.write_text("{}", encoding="utf-8")

            saved = {}
            for attr in ("OUTPUT_DIR", "GRADES_COURSES_DIR"):
                saved[attr] = getattr(Main, attr)
            Main.OUTPUT_DIR = out
            Main.GRADES_COURSES_DIR = courses_dir
            try:
                state = {"files": {"Legacy Course - Fall 2026::55::Notes": {"rel_path": "Week 1/notes.pdf"}}}
                changed = Main.migrate_legacy_layout(state)
                self.assertTrue(changed)
                self.assertTrue((out / "Fall 2026" / "Legacy Course - Fall 2026" / "Week 1" / "notes.pdf").exists())
                self.assertFalse(legacy_course.exists())
                self.assertIn("Fall 2026/Legacy Course - Fall 2026::55::Notes", state["files"])
                self.assertTrue((courses_dir / "Fall 2026" / legacy_grade.name).exists())
                self.assertFalse(legacy_grade.exists())
            finally:
                for attr, value in saved.items():
                    setattr(Main, attr, value)

    def test_migrate_legacy_layout_is_idempotent_and_never_overwrites(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            out = root / "d2l_downloads"
            courses_dir = out / "grades" / "courses"
            legacy = out / "Legacy - Fall 2026"
            legacy.mkdir(parents=True)
            (legacy / "a.txt").write_text("old", encoding="utf-8")
            conflict = out / "Conflict - Winter 2027"
            conflict.mkdir(parents=True)
            (conflict / "keep.txt").write_text("legacy", encoding="utf-8")
            existing_dest = out / "Winter 2027" / "Conflict - Winter 2027"
            existing_dest.mkdir(parents=True)
            (existing_dest / "keep.txt").write_text("already-there", encoding="utf-8")
            courses_dir.mkdir(parents=True)
            grade_file = courses_dir / "1_Legacy - Fall 2026.csv"
            grade_file.write_text("grade", encoding="utf-8")

            saved = {}
            for attr in ("OUTPUT_DIR", "GRADES_COURSES_DIR"):
                saved[attr] = getattr(Main, attr)
            Main.OUTPUT_DIR = out
            Main.GRADES_COURSES_DIR = courses_dir
            try:
                with contextlib.redirect_stdout(io.StringIO()):
                    self.assertTrue(Main.migrate_legacy_layout({"files": {}}))
                    # Second run should be a no-op.
                    self.assertFalse(Main.migrate_legacy_layout({"files": {}}))
                self.assertTrue((out / "Fall 2026" / "Legacy - Fall 2026" / "a.txt").exists())
                # Conflicting destination is never overwritten; legacy folder stays put.
                self.assertEqual((conflict / "keep.txt").read_text(encoding="utf-8"), "legacy")
                self.assertEqual((existing_dest / "keep.txt").read_text(encoding="utf-8"), "already-there")
                self.assertTrue((courses_dir / "Fall 2026" / grade_file.name).exists())
            finally:
                for attr, value in saved.items():
                    setattr(Main, attr, value)

    def test_resolve_home_url_precedence(self):
        with tempfile.TemporaryDirectory() as td:
            settings = Path(td) / "settings.json"
            settings.write_text(json.dumps({"home_url": "https://settings.example/d2l/home"}), encoding="utf-8")
            with mock.patch.object(Main, "SETTINGS_PATH", settings), \
                 mock.patch.object(Main, "D2L_HOME_URL", "https://constant.example/d2l/home"), \
                 mock.patch.dict(os.environ, {"D2L_HOME_URL": "https://env.example/d2l/home"}):
                self.assertEqual(
                    Main.resolve_home_url("https://cli.example/d2l/home"),
                    "https://cli.example/d2l/home",
                )
                self.assertEqual(Main.resolve_home_url(), "https://env.example/d2l/home")
                with mock.patch.dict(os.environ, {}, clear=True):
                    self.assertEqual(Main.resolve_home_url(), "https://settings.example/d2l/home")
            os.environ.pop("D2L_HOME_URL", None)

    def test_atomic_write_and_bad_sync_state(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            target = root / "nested" / "file.json"
            Main.write_text_atomic(target, '{"ok": true}')
            self.assertEqual(target.read_text(encoding="utf-8"), '{"ok": true}')
            self.assertFalse((target.parent / ".file.json.tmp").exists())

            bad_state = root / "state.json"
            bad_state.write_text("{not json", encoding="utf-8")
            self.assertEqual(Main.load_sync_state(bad_state), {"files": {}})

    def test_prompt_sync_mode_minimal(self):
        for text, expected in [("", "both"), ("1", "both"), ("2", "grades"), ("3", "docs"), ("grades", "grades")]:
            with mock.patch("builtins.input", return_value=text), \
                 contextlib.redirect_stdout(io.StringIO()) as out:
                self.assertEqual(Main.prompt_sync_mode("both"), expected)
            self.assertIn("Scope", out.getvalue())

    def test_enrich_grade_intelligence(self):
        previous = {
            "courses": [{
                "org_unit_id": 1,
                "standing_percentage": 80.0,
                "items": [{"grade_object_id": 10, "name": "Lab 1", "percentage": 80.0}],
            }]
        }
        current = [{
            "org_unit_id": 1,
            "course_name": "Course",
            "standing_percentage": 85.0,
            "items": [{"grade_object_id": 10, "name": "Lab 1", "percentage": 90.0}],
        }, {
            "org_unit_id": 2,
            "course_name": "New Course",
            "standing_percentage": 70.0,
            "items": [],
        }]
        result = Main.enrich_grade_intelligence(current, previous)
        self.assertEqual(result[0]["standing_delta"], 5.0)
        self.assertEqual(result[0]["items"][0]["delta_percentage"], 10.0)
        self.assertEqual(len(result[0]["changed_items"]), 1)
        self.assertIsNone(result[1]["standing_delta"])

    def test_load_previous_snapshot_skips_corrupt(self):
        with tempfile.TemporaryDirectory() as td:
            history = Path(td) / "history"
            history.mkdir()
            good = {"generated_at": "old", "courses": []}
            (history / "20260101_000000_grades.json").write_text(json.dumps(good), encoding="utf-8")
            (history / "20260102_000000_grades.json").write_text("{broken", encoding="utf-8")
            with mock.patch.object(Main, "GRADES_HISTORY_DIR", history):
                self.assertEqual(Main.load_previous_snapshot()["generated_at"], "old")

    def test_grade_exports_and_empty_dashboard(self):
        courses = [{
            "org_unit_id": 1,
            "course_name": "Course A",
            "standing_percentage": 90.0,
            "standing_delta": None,
            "weight_completed_pct": 20.0,
            "weight_remaining_pct": 80.0,
            "weighted_points_earned": 18.0,
            "total_defined_weight_pct": 100.0,
            "final_grade": {"displayed_grade": "90%"},
            "items": [{
                "grade_object_id": 10,
                "name": "Lab | 1",
                "category": "Labs",
                "category_weight": 20,
                "item_weight": 20,
                "points_earned": 9,
                "points_possible": 10,
                "percentage": 90.0,
                "delta_percentage": None,
                "weighted_earned": 18.0,
                "weighted_possible": 20.0,
                "displayed_grade": "9/10",
                "comments": None,
            }],
            "changed_items": [],
        }]
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            csv_path = root / "grades.csv"
            Main.export_grades_csv(courses, csv_path)
            self.assertIn("Lab | 1", csv_path.read_text(encoding="utf-8-sig"))
            md = Main.render_grades_markdown(courses, "now")
            self.assertIn("Course A", md)
            self.assertIn("90.0%", md)
            png = root / "dashboard.png"
            result = Main.render_grades_dashboard_png(courses, "now", png)
            if Main.HAS_MATPLOTLIB:
                self.assertTrue(result)
                self.assertTrue(png.exists())
                empty_png = root / "empty.png"
                self.assertTrue(Main.render_grades_dashboard_png([], "now", empty_png))
                self.assertTrue(empty_png.exists())
            else:
                self.assertFalse(result)


class AsyncCoreTests(unittest.IsolatedAsyncioTestCase):
    async def test_api_retry_on_exception_then_success(self):
        attempts = {"count": 0}

        def handler(_url, _headers):
            attempts["count"] += 1
            if attempts["count"] < 3:
                return RuntimeError("boom")
            return FakeResponse(200, {"ok": True})

        api = FakeAPI(handler)
        with mock.patch.object(Main.asyncio, "sleep", new=mock.AsyncMock()):
            resp = await Main.api_get_with_retry(api, "https://lms.example/x", attempts=3)
        self.assertEqual(resp.status, 200)
        self.assertEqual(attempts["count"], 3)

    async def test_fetch_active_courses_pagination_and_dedupe(self):
        def handler(url, _headers):
            if "page=2" in url:
                return FakeResponse(200, {
                    "Items": [
                        {"OrgUnit": {"Id": 2, "Name": "Duplicate"}},
                        {"OrgUnit": {"Id": 3, "Name": "Course 3"}},
                    ]
                })
            return FakeResponse(200, {
                "Items": [
                    {"OrgUnit": {"Id": 1, "Name": "Course 1"}},
                    {"OrgUnit": {"Id": 2, "Name": "Duplicate"}},
                ],
                "Next": "/d2l/api/lp/1.43/enrollments/myenrollments/?page=2",
            })

        api = FakeAPI(handler)
        courses = await Main.fetch_active_courses(api, "https://lms.example")
        self.assertEqual([c["OrgUnit"]["Id"] for c in courses], [1, 2, 3])
        self.assertEqual(len(api.calls), 2)

    async def test_fetch_active_courses_error_raises(self):
        api = FakeAPI(lambda _u, _h: FakeResponse(500))
        with mock.patch.object(Main.asyncio, "sleep", new=mock.AsyncMock()):
            with self.assertRaises(RuntimeError):
                await Main.fetch_active_courses(api, "https://lms.example")

    async def test_fetch_course_grades_parses_items_and_final(self):
        api = FakeAPI(make_grade_handler())
        result = await Main.fetch_course_grades(api, "https://lms.example", 1, "Course A")
        self.assertEqual(result["course_name"], "Course A")
        self.assertEqual(result["standing_percentage"], 90.0)
        self.assertEqual(len(result["items"]), 2)
        lab = result["items"][0]
        self.assertEqual(lab["name"], "Lab 1")
        self.assertEqual(lab["category"], "Labs")
        self.assertEqual(lab["percentage"], 90.0)
        self.assertEqual(result["final_grade"]["percentage"], 90.0)

    async def test_sync_file_incremental_lifecycle(self):
        responses = [
            FakeResponse(200, body=b"v1", headers={
                "content-disposition": 'attachment; filename="notes.pdf"',
                "etag": '"e1"',
                "content-length": "2",
            }),
            FakeResponse(200, body=b"v2", headers={
                "content-disposition": 'attachment; filename="notes.pdf"',
                "etag": '"e2"',
                "content-length": "2",
            }),
            FakeResponse(404),
        ]

        def handler(_url, _headers):
            return responses.pop(0)

        api = FakeAPI(handler)
        state = {}
        with tempfile.TemporaryDirectory() as td:
            course_dir = Path(td) / "Course A"
            entry = {
                "topic_id": 55,
                "title": "Notes",
                "url": "https://lms.example/file/55",
                "rel_dir": Path("Week 1"),
                "toc_last_modified": "t1",
            }
            status, rel = await Main.sync_course_file_incremental(
                api, entry, course_dir, "Course A", state, force_download=False
            )
            self.assertEqual((status, rel), ("saved", os.path.join("Week 1", "Notes.pdf")))
            self.assertEqual((course_dir / rel).read_bytes(), b"v1")

            status, rel = await Main.sync_course_file_incremental(
                api, entry, course_dir, "Course A", state, force_download=False
            )
            self.assertEqual(status, "skipped")
            self.assertEqual(len(api.calls), 1)

            entry["toc_last_modified"] = "t2"
            status, rel = await Main.sync_course_file_incremental(
                api, entry, course_dir, "Course A", state, force_download=False
            )
            self.assertEqual(status, "updated")
            self.assertEqual((course_dir / rel).read_bytes(), b"v2")

            entry["toc_last_modified"] = "t3"
            status, _rel = await Main.sync_course_file_incremental(
                api, entry, course_dir, "Course A", state, force_download=False
            )
            self.assertEqual(status, "failed")


class MainIntegrationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self._saved = {}
        for attr in (
            "OUTPUT_DIR", "GRADES_DIR", "GRADES_HISTORY_DIR", "GRADES_COURSES_DIR",
            "PROFILE_DIR", "SETTINGS_PATH",
        ):
            self._saved[attr] = getattr(Main, attr)
        Main.OUTPUT_DIR = self.root / "d2l_downloads"
        Main.GRADES_DIR = Main.OUTPUT_DIR / "grades"
        Main.GRADES_HISTORY_DIR = Main.GRADES_DIR / "history"
        Main.GRADES_COURSES_DIR = Main.GRADES_DIR / "courses"
        Main.PROFILE_DIR = self.root / "d2l_profile"
        Main.SETTINGS_PATH = self.root / "d2l_settings.local.json"

    def tearDown(self):
        for attr, value in self._saved.items():
            setattr(Main, attr, value)
        self._tmp.cleanup()

    async def _run_main(self, api, argv):
        context = FakeContext(api, "https://lms.example/d2l/home")
        with mock.patch.object(Main, "async_playwright", lambda: FakePlaywrightCM(context)), \
             mock.patch.object(Main.asyncio, "sleep", new=mock.AsyncMock()), \
             mock.patch.object(sys, "argv", argv), \
             contextlib.redirect_stdout(io.StringIO()):
            await Main.main()
        self.assertTrue(context.closed)

    async def test_empty_semester_does_not_overwrite_existing_grades(self):
        Main.GRADES_DIR.mkdir(parents=True, exist_ok=True)
        existing = Main.GRADES_DIR / "all_grades.json"
        existing.write_text('{"sentinel": "keep"}', encoding="utf-8")
        api = FakeAPI(lambda _url, _headers: FakeResponse(200, {"Items": []}))
        await self._run_main(api, [
            "Main.py", "--mode", "grades", "--no-prompt", "--headless",
            "--url", "https://lms.example/d2l/home",
        ])
        self.assertEqual(existing.read_text(encoding="utf-8"), '{"sentinel": "keep"}')
        self.assertFalse((Main.GRADES_DIR / "dashboard.png").exists())

    async def test_docs_sync_isolates_toc_failure_and_duplicate_names(self):
        def handler(url, _headers):
            if "/enrollments/myenrollments/" in url:
                return FakeResponse(200, {"Items": [
                    {"OrgUnit": {"Id": 101, "Name": "Same Name - Fall 2026"}},
                    {"OrgUnit": {"Id": 102, "Name": "Same Name - Fall 2026"}},
                ]})
            if "/101/content/toc" in url:
                return FakeResponse(500)
            if "/102/content/toc" in url:
                return FakeResponse(200, {"Modules": [{
                    "ModuleId": 1,
                    "Title": "Week 1",
                    "Topics": [{
                        "TopicId": 55,
                        "Title": "Notes",
                        "TypeIdentifier": "File",
                        "Url": "/content/enforced/notes.pdf",
                        "LastModifiedDate": "2026-01-01T00:00:00Z",
                    }],
                }]})
            if "/topics/files/download/55/" in url:
                return FakeResponse(200, body=b"pdf-bytes", headers={
                    "content-disposition": 'attachment; filename="notes.pdf"',
                    "etag": '"abc"',
                })
            return FakeResponse(404)

        api = FakeAPI(handler)
        await self._run_main(api, [
            "Main.py", "--mode", "docs", "--no-prompt", "--headless",
            "--url", "https://lms.example/d2l/home",
        ])
        course_folder = Main.OUTPUT_DIR / "Fall 2026" / "Same Name - Fall 2026 (102)"
        downloaded = course_folder / "Week 1" / "Notes.pdf"
        self.assertEqual(downloaded.read_bytes(), b"pdf-bytes")
        self.assertTrue((course_folder / "_governance" / "content_manifest.md").exists())
        state = json.loads((Main.OUTPUT_DIR / "_sync_state.json").read_text(encoding="utf-8"))
        self.assertTrue(state["files"])

    async def test_closed_course_files_are_preserved_while_new_course_syncs(self):
        old_dir = Main.OUTPUT_DIR / "Fall 2026" / "Closed Course - Fall 2026" / "Week 1"
        old_dir.mkdir(parents=True, exist_ok=True)
        old_file = old_dir / "final.pdf"
        old_file.write_bytes(b"keep-me")
        old_grade = Main.GRADES_COURSES_DIR / "Fall 2026" / "100_Closed Course - Fall 2026.json"
        old_grade.parent.mkdir(parents=True, exist_ok=True)
        old_grade.write_text('{"old": true}', encoding="utf-8")

        def handler(url, _headers):
            if "/enrollments/myenrollments/" in url:
                return FakeResponse(200, {"Items": [
                    {"OrgUnit": {"Id": 500, "Name": "New Course - Winter 2027"}}
                ]})
            if "/500/content/toc" in url:
                return FakeResponse(200, {"Modules": [{
                    "ModuleId": 1,
                    "Title": "Week 1",
                    "Topics": [{
                        "TopicId": 77,
                        "Title": "New Notes",
                        "TypeIdentifier": "File",
                        "Url": "/content/enforced/new.pdf",
                        "LastModifiedDate": "2027-01-01T00:00:00Z",
                    }],
                }]})
            if "/topics/files/download/77/" in url:
                return FakeResponse(200, body=b"new-bytes", headers={
                    "content-disposition": 'attachment; filename="new.pdf"',
                    "etag": '"n1"',
                })
            return FakeResponse(404)

        api = FakeAPI(handler)
        await self._run_main(api, [
            "Main.py", "--mode", "docs", "--no-prompt", "--headless",
            "--url", "https://lms.example/d2l/home",
        ])
        self.assertEqual(old_file.read_bytes(), b"keep-me")
        self.assertEqual(old_grade.read_text(encoding="utf-8"), '{"old": true}')
        new_file = Main.OUTPUT_DIR / "Winter 2027" / "New Course - Winter 2027" / "Week 1" / "New Notes.pdf"
        self.assertEqual(new_file.read_bytes(), b"new-bytes")

    async def test_new_semester_course_writes_fresh_outputs(self):
        def handler(url, _headers):
            if "/enrollments/myenrollments/" in url:
                return FakeResponse(200, {"Items": [
                    {"OrgUnit": {"Id": 500, "Name": "Example 101 - Winter 2027"}}
                ]})
            return make_grade_handler()(url, _headers)

        api = FakeAPI(handler)
        await self._run_main(api, [
            "Main.py", "--mode", "grades", "--no-prompt", "--headless",
            "--url", "https://lms.example/d2l/home",
        ])
        master = json.loads((Main.GRADES_DIR / "all_grades.json").read_text(encoding="utf-8"))
        self.assertEqual(len(master["courses"]), 1)
        self.assertEqual(master["courses"][0]["course_name"], "Example 101 - Winter 2027")
        self.assertEqual(master["courses"][0]["standing_percentage"], 90.0)
        self.assertTrue(list(Main.GRADES_HISTORY_DIR.glob("*_grades.json")))
        self.assertTrue((Main.OUTPUT_DIR / "Winter 2027" / "Example 101 - Winter 2027").exists())
        self.assertTrue((Main.GRADES_COURSES_DIR / "Winter 2027" / "500_Example 101 - Winter 2027.json").exists())


if __name__ == "__main__":
    unittest.main()
