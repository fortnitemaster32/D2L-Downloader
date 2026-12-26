# D2L-Downloader

Sync course files, module structure, and a simple grades CSV from active D2L courses into a local
vault.

### Setup
```bash
pip install playwright
playwright install chromium
```

Point it at your LMS in one of these ways (first match wins):
1. `python Main.py --url https://your-lms/d2l/home`
2. `D2L_HOME_URL=https://your-lms/d2l/home python Main.py`
3. Create `d2l_settings.local.json` in the repo root (gitignored):
   ```json
   { "home_url": "https://your-lms/d2l/home" }
   ```

`D2L_HOME_URL` at the top of `Main.py` is the last fallback and should stay empty so personal
URLs don't get committed.

### Usage
```bash
python Main.py                      # prompt for scope (both / grades / docs)
python Main.py --mode grades        # grades CSV only
python Main.py --mode docs --force  # re-download every course file
python Main.py --mode both --headless --no-prompt   # reuse saved session, no prompts
```
Log in to the browser window if prompted, then press `ENTER` in the terminal.

### Tests
```bash
python3 -m unittest discover -s tests -v
```
Tests use mocked D2L responses and temporary folders (no login or network needed).

### Outputs (`d2l_downloads/`, gitignored)
Courses are grouped by semester:
```
Fall 2026/
  <course name>/
    <module folders>/...           # downloaded files, incrementally synced
    _governance/content_manifest.json/.md
Winter 2027/
  ...
grades/
  all_grades.csv                   # raw gradebook rows for all known courses
```
Semester folders come from course names/codes such as `2026_FA_...`, `2027_WI_...`,
`Fall 2026`, or `Winter 2027` (with org-unit start/end dates as a fallback). Anything
unrecognised goes under `Other/`. Existing flat folders are automatically moved into their
semester subfolder on the next run.

The grades CSV is intentionally simple: one row per grade item with course, category, weight,
points earned/possible, percentage, displayed grade, comments, and course final values. There is
no dashboard, calculated standing, history folder, or per-course export.

### New-semester / robustness behavior
- Courses are discovered dynamically from active D2L enrollments (pagination supported); no course
  IDs, terms, or names are hardcoded. Newly opened courses are added alongside existing ones.
- Courses open and close on different dates. The script **never deletes** old course folders or
  downloaded files when a course closes or becomes inaccessible.
- Closed/inaccessible courses keep their last known rows in `grades/all_grades.csv`. Rows are only
  replaced for a course when a fresh sync returns grade data for it. If a run fetches nothing, the
  existing CSV is left unchanged.
- Every course and every file download is isolated with error handling, so one broken course,
  missing TOC, or failed file does not abort the rest of the sync.
- Enrollment pagination (`Next` links), short retries for transient network/HTTP errors, and
  atomic file writes keep the sync resilient.
- Duplicate course names in the same semester are disambiguated with the org unit ID.
- `_sync_state.json` is safe to keep across semesters; old entries simply stop matching new active
  courses, and existing files are not re-downloaded.

### Notes
- `.gitignore` excludes `d2l_downloads/`, `.d2l_profile/` (browser profile/cookies), and
  `d2l_settings.local.json`, so synced files, grades, and login state never get committed.
- `--mode docs` skips the TOC for a course if the content API returns an error.
- A broken login session produces a clear error instead of a traceback.
