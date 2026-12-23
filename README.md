# D2L-Downloader

Sync files, module structure, and grades (CSV, Markdown, JSON, and PNG dashboard) from active D2L
courses into a local vault.

### Setup
```bash
pip install playwright matplotlib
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
python Main.py --mode grades        # grades + dashboard only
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
Courses and per-course grade exports are grouped by semester:
```
Fall 2026/
  <course name>/
    <module folders>/...           # downloaded files, incrementally synced
    _governance/content_manifest.json/.md
Winter 2027/
  ...
grades/
  all_grades.json / .csv / .md     # current active courses, with deltas vs. last snapshot
  dashboard.png                    # grade intelligence dashboard
  courses/<semester>/<id>_<name>.json/.csv
  history/<timestamp>_grades.json  # one snapshot per run, used to compute deltas
```
Semester folders come from course names/codes such as `2026_FA_...`, `2027_WI_...`,
`Fall 2026`, or `Winter 2027` (with org-unit start/end dates as a fallback). Anything
unrecognised goes under `Other/`. Existing flat folders and grade exports are automatically
moved into their semester subfolder on the next run.

### New-semester / robustness behavior
- Courses are discovered dynamically from active D2L enrollments (pagination supported); no course
  IDs, terms, or names are hardcoded. When Fall courses go inactive and Winter courses become
  active, new course folders and per-course grade files are created automatically while old ones
  remain untouched.
- At semester rollover, an empty or failed run does **not** overwrite existing `all_grades.*` or
  `dashboard.png` files. It only writes grade outputs when at least one course syncs successfully.
- Every course and every file download is isolated with error handling, so one broken course,
  missing TOC, or failed file does not abort the rest of the sync.
- Enrollment pagination (`Next` links), short retries for transient network/HTTP errors, and
  unreadable-snapshot fallback keep the sync resilient.
- Sync state, grade outputs, and governance manifests are written atomically (temp file + replace)
  so an interrupted run cannot truncate them.
- Duplicate course names in the same term are disambiguated with the org unit ID.
- Courses open and close on different dates. Inactive/closed courses disappear from the active
  enrollment list, but the script **never deletes** their folders, downloaded files, or grade
  exports. Newly opened courses are added alongside them in their own semester folder.
- `_sync_state.json` and `grades/history/` are safe to keep across semesters; old entries simply
  stop matching the new active courses. The master `grades/all_grades.*` files only reflect the
  courses currently active, while older grades stay in `grades/courses/<semester>/` and
  `grades/history/`.

### Notes
- `.gitignore` excludes `d2l_downloads/`, `d2l_profile/` (browser profile/cookies), and
  `d2l_settings.local.json`, so synced files, grades, and login state never get committed.
- `--mode docs` skips the TOC for a course if the content API returns an error; grades still sync.
- A broken login session produces a clear error instead of a traceback.
