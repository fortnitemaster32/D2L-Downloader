# D2L-Downloader

Sync course files, module structure, and grades from active D2L (Brightspace) courses into a local
vault: JSON, CSV, Markdown, a multi-page PDF dashboard, and a snapshot history for deltas.

### Setup
```bash
pip install playwright matplotlib
playwright install chromium
```
The optional desktop GUI needs PySide6: `pip install PySide6`.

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
python Main.py --mode grades --dashboard-format both   # PDF + PNG
python Main.py --mode grades --target 85               # what-if target grade
python Main.py --mode grades --manual my_entries.json  # custom manual entries file
python Dashboard.py                 # desktop dashboard + manual grade editor
```
Log in to the browser window if prompted, then press `ENTER` in the terminal. Add `--headless
--no-prompt` to reuse a saved `d2l_profile` session without prompts.

### GUI dashboard
`python Dashboard.py` opens a small PySide6 window on top of the same data:

- Course list (standing + letter), a summary with graded/remaining weight, the course's
  A+ minimum (used as the target), "needed on remaining", worst/expected/best projections and
  D2L's own final value.
- A per-course item table and a **Manual grades** tab to add manual items, add overrides
  (`points_earned: 0` counts a missing submission as zero), delete entries, and change the
  course's A+ minimum.
- Select an item and press **Exclude / include selected** to drop it from the standing (handy
  for drop-lowest rules). Excluded items stay listed (greyed, `Counts: no`), their category
  renormalises over the remaining items, and toggling the exclusion back restores the number
  immediately without a sync.
- **Sync grades** runs `Main.py --mode grades --headless --no-prompt` in the background and
  reloads when it finishes. If the login expired, run `python Main.py` once in a terminal first.

Manual edits save to `manual_grades.json` immediately and are recalculated in memory from the
last snapshot. A broken hand-edited JSON file (trailing commas, `"Name": {...}` entries inside
`items`) is repaired automatically with a `manual_grades.broken-*.json` backup. Removing an
override restores the original D2L score only after the next sync, since snapshots keep no
pre-override values.

### Outputs (`d2l_downloads/`, gitignored)
```
grades/
  all_grades.json / .csv / .md     # merged D2L + manual data, with deltas vs. last snapshot
  dashboard.pdf                    # page 1: overview; then one page per course (vector, crisp)
  dashboard.png, dashboard_pN.png   # only with --dashboard-format png|both (pN = course pages)
  courses/<id>_<name>.json/.csv    # per-course exports
  history/<timestamp>_grades.json  # one snapshot per run, used to compute deltas
  manual_grades.example.json       # schema example, written on first run
  manual_grades.json               # your manual entries (you create this)
<course name>/
  <module folders>/...             # downloaded files, incrementally synced
  _governance/content_manifest.json/.md
```

### How grades are calculated
- **Ungraded work is excluded, not treated as zero.** Only items that actually have a released
  score contribute to the current standing. Ungraded items (including the implicit zeros D2L uses
  inside category averages) are counted as *remaining weight* instead. To make a missing item count
  as a zero, override it manually with `"points_earned": 0` (or add a manual item worth 0).
- **Weighted gradebooks**: category weights are percentages of the course. An item's `Weight` is
  *relative within its category* (D2L normalises it), so item shares are renormalised to the
  category weight. Uncategorised items use their `Weight` as the course percentage.
- Because only graded items count, a category that is half finished shows partial "graded weight"
  (for example 8 of 9 prelabs = 8.89 of 10%), and the unfinished part appears as remaining weight.
- **Points gradebooks**: contribution is max points, standing = earned / possible, ungraded items
  count as remaining.
- **Rollup guard**: aggregate/formula items such as "Subtotal Before Final" (weight equal to the
  sum of the other weights) are detected, ignored and flagged in the output so they cannot double
  the course total.
- **Safety valve**: if a weighted course's defined weights still exceed 100% (broken D2L setup,
  formula items, manual entries), the whole course result is suppressed/nulled with a warning —
  a wrong number is worse than none. The CSV carries `course_invalid` and
  `course_invalid_reason`, and the PDF shows a red "result suppressed" banner.
- Bonus items add to the numerator only; items with `ExcludeFromFinalGradeCalculation` are listed
  but not counted. Non-numeric item types (text/date/pass-fail/selectbox) are not counted.
- **Projections**: worst case = 0% on everything remaining, expected = ungraded work scored at
  your current standing (planned what-if items use their entered percentage), best case = 100% on
  everything remaining. `needed_for_target_pct` is the score required on the remaining weight to
  hit the target.
- D2L's own final grade from `/grades/final/values/myGradeValue` is reported alongside when the
  endpoint is available; a warning is printed if it disagrees with the computed standing.
- D2L's raw `WeightedNumerator`/`WeightedDenominator` values are kept in the JSON for reference.
- Deltas compare against the previous snapshot in `grades/history/`. Snapshots carry a
  `grade_formula_version`; course deltas are skipped for one run when the formula changed or an
  old snapshot is present. Delete the history folder to reset them.

### Manual grade entries
D2L only knows about work that lives in its gradebook. Paper labs, participation marks, or
off-platform quizzes can be added via `d2l_downloads/grades/manual_grades.json`.

That file is **created automatically on the first grades run** with a compact block for every
active course, and refreshed on later runs (new courses are appended, your values are kept).
Each course block contains:

- `target_percentage` – the grade you want, used by the "needed on remaining work" projection.
  The GUI stores it together with `a_plus_minimum` (where an A+ starts in that course) and
  always keeps the target equal to that A+ cutoff, since the scale differs per class.
- `items` – your manual entries (starts empty).
- `overrides` – corrections/simulated scores for existing items (starts empty).
- `category_weights` – optional category weight replacement (starts empty).
- `_example_item` – one copy-paste template. Copy it into `items` and edit the name/weight/points.

Zeroing a missing item is a one-liner: `"overrides": { "PreLab9": { "points_earned": 0 } }`.

`manual_grades.example.json` is regenerated on each run as a read-only reference copy.

```json
{
  "default_target_percentage": 80,
  "courses": {
    "123456": {
      "target_percentage": 85,
      "items": [
        {
          "name": "Paper Lab 3",
          "category": "Labs",
          "weight": 2.5,
          "points_earned": 8,
          "points_possible": 10,
          "planned": false
        },
        {
          "name": "Final exam what-if",
          "category": "Final",
          "weight": 30,
          "percentage": 88,
          "planned": true
        }
      ],
      "overrides": {
        "Lab 2 Report": { "points_earned": 9, "points_possible": 10 }
      },
      "category_weights": { "Labs": 25 }
    }
  }
}
```

- `items` adds work D2L doesn't know about. Use `points_earned`/`points_possible` or `percentage`.
- `weight` is the item weight in a weighted course (it is carved out of its category's total weight,
  like any D2L item). In a points course it is ignored (points rule).
- `planned: true` marks a what-if item: it counts toward remaining weight and projections but not
  your current standing. Give it a `percentage` to model an expected score.
- `overrides` fixes/simulates an existing item, keyed by `grade_object_id` or exact item name.
  Set `"counts_toward_final": false` to exclude it from the standing (drop-lowest style); the
  GUI writes this plus an informational `_excluded_original` key.
- `category_weights` replaces a category weight for the course and re-splits the category by points.
- To count a missing submission as a real zero, add an override such as
  `"Quiz 4": { "points_earned": 0 }` or a manual item with `percentage: 0`. Otherwise ungraded items
  are excluded from the standing.
- Manual entries are flagged `manual`/`override`/`planned` in the CSV, Markdown, JSON and PDF.
- If a manual item lands in a category that is already fully weighted, a warning tells you to raise
  `category_weights` or give the item its own `weight`; otherwise it can't be counted.

### Ideas / next steps
Implemented here: manual + planned what-if items, target-grade "needed on remaining" math,
category breakdown, multi-page PDF, snapshot deltas, per-course exports.

Possible extensions:
- More GUI features on top of `Dashboard.py` (trend charts, syllabus import, what-if sandbox).
- Grade-scale mapping from the course's actual D2L scheme instead of the approximate UNB letters.
- Drop-lowest rules ("best 8 of 10 labs"), which the Valence gradebook API does not expose.
- Import a syllabus CSV to seed categories/weights, or export the dashboard into Obsidian notes.
- Multi-term archive (`grades/terms/`) and a trend line per course across snapshots.
- Retention cleanup for `grades/history/`, plus a `--dry-run` mode that fetches without writing.
- WhatsApp/email digest of score changes using `changed_items` from the snapshot delta.

### Notes
- `.gitignore` excludes `d2l_downloads/`, `d2l_profile/` (browser profile/cookies) and
  `d2l_settings.local.json`, so synced files, grades and login state never get committed.
- `--mode docs` skips the TOC for a course if the content API returns an error; grades still sync.
