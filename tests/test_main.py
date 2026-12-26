import asyncio
import contextlib
import csv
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


def make_grade_handler():
    def handler(url, _headers):
        if "/enrollments/myenrollments/" in url:
            return FakeResponse(200, {"Items": []})
        if url.endswith("/values/myGradeValues/"):
            return FakeResponse(200, [{
                "GradeObjectIdentifier": "10",
                "PointsNumerator": 9,
                "PointsDenominator": 10,
                "DisplayedGrade": "9/10",
                "Comments": {"Text": "good"},
            }])
        if url.endswith("/grades/"):
            return FakeResponse(200, [
                {"Id": 10, "Name": "Lab 1", "CategoryId": 5, "MaxPoints": 10, "Weight": 50, "GradeType": 1},
                {"Id": 11, "Name": "Exam", "CategoryId": 5, "MaxPoints": 50, "Weight": 50, "GradeType": 1},
            ])
        if url.endswith("/grades/categories/"):
            return FakeResponse(200, [{"Id": 5, "Name": "Labs", "Weight": 20, "MaxPoints": 10}])
        if url.endswith("/grades/final/values/myGradeValue"):
            return FakeResponse(200, {
                "PointsNumerator": 45,
                "PointsDenominator": 50,
                "DisplayedGrade": "90%",
            })
        return FakeResponse(404)
    return handler


def empty_grade_handler():
    def handler(url, _headers):
        if "/enrollments/myenrollments/" in url:
            return FakeResponse(200, {"Items": []})
        if url.endswith("/values/myGradeValues/") or url.endswith("/grades/") or url.endswith("/grades/categories/"):
            return FakeResponse(200, [])
        if url.endswith("/grades/final/values/myGradeValue"):
            return FakeResponse(404)
        return FakeResponse(404)
    return handler


def sample_row(org_id, course_name, item_id, name="Lab 1", pct=90.0):
    return {
        "org_unit_id": org_id,
        "course_name": course_name,
        "grade_object_id": item_id,
        "item_name": name,
        "item_type": 1,
        "category": "Labs",
        "category_weight": 20,
        "item_weight": 50,
        "points_earned": 9,
        "points_possible": 10,
        "percentage": pct,
        "displayed_grade": "9/10",
        "comments": None,
        "final_grade_displayed": "90%",
        "final_points_earned": 45,
        "final_points_possible": 50,
        "final_percentage": 90.0,
    }


class PureFunctionTests(unittest.TestCase):
    def test_sanitize_name(self):
        self.assertEqual(Main.sanitize_name('a<b>:c/d\\e|f?g*"h'), "a_b__c_d_e_f_g__h")
        self.assertEqual(Main.sanitize_name("   "), "Untitled")

    def test_extract_filename(self):
        self.assertEqual(Main.extract_filename("Slides", 'attachment; filename="slides.pdf"'), "Slides.pdf")
        self.assertEqual(Main.extract_filename("Slides.pdf", 'attachment; filename="slides.pdf"'), "Slides.pdf")
        self.assertEqual(
            Main.extract_filename("Slides", "attachment; filename*=UTF-8''notes%20one.pdf"),
            "Slides.pdf",
        )

    def test_to_int_and_normalize_id(self):
        self.assertEqual(Main.to_int("42"), 42)
        self.assertEqual(Main.to_int(7), 7)
        self.assertIsNone(Main.to_int("not-an-int"))
        self.assertIsNone(Main.to_int(None))
        self.assertEqual(Main.normalize_id("42"), 42)
        self.assertEqual(Main.normalize_id("abc"), "abc")
        self.assertIsNone(Main.normalize_id(None))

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
        self.assertEqual(Main.detect_semester("Course", {"StartDate": "2027-01-05T00:00:00Z"}), "Winter 2027")
        self.assertEqual(Main.detect_semester("Course", {"StartDate": "2026-09-08T00:00:00Z"}), "Fall 2026")

    def test_migrate_legacy_layout_moves_folders_and_updates_state(self):
        with tempfile.TemporaryDirectory() as td:
            out = Path(td) / "d2l_downloads"
            legacy_course = out / "Legacy Course - Fall 2026"
            (legacy_course / "Week 1").mkdir(parents=True)
            (legacy_course / "Week 1" / "notes.pdf").write_bytes(b"data")
            saved = Main.OUTPUT_DIR
            Main.OUTPUT_DIR = out
            try:
                state = {"files": {"Legacy Course - Fall 2026::55::Notes": {"rel_path": "Week 1/notes.pdf"}}}
                self.assertTrue(Main.migrate_legacy_layout(state))
                self.assertTrue((out / "Fall 2026" / "Legacy Course - Fall 2026" / "Week 1" / "notes.pdf").exists())
                self.assertFalse(legacy_course.exists())
                self.assertIn("Fall 2026/Legacy Course - Fall 2026::55::Notes", state["files"])
            finally:
                Main.OUTPUT_DIR = saved

    def test_migrate_legacy_layout_is_idempotent_and_never_overwrites(self):
        with tempfile.TemporaryDirectory() as td:
            out = Path(td) / "d2l_downloads"
            legacy = out / "Legacy - Fall 2026"
            legacy.mkdir(parents=True)
            (legacy / "a.txt").write_text("old", encoding="utf-8")
            conflict = out / "Conflict - Winter 2027"
            conflict.mkdir(parents=True)
            (conflict / "keep.txt").write_text("legacy", encoding="utf-8")
            existing_dest = out / "Winter 2027" / "Conflict - Winter 2027"
            existing_dest.mkdir(parents=True)
            (existing_dest / "keep.txt").write_text("already-there", encoding="utf-8")
            saved = Main.OUTPUT_DIR
            Main.OUTPUT_DIR = out
            try:
                with contextlib.redirect_stdout(io.StringIO()):
                    self.assertTrue(Main.migrate_legacy_layout({"files": {}}))
                    self.assertFalse(Main.migrate_legacy_layout({"files": {}}))
                self.assertTrue((out / "Fall 2026" / "Legacy - Fall 2026" / "a.txt").exists())
                self.assertEqual((conflict / "keep.txt").read_text(encoding="utf-8"), "legacy")
                self.assertEqual((existing_dest / "keep.txt").read_text(encoding="utf-8"), "already-there")
            finally:
                Main.OUTPUT_DIR = saved

    def test_resolve_home_url_precedence(self):
        with tempfile.TemporaryDirectory() as td:
            settings = Path(td) / "settings.json"
            settings.write_text(json.dumps({"home_url": "https://settings.example/d2l/home"}), encoding="utf-8")
            with mock.patch.object(Main, "SETTINGS_PATH", settings), \
                 mock.patch.object(Main, "D2L_HOME_URL", "https://constant.example/d2l/home"), \
                 mock.patch.dict(os.environ, {"D2L_HOME_URL": "https://env.example/d2l/home"}):
                self.assertEqual(Main.resolve_home_url("https://cli.example/d2l/home"), "https://cli.example/d2l/home")
                self.assertEqual(Main.resolve_home_url(), "https://env.example/d2l/home")
                with mock.patch.dict(os.environ, {}, clear=True):
                    self.assertEqual(Main.resolve_home_url(), "https://settings.example/d2l/home")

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

    def test_csv_export_merge_preserves_closed_courses_and_maps_legacy_columns(self):
        with tempfile.TemporaryDirectory() as td:
            csv_path = Path(td) / "all_grades.csv"
            # Legacy CSV with old column names for a closed course.
            csv_path.write_text(
                "org_unit_id,course_name,grade_object_id,item_name,category,"
                "category_weight_pct,item_weight_pct,points_earned,points_possible,percentage\n"
                "100,Closed Course,1,Old Lab,Labs,20,10,8,10,80\n",
                encoding="utf-8",
            )
            existing = Main.load_existing_grade_rows(csv_path)
            self.assertEqual(len(existing), 1)
            self.assertEqual(existing[0]["category_weight"], "20")
            self.assertEqual(existing[0]["item_weight"], "10")

            refreshed = {"200": [sample_row(200, "New Course", 2)]}
            merged = Main.merge_grade_rows(existing, refreshed)
            self.assertEqual([str(r["org_unit_id"]) for r in merged], ["100", "200"])

            Main.export_grades_csv(merged, csv_path)
            with csv_path.open(encoding="utf-8-sig", newline="") as f:
                rows = list(csv.DictReader(f))
            self.assertEqual(len(rows), 2)
            self.assertIn("final_percentage", rows[0])
            self.assertEqual(rows[0]["item_name"], "Old Lab")
            self.assertEqual(rows[1]["item_name"], "Lab 1")

    def test_merge_replaces_refreshed_course_rows_only(self):
        existing = [sample_row(100, "Closed", 1, "Old"), sample_row(200, "Active", 2, "Old Active")]
        refreshed = {"200": [sample_row(200, "Active", 2, "New Active", 95.0)]}
        merged = Main.merge_grade_rows(existing, refreshed)
        self.assertEqual(len(merged), 2)
        self.assertEqual(merged[0]["course_name"], "Closed")
        self.assertEqual(merged[1]["item_name"], "New Active")
        self.assertEqual(merged[1]["percentage"], 95.0)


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
                return FakeResponse(200, {"Items": [
                    {"OrgUnit": {"Id": 2, "Name": "Duplicate"}},
                    {"OrgUnit": {"Id": 3, "Name": "Course 3"}},
                ]})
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

    async def test_fetch_course_grade_rows_parses_raw_items(self):
        api = FakeAPI(make_grade_handler())
        rows = await Main.fetch_course_grade_rows(api, "https://lms.example", 1, "Course A")
        self.assertEqual(len(rows), 2)
        lab = next(r for r in rows if r["item_name"] == "Lab 1")
        self.assertEqual(lab["category"], "Labs")
        self.assertEqual(lab["points_earned"], 9.0)
        self.assertEqual(lab["points_possible"], 10.0)
        self.assertEqual(lab["percentage"], 90.0)
        self.assertEqual(lab["comments"], "good")
        self.assertEqual(lab["final_percentage"], 90.0)

        empty_api = FakeAPI(empty_grade_handler())
        self.assertEqual(await Main.fetch_course_grade_rows(empty_api, "https://lms.example", 2, "Empty"), [])

    async def test_sync_file_incremental_lifecycle(self):
        responses = [
            FakeResponse(200, body=b"v1", headers={
                "content-disposition": 'attachment; filename="notes.pdf"',
                "etag": '"e1"',
            }),
            FakeResponse(200, body=b"v2", headers={
                "content-disposition": 'attachment; filename="notes.pdf"',
                "etag": '"e2"',
            }),
            FakeResponse(404),
        ]
        api = FakeAPI(lambda _url, _headers: responses.pop(0))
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

            status, _rel = await Main.sync_course_file_incremental(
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
        for attr in ("OUTPUT_DIR", "GRADES_DIR", "PROFILE_DIR", "SETTINGS_PATH"):
            self._saved[attr] = getattr(Main, attr)
        Main.OUTPUT_DIR = self.root / "d2l_downloads"
        Main.GRADES_DIR = Main.OUTPUT_DIR / "grades"
        Main.PROFILE_DIR = self.root / ".d2l_profile"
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

    async def test_empty_semester_does_not_overwrite_existing_grades_csv(self):
        Main.GRADES_DIR.mkdir(parents=True, exist_ok=True)
        existing = Main.GRADES_DIR / "all_grades.csv"
        existing.write_text("sentinel", encoding="utf-8")
        api = FakeAPI(lambda _url, _headers: FakeResponse(200, {"Items": []}))
        await self._run_main(api, [
            "Main.py", "--mode", "grades", "--no-prompt", "--headless",
            "--url", "https://lms.example/d2l/home",
        ])
        self.assertEqual(existing.read_text(encoding="utf-8"), "sentinel")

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
        self.assertEqual((course_folder / "Week 1" / "Notes.pdf").read_bytes(), b"pdf-bytes")
        self.assertTrue((course_folder / "_governance" / "content_manifest.md").exists())
        state = json.loads((Main.OUTPUT_DIR / "_sync_state.json").read_text(encoding="utf-8"))
        self.assertTrue(state["files"])

    async def test_closed_course_files_and_grades_preserved(self):
        old_dir = Main.OUTPUT_DIR / "Fall 2026" / "Closed Course - Fall 2026" / "Week 1"
        old_dir.mkdir(parents=True, exist_ok=True)
        old_file = old_dir / "final.pdf"
        old_file.write_bytes(b"keep-me")
        Main.GRADES_DIR.mkdir(parents=True, exist_ok=True)
        csv_path = Main.GRADES_DIR / "all_grades.csv"
        Main.export_grades_csv([sample_row(100, "Closed Course - Fall 2026", 1, "Old Item")], csv_path)

        def handler(url, _headers):
            if "/enrollments/myenrollments/" in url:
                return FakeResponse(200, {"Items": [
                    {"OrgUnit": {"Id": 100, "Name": "Closed Course - Fall 2026"}},
                    {"OrgUnit": {"Id": 500, "Name": "New Course - Winter 2027"}},
                ]})
            if "/100/" in url:
                return empty_grade_handler()(url, _headers)
            if "/500/" in url:
                return make_grade_handler()(url, _headers)
            return FakeResponse(404)

        api = FakeAPI(handler)
        await self._run_main(api, [
            "Main.py", "--mode", "grades", "--no-prompt", "--headless",
            "--url", "https://lms.example/d2l/home",
        ])
        self.assertEqual(old_file.read_bytes(), b"keep-me")
        with csv_path.open(encoding="utf-8-sig", newline="") as f:
            rows = list(csv.DictReader(f))
        org_ids = {r["org_unit_id"] for r in rows}
        self.assertEqual(org_ids, {"100", "500"})
        old_rows = [r for r in rows if r["org_unit_id"] == "100"]
        self.assertEqual(len(old_rows), 1)
        self.assertEqual(old_rows[0]["item_name"], "Old Item")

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
        self.assertTrue((Main.OUTPUT_DIR / "Winter 2027" / "Example 101 - Winter 2027").exists())
        csv_path = Main.GRADES_DIR / "all_grades.csv"
        self.assertTrue(csv_path.exists())
        with csv_path.open(encoding="utf-8-sig", newline="") as f:
            rows = list(csv.DictReader(f))
        self.assertEqual(len(rows), 2)
        self.assertEqual({r["course_name"] for r in rows}, {"Example 101 - Winter 2027"})
        self.assertFalse((Main.GRADES_DIR / "dashboard.png").exists())
        self.assertFalse((Main.GRADES_DIR / "all_grades.json").exists())


if __name__ == "__main__":
    unittest.main()
