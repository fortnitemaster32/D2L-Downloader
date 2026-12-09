import argparse
import asyncio
import csv
import hashlib
import json
import os
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import unquote

from playwright.async_api import APIRequestContext, async_playwright

try:
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    from matplotlib.backends.backend_pdf import PdfPages
    from matplotlib.lines import Line2D
    from matplotlib.patches import Patch
    HAS_MATPLOTLIB = True
except ImportError:
    HAS_MATPLOTLIB = False

## pip install playwright matplotlib
## playwright install chromium

# Optional overrides (checked in order): --url, D2L_HOME_URL env var, ./d2l_settings.local.json,
# then this constant. Keep the constant empty in git and point the local settings file at your LMS
# (e.g. {"home_url": "https://lms.unb.ca/d2l/home"}) so personal URLs never get committed.
D2L_HOME_URL = ""
SETTINGS_PATH = Path("./d2l_settings.local.json")
OUTPUT_DIR = Path("./d2l_downloads")
GRADES_DIR = OUTPUT_DIR / "grades"
GRADES_HISTORY_DIR = GRADES_DIR / "history"
GRADES_COURSES_DIR = GRADES_DIR / "courses"
PROFILE_DIR = Path("./d2l_profile")
LE_API_VERSION = "1.67"
LP_API_VERSION = "1.43"

SYNC_MODES = {
    "1": "both",
    "both": "both",
    "2": "grades",
    "grades": "grades",
    "3": "docs",
    "docs": "docs",
}

DEFAULT_TARGET_PCT = 80.0
GRADE_FORMULA_VERSION = 2
DASHBOARD_FORMATS = {"pdf", "png", "both"}

CSV_FIELDNAMES = [
    "org_unit_id",
    "course_name",
    "course_standing_pct",
    "course_standing_delta_pct",
    "course_d2l_final_pct",
    "course_invalid",
    "course_invalid_reason",
    "course_defined_weight_raw_pct",
    "course_weighting_mode",
    "course_weight_completed_pct",
    "course_weight_remaining_pct",
    "course_projection_worst_pct",
    "course_projection_expected_pct",
    "course_projection_best_pct",
    "course_target_pct",
    "course_needed_for_target_pct",
    "grade_object_id",
    "category",
    "category_weight_pct",
    "category_avg_pct",
    "item_name",
    "item_weight",
    "weight_unit",
    "points_earned",
    "points_possible",
    "percentage",
    "delta_percentage",
    "weighted_earned",
    "weighted_possible",
    "counts_toward_final",
    "is_bonus",
    "planned",
    "source",
    "displayed_grade",
    "comments",
]


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Sync D2L Brightspace grades (CSV/MD/JSON + PDF dashboard) and course content."
    )
    parser.add_argument(
        "-m",
        "--mode",
        choices=["both", "grades", "docs"],
        default=None,
        help="Sync scope: 'both' (default), 'grades' (grade sync + dashboard), or 'docs' (files & governance).",
    )
    parser.add_argument(
        "-f",
        "--force",
        action="store_true",
        help="Force re-download of all course files even if unchanged.",
    )
    parser.add_argument(
        "--headless",
        action="store_true",
        help="Launch Chromium in headless mode (requires valid session in PROFILE_DIR).",
    )
    parser.add_argument(
        "--no-prompt",
        action="store_true",
        help="Do not prompt for sync mode or ENTER key if already authenticated.",
    )
    parser.add_argument(
        "--url",
        default=None,
        help="D2L home URL (e.g. https://lms.unb.ca/d2l/home). Overrides settings/env.",
    )
    parser.add_argument(
        "--dashboard-format",
        choices=sorted(DASHBOARD_FORMATS),
        default="pdf",
        help="Dashboard output: 'pdf' (default, multi-page vector), 'png', or 'both'.",
    )
    parser.add_argument(
        "--manual",
        default=None,
        help="Path to manual grade entries JSON (default: d2l_downloads/grades/manual_grades.json).",
    )
    parser.add_argument(
        "--no-manual",
        action="store_true",
        help="Ignore manual grade entries even if the file exists.",
    )
    parser.add_argument(
        "--target",
        type=float,
        default=DEFAULT_TARGET_PCT,
        help=f"Default target grade %% used for 'what do I need' projections (default: {DEFAULT_TARGET_PCT:g}).",
    )
    return parser.parse_args()


def load_settings() -> dict:
    if not SETTINGS_PATH.exists():
        return {}
    try:
        data = json.loads(SETTINGS_PATH.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception as exc:
        print(f"[WARN] Could not read {SETTINGS_PATH}: {exc}")
        return {}


def resolve_home_url(cli_url: str | None = None) -> str:
    candidates = (
        cli_url,
        os.environ.get("D2L_HOME_URL"),
        load_settings().get("home_url"),
        D2L_HOME_URL,
    )
    for candidate in candidates:
        if candidate and str(candidate).strip():
            return str(candidate).strip()
    return ""


def prompt_sync_mode(default_mode: str | None = None) -> str:
    default_label = default_mode or "both"
    print("\nSelect synchronization scope:")
    print("  [1] both   - Sync grades (JSON, CSV, MD, PDF dashboard + history) and course content")
    print("  [2] grades - Sync grades and generate CSV/MD/JSON/PDF dashboard only")
    print("  [3] docs   - Sync course content hierarchy, files, and links only")

    while True:
        choice = input(f"Enter choice (1/2/3 or both/grades/docs) [{default_label}]: ").strip().lower()
        if not choice:
            return default_label
        if choice in SYNC_MODES:
            return SYNC_MODES[choice]
        print("Invalid selection. Enter 1, 2, 3, or 'both', 'grades', 'docs'.")


def sanitize_name(name: str) -> str:
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1F]', "_", name).strip()
    return cleaned or "Untitled"


def extract_filename(title: str, content_disposition: str) -> str:
    safe_title = sanitize_name(title)
    ext = ""
    if content_disposition:
        utf8_match = re.search(r"filename\*=UTF-8''([^;\r\n]+)", content_disposition, re.IGNORECASE)
        basic_match = re.search(r'filename="?([^";\r\n]+)"?', content_disposition, re.IGNORECASE)
        raw_name = utf8_match.group(1) if utf8_match else (basic_match.group(1) if basic_match else "")
        decoded_name = sanitize_name(unquote(raw_name))
        if "." in decoded_name:
            ext = decoded_name[decoded_name.rfind(".") :]
    if ext and not safe_title.lower().endswith(ext.lower()):
        return f"{safe_title}{ext}"
    return safe_title


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def load_sync_state(state_path: Path) -> dict:
    if not state_path.exists():
        return {"files": {}}
    try:
        data = json.loads(state_path.read_text(encoding="utf-8"))
        if isinstance(data, dict) and isinstance(data.get("files"), dict):
            return data
    except Exception:
        pass
    return {"files": {}}


def save_sync_state(state_path: Path, state: dict) -> None:
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text(json.dumps(state, indent=2, sort_keys=True), encoding="utf-8")


def collect_content_governance(
    origin: str,
    org_unit_id: int,
    modules: list,
    parent_parts: list[str],
    file_topics: list[dict],
    link_entries: list[dict],
) -> None:
    """Walk nested D2L modules to capture folder paths, downloadable files, and links/HTML pages."""
    for mod in modules or []:
        mod_title = sanitize_name(mod.get("Title") or f"Module_{mod.get('ModuleId', 'Unknown')}")
        current_parts = [*parent_parts, mod_title]
        rel_path = Path(*current_parts)

        for topic in mod.get("Topics") or []:
            topic_id = topic.get("TopicId")
            title = topic.get("Title") or f"topic_{topic_id}"
            type_id = topic.get("TypeIdentifier")
            url = topic.get("Url") or ""
            toc_last_modified = topic.get("LastModifiedDate") or topic.get("LastModified")

            if type_id == "File" and url:
                download_url = (
                    f"{origin}/d2l/le/content/{org_unit_id}/topics/files/download/{topic_id}/DirectFileTopicDownload"
                )
                file_topics.append({
                    "topic_id": topic_id,
                    "title": title,
                    "url": download_url,
                    "rel_dir": rel_path,
                    "module_path": " / ".join(current_parts),
                    "toc_last_modified": toc_last_modified,
                })
            else:
                link_entries.append({
                    "topic_id": topic_id,
                    "title": title,
                    "type": type_id or "Unknown",
                    "url": url,
                    "module_path": " / ".join(current_parts),
                })

        if mod.get("Modules"):
            collect_content_governance(
                origin,
                org_unit_id,
                mod["Modules"],
                current_parts,
                file_topics,
                link_entries,
            )


async def fetch_json_safe(api: APIRequestContext, url: str) -> tuple[int, dict | list | None]:
    resp = await api.get(url)
    if not resp.ok:
        return resp.status, None
    try:
        return resp.status, await resp.json()
    except Exception:
        return resp.status, None


# --------------------------------------------------------------------------------------
# Grade calculation
#
# D2L semantics that this module follows:
#   * /grades/categories/ returns category weights. Items inside a weighted category carry a
#     weight that is RELATIVE WITHIN THAT CATEGORY, not a percentage of the course.
#   * /grades/values/myGradeValues/ returns WeightedNumerator/WeightedDenominator, which are
#     D2L's own contribution numbers. For a category value they are already category_pct x
#     category_weight; for an uncategorised item they are pct x item_weight.
#   * Category values are computed by D2L over ALL items in the category with ungraded items
#     counted as zero, while ungraded uncategorised items are simply absent.
# So the course total is: sum(category weighted numerators) + sum(uncategorised weighted
# numerators), divided by the matching denominators. We reproduce that instead of guessing.
# --------------------------------------------------------------------------------------
GRADE_TYPE_NAMES = {
    1: "Numeric",
    2: "PassFail",
    3: "SelectBox",
    4: "Date",
    5: "Text",
    6: "Calculated",
    7: "Formula",
    8: "Category",
    9: "Category",
}
NUMERIC_GRADE_TYPES = {1, 6, 7}
WEIGHT_TOLERANCE = 0.5

ROLLUP_NAME_RE = re.compile(
    r"\b(sub ?total|total|overall|before final|final (grade|mark)|course (grade|mark)|term total|aggregate)\b",
    re.IGNORECASE,
)


def as_float(value) -> float | None:
    if value is None or value == "":
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def normalize_grade_type(raw) -> int | None:
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        return int(raw)
    key = str(raw).strip().lower().replace("_", "").replace(" ", "")
    mapping = {
        "numeric": 1,
        "passfail": 2,
        "selectbox": 3,
        "date": 4,
        "text": 5,
        "calculated": 6,
        "formula": 7,
        "category": 9,
    }
    if key in mapping:
        return mapping[key]
    try:
        return int(key)
    except ValueError:
        return None


def grade_type_name(raw) -> str:
    normalized = normalize_grade_type(raw)
    return GRADE_TYPE_NAMES.get(normalized, str(raw) if raw is not None else "Unknown")


def is_numeric_grade_type(raw) -> bool:
    return normalize_grade_type(raw) in NUMERIC_GRADE_TYPES


def letter_grade(pct: float | None) -> str:
    """Approximate UNB 4.0 letter scale (display only, not an official conversion)."""
    if pct is None:
        return "—"
    for threshold, letter in (
        (90, "A+"),
        (85, "A"),
        (80, "A-"),
        (77, "B+"),
        (73, "B"),
        (70, "B-"),
        (65, "C+"),
        (60, "C"),
        (50, "D"),
        (0, "F"),
    ):
        if pct >= threshold:
            return letter
    return "F"


def refresh_item_percentage(item: dict) -> float | None:
    """Recompute an item's percentage from points when available."""
    earned = as_float(item.get("points_earned"))
    possible = as_float(item.get("points_possible"))
    pct = as_float(item.get("percentage"))
    if earned is not None and possible not in (None, 0):
        pct = round(earned / possible * 100.0, 2)
    item["percentage"] = pct
    item["graded"] = pct is not None
    return pct


def parse_grade_value(val: dict) -> dict:
    earned = as_float(val.get("PointsNumerator"))
    possible = as_float(val.get("PointsDenominator"))
    return {
        "points_earned": earned,
        "points_possible": possible,
        "percentage": round(earned / possible * 100.0, 4) if (earned is not None and possible) else None,
        "weighted_numerator": as_float(val.get("WeightedNumerator")),
        "weighted_denominator": as_float(val.get("WeightedDenominator")),
        "displayed_grade": val.get("DisplayedGrade"),
        "graded": earned is not None,
        "comments": (val.get("Comments") or {}).get("Text"),
    }


def detect_weighting_mode(items: list[dict], categories: list[dict]) -> str:
    if any((as_float(cat.get("weight")) or 0) > 0 for cat in categories):
        return "weights"
    for item in items:
        if item.get("counts_toward_final", True) and (as_float(item.get("item_weight")) or 0) > 0:
            return "weights"
    return "points"


def is_rollup_item(item: dict, other_weight_total: float) -> bool:
    """
    Detect an aggregate/formula item that duplicates other items' weight.

    Example: CHEM 1046 has a Numeric item "Subtotal Before Final" with Weight 70 while the
    weighted categories plus the midterm already total 70. Counting it would double the course.
    """
    if item.get("category_id") not in (None, 0, "0"):
        return False
    weight = as_float(item.get("item_weight")) or 0.0
    if weight < 50 or not ROLLUP_NAME_RE.search(str(item.get("name") or "")):
        return False
    return abs(weight - other_weight_total) <= max(1.0, weight * 0.02)


def assign_effective_weights(course: dict) -> None:
    """Resolve each item's share of the course weight (or points) for display and totalling."""
    items = course.get("items") or []
    mode = course.get("weighting_mode") or "points"
    categories = course.get("categories") or []
    cat_by_id = {str(cat.get("id")): cat for cat in categories}
    warnings: list[str] = []
    course["weight_unit"] = "%" if mode == "weights" else "points"
    course["weight_warnings"] = []

    for item in items:
        item["effective_weight"] = 0.0

    counting = [it for it in items if it.get("counts_toward_final", True)]
    if mode != "weights":
        for item in counting:
            item["effective_weight"] = as_float(item.get("points_possible")) or 0.0
        return

    def weighted_category(item: dict) -> dict | None:
        cid = item.get("category_id")
        if cid in (None, 0, "0"):
            return None
        cat = cat_by_id.get(str(cid))
        if cat is None:
            return None
        if (as_float(cat.get("weight")) or 0) <= 0 or cat.get("exclude_from_final"):
            return None
        return cat

    allocated: set[int] = set()
    for cat in categories:
        cat_weight = as_float(cat.get("weight")) or 0.0
        if cat_weight <= 0 or cat.get("exclude_from_final"):
            continue
        group = [
            it
            for it in counting
            if str(it.get("category_id")) == str(cat.get("id")) and not it.get("planned")
        ]
        if not group:
            continue
        raw_weights = []
        for item in group:
            raw = as_float(item.get("item_weight"))
            if raw is None or raw <= 0:
                raw = as_float(item.get("points_possible")) or 0.0
            raw_weights.append((item, raw))
            allocated.add(id(item))
        total_raw = sum(raw for _, raw in raw_weights)
        if total_raw <= 0:
            for item, _ in raw_weights:
                item["effective_weight"] = round(cat_weight / len(raw_weights), 6)
            warnings.append(
                f"Category '{cat.get('name')}' has no item weights or max points; split its "
                f"{cat_weight:g}% evenly."
            )
        else:
            for item, raw in raw_weights:
                item["effective_weight"] = round(cat_weight * raw / total_raw, 6)

    # Everything else (uncategorised items and all planned what-if items) uses its own weight.
    for item in counting:
        if id(item) in allocated:
            continue
        weight = as_float(item.get("item_weight"))
        if weight is None or weight <= 0:
            weight = as_float(item.get("weighted_denominator"))
        if weight is None or weight <= 0:
            weight = as_float(item.get("points_possible"))
        item["effective_weight"] = round(weight or 0.0, 6)
        if not item["effective_weight"]:
            warnings.append(
                f"Item '{item.get('name')}' has no weight; it cannot affect the weighted total. "
                f"Give it a 'weight' in manual_grades.json or fix the D2L gradebook."
            )

    course["weight_warnings"] = list(dict.fromkeys(warnings))


def summarize_categories_from_items(items: list[dict]) -> list[dict]:
    """Category summary derived from items (used for points gradebooks)."""
    groups: dict[str, dict] = {}
    for item in items:
        if not item.get("counts_toward_final", True) or item.get("is_bonus") or item.get("planned"):
            continue
        name = item.get("category") or "Uncategorized"
        group = groups.setdefault(
            name,
            {
                "category": name,
                "category_weight": as_float(item.get("category_weight")),
                "weight_defined": 0.0,
                "weight_graded": 0.0,
                "weight_earned": 0.0,
                "item_count": 0,
                "graded_count": 0,
            },
        )
        item_cat_weight = as_float(item.get("category_weight"))
        if item_cat_weight is not None:
            if group["category_weight"] is None or item_cat_weight > group["category_weight"]:
                group["category_weight"] = item_cat_weight
        weight = as_float(item.get("effective_weight")) or 0.0
        pct = as_float(item.get("percentage"))
        group["item_count"] += 1
        group["weight_defined"] += weight
        if pct is not None:
            group["graded_count"] += 1
            group["weight_graded"] += weight
            group["weight_earned"] += (pct / 100.0) * weight

    summary = []
    for group in groups.values():
        pct = round(group["weight_earned"] / group["weight_graded"] * 100.0, 2) if group["weight_graded"] > 0 else None
        summary.append({
            **group,
            "percentage": pct,
            "weight_defined": round(group["weight_defined"], 2),
            "weight_graded": round(group["weight_graded"], 2),
            "weight_earned": round(group["weight_earned"], 2),
            "source": "items",
        })
    summary.sort(key=lambda g: (-(g["weight_defined"] or 0.0), g["category"] or ""))
    return summary


def compute_course_totals(course: dict) -> None:
    """Recompute standing, weight progress and projections from D2L's weighted values."""
    items = course.get("items") or []
    mode = course.get("weighting_mode") or "points"
    unit = course.get("weight_unit") or ("%" if mode == "weights" else "points")
    warnings = list(course.get("weight_warnings") or [])
    categories = course.get("categories") or []
    cat_by_id = {str(cat.get("id")): cat for cat in categories}
    counting = [it for it in items if it.get("counts_toward_final", True)]

    for item in items:
        pct = refresh_item_percentage(item)
        weight = as_float(item.get("effective_weight")) or 0.0
        item["weighted_possible"] = round(weight, 3) if weight else None
        item["weighted_earned"] = (
            round((pct / 100.0) * weight, 3)
            if pct is not None and weight
            else (0.0 if pct is not None else None)
        )

    course["invalid"] = False
    course["invalid_reason"] = None
    course["weight_unit"] = unit

    def weighted_category(item: dict) -> dict | None:
        cid = item.get("category_id")
        if cid in (None, 0, "0"):
            return None
        cat = cat_by_id.get(str(cid))
        if cat is None or (as_float(cat.get("weight")) or 0) <= 0 or cat.get("exclude_from_final"):
            return None
        return cat

    # ---------------------------------------------------------------- points gradebook
    if mode != "weights":
        defined = graded_weight = earned_weight = bonus_earned = 0.0
        graded_count = counted_items = 0
        for item in counting:
            weight = as_float(item.get("effective_weight")) or 0.0
            pct = as_float(item.get("percentage"))
            counted_items += 1
            if item.get("is_bonus"):
                if pct is not None:
                    bonus_earned += (pct / 100.0) * weight
                continue
            defined += weight
            if pct is not None:
                graded_weight += weight
                earned_weight += (pct / 100.0) * weight
                graded_count += 1

        total_earned = earned_weight + bonus_earned
        standing = round(total_earned / graded_weight * 100.0, 2) if graded_weight > 0 else None
        remaining = round(max(0.0, defined - graded_weight), 2)
        worst = round(total_earned / defined * 100.0, 2) if defined > 0 and graded_weight > 0 else standing
        best = round((total_earned + max(0.0, defined - graded_weight)) / defined * 100.0, 2) if defined > 0 else None
        planned = [it for it in counting if it.get("planned")]
        planned_weight = sum(as_float(it.get("effective_weight")) or 0.0 for it in planned)
        planned_earned = sum(
            (as_float(it.get("percentage")) or 0.0) / 100.0 * (as_float(it.get("effective_weight")) or 0.0)
            for it in planned
            if as_float(it.get("percentage")) is not None
        )
        neutral = (standing or 0.0) / 100.0
        expected = None
        if defined > 0:
            expected = round(
                (total_earned + planned_earned + neutral * max(0.0, defined - graded_weight - planned_weight))
                / defined * 100.0,
                2,
            )
        target = as_float(course.get("target_percentage"))
        needed = None
        if target is not None and defined > graded_weight:
            needed = round(
                ((target / 100.0) * defined - total_earned) / (defined - graded_weight) * 100.0, 2
            )

        course.update({
            "standing_percentage": standing,
            "letter_grade": letter_grade(standing),
            "weighted_points_earned": round(total_earned, 2) if graded_weight > 0 else None,
            "bonus_points_earned": round(bonus_earned, 3),
            "weight_completed_pct": round(graded_weight, 2),
            "weight_remaining_pct": remaining,
            "total_defined_weight_pct": round(defined, 2),
            "graded_item_count": graded_count,
            "item_count": counted_items,
            "projection": {
                "worst_case_pct": worst,
                "expected_pct": expected,
                "best_case_pct": best,
                "target_pct": target,
                "needed_for_target_pct": needed,
                "remaining_weight": remaining,
                "planned_weight": round(planned_weight, 2),
            },
            "category_summary": summarize_categories_from_items(items),
        })
        course["warnings"] = list(dict.fromkeys(warnings))
        return

    # ------------------------------------------------------------- weighted gradebook
    uncategorized = [it for it in counting if weighted_category(it) is None]
    defined_weight_raw = sum(
        as_float(cat.get("weight")) or 0.0
        for cat in categories
        if (as_float(cat.get("weight")) or 0) > 0 and not cat.get("exclude_from_final")
    )
    defined_weight_raw += sum(
        as_float(it.get("effective_weight")) or 0.0
        for it in uncategorized
        if not it.get("is_bonus") and not it.get("planned")
    )

    rollups = set()
    for item in uncategorized:
        if item.get("planned"):
            continue
        other_weight = defined_weight_raw - (as_float(item.get("effective_weight")) or 0.0)
        if is_rollup_item(item, other_weight):
            rollups.add(item.get("grade_object_id"))
            item["excluded_rollup"] = True
            item["effective_weight"] = 0.0
            item["weighted_earned"] = None
            item["weighted_possible"] = None
            warnings.append(
                f"Ignored aggregate grade item '{item.get('name')}' — its weight duplicates the other "
                f"items/categories (likely a 'subtotal' or formula item)."
            )

    units: list[dict] = []
    category_summary: list[dict] = []
    excluded_ungraded_weight = 0.0
    excluded_ungraded_count = 0
    for cat in categories:
        cat_weight = as_float(cat.get("weight")) or 0.0
        if cat_weight <= 0 or cat.get("exclude_from_final"):
            continue
        group = [
            it
            for it in counting
            if str(it.get("category_id")) == str(cat.get("id")) and not it.get("planned")
        ]
        if not group:
            continue
        if cat.get("drop_lowest") or cat.get("drop_highest"):
            warnings.append(
                f"Category '{cat.get('name')}' has drop rules that the API does not expose; computed from "
                f"the visible items without dropping any."
            )

        # Only graded items contribute. Ungraded items (including D2L's implicit zeros) are
        # treated as remaining work, unless the user explicitly entered a 0 for them.
        earned = 0.0
        possible = 0.0
        graded_items = 0
        for item in group:
            eff = as_float(item.get("effective_weight")) or 0.0
            pct = as_float(item.get("percentage"))
            if pct is None:
                if not item.get("is_bonus"):
                    excluded_ungraded_weight += eff
                excluded_ungraded_count += 1
                continue
            graded_items += 1
            earned += (pct / 100.0) * eff
            if not item.get("is_bonus"):
                possible += eff

        pct = round(earned / possible * 100.0, 2) if possible > 0 else None
        if possible > 0:
            units.append({
                "kind": "category",
                "name": cat.get("name"),
                "category": cat,
                "weight": cat_weight,
                "possible": possible,
                "earned": earned,
                "graded": True,
                "percentage": pct,
                "bonus": False,
            })
        else:
            units.append({
                "kind": "category",
                "name": cat.get("name"),
                "category": cat,
                "weight": cat_weight,
                "possible": 0.0,
                "earned": 0.0,
                "graded": False,
                "percentage": None,
                "bonus": False,
            })
        category_summary.append({
            "category": cat.get("name"),
            "category_weight": cat_weight,
            "weight_defined": round(cat_weight, 2),
            "weight_graded": round(possible, 2),
            "weight_earned": round(earned, 2),
            "percentage": pct,
            "item_count": len(group),
            "graded_count": graded_items,
            "source": "items",
        })

    bonus_earned = 0.0
    uncat_defined = uncat_graded = uncat_earned = 0.0
    uncat_items = 0
    uncat_graded_items = 0
    for item in uncategorized:
        if item.get("grade_object_id") in rollups or item.get("planned"):
            continue
        eff = as_float(item.get("effective_weight")) or 0.0
        pct = as_float(item.get("percentage"))
        if item.get("is_bonus"):
            if pct is not None and eff:
                bonus_earned += (pct / 100.0) * eff
            continue
        if eff <= 0:
            continue
        graded = pct is not None
        if not graded:
            excluded_ungraded_weight += eff
            excluded_ungraded_count += 1
        possible = eff if graded else 0.0
        earned = (pct or 0.0) / 100.0 * eff if graded else 0.0
        units.append({
            "kind": "item",
            "name": item.get("name"),
            "item": item,
            "weight": eff,
            "possible": possible,
            "earned": earned or 0.0,
            "graded": graded,
            "percentage": pct,
            "bonus": False,
        })
        uncat_defined += eff
        uncat_items += 1
        if graded:
            uncat_graded += possible
            uncat_earned += earned or 0.0
            uncat_graded_items += 1

    if uncat_items:
        category_summary.append({
            "category": "Uncategorized",
            "category_weight": None,
            "weight_defined": round(uncat_defined, 2),
            "weight_graded": round(uncat_graded, 2),
            "weight_earned": round(uncat_earned, 2),
            "percentage": round(uncat_earned / uncat_graded * 100.0, 2) if uncat_graded > 0 else None,
            "item_count": uncat_items,
            "graded_count": uncat_graded_items,
            "source": "d2l",
        })
    category_summary.sort(key=lambda g: (-(g["weight_defined"] or 0.0), g["category"] or ""))

    defined = sum(unit["weight"] for unit in units)
    graded_weight = sum(unit["possible"] for unit in units if unit["graded"])
    earned_weight = sum(unit["earned"] for unit in units if unit["graded"]) + bonus_earned

    planned = [it for it in uncategorized if it.get("planned")]
    planned_weight = sum(as_float(it.get("effective_weight")) or 0.0 for it in planned)
    planned_scored = [it for it in planned if as_float(it.get("percentage")) is not None]
    planned_earned = sum(
        (as_float(it.get("percentage")) or 0.0) / 100.0 * (as_float(it.get("effective_weight")) or 0.0)
        for it in planned_scored
    )

    graded_count = sum(1 for it in counting if as_float(it.get("percentage")) is not None and not it.get("planned"))
    counted_items = len(counting)

    invalid = defined > 100.0 + WEIGHT_TOLERANCE or graded_weight > 100.0 + WEIGHT_TOLERANCE
    if invalid:
        reason = (
            f"Defined weights total {defined:.2f}% (>100%) after removing aggregate items. "
            f"The D2L gradebook and/or manual entries are inconsistent, so this course's result is "
            f"suppressed rather than shown incorrectly."
        )
        warnings.append(reason)
        course.update({
            "standing_percentage": None,
            "letter_grade": "—",
            "weighted_points_earned": None,
            "bonus_points_earned": None,
            "weight_completed_pct": None,
            "weight_remaining_pct": None,
            "total_defined_weight_pct": None,
            "defined_weight_raw_pct": round(defined, 2),
            "graded_item_count": graded_count,
            "item_count": counted_items,
            "invalid": True,
            "invalid_reason": reason,
            "projection": {
                "worst_case_pct": None,
                "expected_pct": None,
                "best_case_pct": None,
                "target_pct": as_float(course.get("target_percentage")),
                "needed_for_target_pct": None,
                "remaining_weight": None,
                "planned_weight": round(planned_weight, 2),
            },
            "category_summary": category_summary,
        })
        course["warnings"] = list(dict.fromkeys(warnings))
        return

    total_earned = earned_weight
    standing = round(total_earned / graded_weight * 100.0, 2) if graded_weight > 0 else None
    remaining = round(max(0.0, 100.0 - graded_weight), 2)
    worst = round(total_earned, 2) if graded_weight > 0 else standing
    best = round(total_earned + remaining, 2) if graded_weight > 0 else None
    neutral = (standing or 0.0) / 100.0
    unplanned_remaining = max(0.0, remaining - planned_weight)
    expected = (
        round(total_earned + planned_earned + neutral * unplanned_remaining, 2)
        if graded_weight > 0
        else None
    )
    if excluded_ungraded_count:
        warnings.append(
            f"Excluded {excluded_ungraded_count} ungraded item(s) worth {excluded_ungraded_weight:.2f}% "
            f"from the current standing; they count as remaining work, not as zeros. Add a manual override "
            f"with \"points_earned\": 0 (or a manual item worth 0) to count one as zero."
        )
    if planned_weight > remaining:
        warnings.append(
            f"Planned what-if items total {planned_weight:.2f}% but only {remaining:.2f}% of the course "
            f"weight is still ungraded; projections cap behaviour at that remaining weight."
        )

    target = as_float(course.get("target_percentage"))
    needed = None
    if target is not None and remaining > 0:
        needed = round((target - total_earned) / remaining * 100.0, 2)

    course.update({
        "standing_percentage": standing,
        "letter_grade": letter_grade(standing),
        "weighted_points_earned": round(total_earned, 2) if graded_weight > 0 else None,
        "bonus_points_earned": round(bonus_earned, 3),
        "weight_completed_pct": round(graded_weight, 2),
        "weight_remaining_pct": remaining,
        "total_defined_weight_pct": round(defined, 2),
        "defined_weight_raw_pct": round(defined, 2),
        "graded_item_count": graded_count,
        "item_count": counted_items,
        "invalid": False,
        "invalid_reason": None,
        "projection": {
            "worst_case_pct": worst,
            "expected_pct": expected,
            "best_case_pct": best,
            "target_pct": target,
            "needed_for_target_pct": needed,
            "remaining_weight": remaining,
            "planned_weight": round(planned_weight, 2),
        },
        "category_summary": category_summary,
    })
    course["warnings"] = list(dict.fromkeys(warnings))


def build_course_grades(
    org_id: int,
    course_name: str,
    objs_data,
    cats_data,
    vals_data,
    statuses: dict | None = None,
    final_data=None,
) -> dict:
    """Pure builder: turns raw Valence grade payloads into one course grade record."""
    categories_by_id: dict[int, dict] = {}
    for cat in cats_data if isinstance(cats_data, list) else []:
        cid = cat.get("Id")
        if cid is None:
            continue
        categories_by_id[int(cid)] = {
            "id": int(cid),
            "name": cat.get("Name"),
            "weight": as_float(cat.get("Weight")),
            "max_points": as_float(cat.get("MaxPoints")),
            "drop_lowest": int(cat.get("NumberOfLowestToDrop") or 0),
            "drop_highest": int(cat.get("NumberOfHighestToDrop") or 0),
            "exclude_from_final": bool(cat.get("ExcludeFromFinalGrade")),
            "value": None,
            "source": "d2l",
        }

    values_by_id: dict[int, dict] = {}
    for val in vals_data if isinstance(vals_data, list) else []:
        oid = val.get("GradeObjectIdentifier")
        if oid is None:
            continue
        parsed = parse_grade_value(val)
        oid = int(oid)
        if oid in categories_by_id:
            categories_by_id[oid]["value"] = parsed
        else:
            values_by_id[oid] = parsed

    objects_by_id: dict[int, dict] = {}
    for obj in objs_data if isinstance(objs_data, list) else []:
        oid = obj.get("Id")
        if oid is not None:
            objects_by_id[int(oid)] = obj

    items = []
    for oid in sorted(set(objects_by_id) | set(values_by_id)):
        obj = objects_by_id.get(oid) or {}
        val = values_by_id.get(oid) or {}
        raw_type = obj.get("GradeType", val.get("GradeObjectType"))
        type_known = normalize_grade_type(raw_type) is not None
        numeric = is_numeric_grade_type(raw_type) or (not type_known and val.get("points_earned") is not None)

        cat_id = obj.get("CategoryId")
        if cat_id in (0, "0", None):
            cat_id = None
        else:
            cat_id = int(cat_id)
        cat = categories_by_id.get(cat_id) if cat_id is not None else None

        item = {
            "grade_object_id": oid,
            "name": obj.get("Name") or val.get("displayed_grade") or f"Item_{oid}",
            "type_id": normalize_grade_type(raw_type),
            "type_name": grade_type_name(raw_type),
            "category_id": cat_id,
            "category": (cat or {}).get("name"),
            "category_weight": (cat or {}).get("weight"),
            "item_weight": as_float(obj.get("Weight")) if numeric else None,
            "points_earned": as_float(val.get("points_earned")),
            "points_possible": as_float(val.get("points_possible"))
            if as_float(val.get("points_possible")) not in (None, 0)
            else as_float(obj.get("MaxPoints")),
            "weighted_numerator": as_float(val.get("weighted_numerator")),
            "weighted_denominator": as_float(val.get("weighted_denominator")),
            "counts_toward_final": numeric and not bool(obj.get("ExcludeFromFinalGradeCalculation")),
            "is_bonus": bool(obj.get("IsBonus")),
            "planned": False,
            "source": "d2l",
            "displayed_grade": val.get("displayed_grade"),
            "comments": val.get("comments"),
            "delta_percentage": None,
        }
        refresh_item_percentage(item)
        items.append(item)

    final_grade = None
    if isinstance(final_data, dict):
        f_num = as_float(final_data.get("PointsNumerator"))
        f_den = as_float(final_data.get("PointsDenominator"))
        final_grade = {
            "displayed_grade": final_data.get("DisplayedGrade"),
            "points_earned": f_num,
            "points_possible": f_den,
            "percentage": round(f_num / f_den * 100.0, 2) if (f_num is not None and f_den) else None,
        }

    course = {
        "org_unit_id": org_id,
        "course_name": course_name,
        "weighting_mode": detect_weighting_mode(items, list(categories_by_id.values())),
        "weight_unit": "points",
        "api_statuses": statuses or {},
        "final_grade": final_grade,
        "d2l_final_percentage": (final_grade or {}).get("percentage"),
        "categories": list(categories_by_id.values()),
        "items": items,
        "warnings": [],
        "target_percentage": DEFAULT_TARGET_PCT,
        "manual_entry_count": 0,
        "invalid": False,
        "invalid_reason": None,
    }
    assign_effective_weights(course)
    compute_course_totals(course)
    return course


async def fetch_course_grades(api: APIRequestContext, origin: str, org_id: int, course_name: str) -> dict:
    base = f"{origin}/d2l/api/le/{LE_API_VERSION}/{org_id}/grades"

    (
        (vals_status, vals_data),
        (objs_status, objs_data),
        (cats_status, cats_data),
        (final_status, final_data),
    ) = await asyncio.gather(
        fetch_json_safe(api, f"{base}/values/myGradeValues/"),
        fetch_json_safe(api, f"{base}/"),
        fetch_json_safe(api, f"{base}/categories/"),
        fetch_json_safe(api, f"{base}/final/values/myGradeValue"),
    )

    return build_course_grades(
        org_id,
        course_name,
        objs_data,
        cats_data,
        vals_data,
        statuses={
            "values": vals_status,
            "objects": objs_status,
            "categories": cats_status,
            "final": final_status,
        },
        final_data=final_data,
    )


# --------------------------------------------------------------------------------------
# Manual grade entries (items that never make it into D2L)
# --------------------------------------------------------------------------------------
MANUAL_GRADES_PATH = GRADES_DIR / "manual_grades.json"


def slugify_id(text: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", str(text).lower()).strip("-")
    return slug or "item"


def load_manual_grades(path: Path) -> dict:
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
        if isinstance(data, dict):
            return data
        print(f"[WARN] {path} must contain a JSON object; ignoring manual entries.")
    except Exception as exc:
        print(f"[WARN] Could not parse {path}: {exc}")
    return {}


def manual_config_for_course(manual: dict, course: dict) -> dict:
    courses_cfg = manual.get("courses") or {}
    if not isinstance(courses_cfg, dict):
        return {}
    org_key = str(course.get("org_unit_id"))
    name = str(course.get("course_name") or "")
    for key in (org_key, name, name.lower()):
        if key in courses_cfg:
            return courses_cfg.get(key) or {}
    for key, cfg in courses_cfg.items():
        if str(key).strip().lower() == name.strip().lower():
            return cfg or {}
    return {}


MANUAL_ITEM_FIELDS = {
    "name",
    "category",
    "category_weight",
    "weight",
    "item_weight",
    "points_earned",
    "points_possible",
    "percentage",
    "is_bonus",
    "counts_toward_final",
    "planned",
    "displayed_grade",
    "comments",
}


def find_grade_item(course: dict, key: str) -> dict | None:
    key_str = str(key)
    for item in course.get("items") or []:
        if str(item.get("grade_object_id")) == key_str:
            return item
    for item in course.get("items") or []:
        if str(item.get("name") or "").strip().lower() == key_str.strip().lower():
            return item
    return None


def find_category(course: dict, name: str) -> dict | None:
    wanted = str(name or "").strip().lower()
    if not wanted:
        return None
    for cat in course.get("categories") or []:
        if str(cat.get("name") or "").strip().lower() == wanted:
            return cat
    return None


def make_manual_category(course: dict, name: str, weight: float | None) -> dict:
    cat = {
        "id": f"manual-cat::{slugify_id(name)}",
        "name": name,
        "weight": weight,
        "max_points": None,
        "drop_lowest": 0,
        "drop_highest": 0,
        "exclude_from_final": False,
        "value": None,
        "source": "manual",
    }
    course.setdefault("categories", []).append(cat)
    return cat


def build_manual_item(entry: dict, course: dict) -> dict:
    name = str(entry.get("name") or "Manual item").strip()
    earned = as_float(entry.get("points_earned"))
    possible = as_float(entry.get("points_possible"))
    pct = as_float(entry.get("percentage"))
    if pct is None and earned is not None and possible not in (None, 0):
        pct = round(earned / possible * 100.0, 2)

    item = {
        "grade_object_id": f"manual::{course.get('org_unit_id')}::{slugify_id(name)}",
        "name": name,
        "type_id": None,
        "type_name": "Manual",
        "category_id": None,
        "category": entry.get("category"),
        "category_weight": as_float(entry.get("category_weight")),
        "item_weight": as_float(entry.get("weight", entry.get("item_weight"))),
        "points_earned": earned,
        "points_possible": possible,
        "weighted_numerator": None,
        "weighted_denominator": None,
        "percentage": pct,
        "counts_toward_final": bool(entry.get("counts_toward_final", True)),
        "is_bonus": bool(entry.get("is_bonus", False)),
        "planned": bool(entry.get("planned", False)),
        "source": "manual",
        "displayed_grade": entry.get("displayed_grade"),
        "comments": entry.get("comments"),
        "delta_percentage": None,
    }
    refresh_item_percentage(item)
    return item


def apply_manual_grades(courses: list[dict], manual: dict, default_target: float = DEFAULT_TARGET_PCT) -> None:
    """Merge manual items/overrides into fetched courses and recompute all totals."""
    top_target = as_float(manual.get("default_target_percentage")) if manual else None
    target_default = top_target if top_target is not None else default_target

    for course in courses:
        cfg = manual_config_for_course(manual, course) if manual else {}
        course["target_percentage"] = as_float(cfg.get("target_percentage", target_default))
        course["manual_entry_count"] = 0

        if not cfg:
            assign_effective_weights(course)
            compute_course_totals(course)
            continue

        if cfg.get("weighting_mode") in {"weights", "points"}:
            course["weighting_mode"] = cfg["weighting_mode"]

        applied = 0
        for key, patch in (cfg.get("overrides") or {}).items():
            if not isinstance(patch, dict):
                continue
            item = find_grade_item(course, key)
            if item is None:
                print(f"[MANUAL] {course['course_name']}: override target '{key}' not found, skipped.")
                continue
            for field, value in patch.items():
                if field not in MANUAL_ITEM_FIELDS:
                    continue
                if field in {"weight", "item_weight"}:
                    item["item_weight"] = as_float(value)
                elif field in {"category_weight", "points_earned", "points_possible", "percentage"}:
                    item[field] = as_float(value)
                elif field in {"is_bonus", "counts_toward_final", "planned"}:
                    item[field] = bool(value)
                elif field == "name":
                    item["name"] = str(value)
                else:
                    item[field] = value
            # An explicit percentage override wins unless the patch also sets points.
            if "percentage" in patch and not ({"points_earned", "points_possible"} & set(patch)):
                possible = as_float(item.get("points_possible"))
                pct = as_float(patch.get("percentage"))
                if possible not in (None, 0) and pct is not None:
                    item["points_earned"] = round(pct / 100.0 * possible, 2)
            refresh_item_percentage(item)
            item["source"] = "manual-override"
            applied += 1

        for entry in cfg.get("items") or []:
            if not isinstance(entry, dict):
                continue
            item = build_manual_item(entry, course)
            cat = find_category(course, item.get("category") or "")
            if cat is None and item.get("category") and as_float(entry.get("category_weight")) is not None:
                cat = make_manual_category(course, item["category"], as_float(entry.get("category_weight")))
            # What-if items are always standalone remaining work, never part of a real category.
            if cat is not None and not item.get("planned"):
                item["category_id"] = cat["id"]
                item["category_weight"] = cat.get("weight")
            else:
                item["category_id"] = None
            course.setdefault("items", []).append(item)
            applied += 1

        category_weights = cfg.get("category_weights") or {}
        if isinstance(category_weights, dict) and category_weights:
            for name, weight in category_weights.items():
                weight = as_float(weight)
                if weight is None:
                    continue
                cat = find_category(course, name)
                if cat is None:
                    cat = make_manual_category(course, str(name), weight)
                # Changing a category weight just rescales its contribution; item shares are
                # recomputed from the new weight, so nothing else is needed here.
                cat["weight"] = weight
                wanted = str(name).strip().lower()
                for item in course.get("items") or []:
                    if str(item.get("category") or "").strip().lower() == wanted:
                        item["category_weight"] = weight
                        item["category_id"] = cat["id"]

        course["manual_entry_count"] = applied
        assign_effective_weights(course)
        compute_course_totals(course)
        if applied:
            print(f"[MANUAL] {course['course_name']}: merged {applied} manual entr{'y' if applied == 1 else 'ies'}.")

    known_keys = {str(c.get("org_unit_id")) for c in courses} | {
        str(c.get("course_name") or "") for c in courses
    } | {str(c.get("course_name") or "").lower() for c in courses}
    for key in (manual.get("courses") or {}) if isinstance(manual.get("courses"), dict) else {}:
        if str(key) not in known_keys and str(key).lower() not in known_keys:
            print(f"[MANUAL] Course entry '{key}' did not match any active course; ignored.")


def find_manual_key(courses_cfg: dict, course: dict) -> str | None:
    """Find the key a course already uses in manual_grades.json (id, name, or case-insensitive name)."""
    if not isinstance(courses_cfg, dict):
        return None
    org_key = str(course.get("org_unit_id"))
    name = str(course.get("course_name") or "")
    if org_key in courses_cfg:
        return org_key
    if name in courses_cfg:
        return name
    for key in courses_cfg:
        if str(key).strip().lower() == name.strip().lower():
            return key
    return None


MANUAL_HELP = [
    "Edit this file freely; it is refreshed each run but your targets/items/overrides are kept.",
    "'target_percentage' (or 'default_target_percentage') sets the grade the projection aims for.",
    "To add work that is not in D2L, copy '_example_item' into this course's 'items' array and edit it.",
    "Count a missing submission as zero with overrides: {\"Exact item name\": {\"points_earned\": 0}}.",
    "In a weighted course, 'weight' is the item's course weight (or its share inside 'category').",
    "Keys starting with '_' are informational and ignored.",
]


def build_course_manual_entry(course: dict) -> dict:
    """Build one compact course block with a single copy-paste example."""
    items = course.get("items") or []
    mode = course.get("weighting_mode") or "points"

    example = {
        "name": "Example: assignment or midterm (edit me)",
        "points_earned": 9,
        "points_possible": 10,
    }
    if mode == "weights":
        category = next(
            (
                cat
                for cat in course.get("categories") or []
                if (as_float(cat.get("weight")) or 0) > 0 and not cat.get("exclude_from_final")
            ),
            None,
        )
        if category is not None:
            cat_items = [
                it
                for it in items
                if str(it.get("category_id")) == str(category.get("id")) and not it.get("planned")
            ]
            raw = [as_float(it.get("item_weight")) for it in cat_items if as_float(it.get("item_weight"))]
            example["category"] = category.get("name")
            example["weight"] = raw[0] if raw else 10
        else:
            example["weight"] = 10

    return {
        "_course": course.get("course_name"),
        "target_percentage": DEFAULT_TARGET_PCT,
        "items": [],
        "overrides": {},
        "category_weights": {},
        "_example_item": example,
    }


def build_manual_payload(courses: list[dict]) -> dict:
    payload = {
        "_help": list(MANUAL_HELP),
        "default_target_percentage": DEFAULT_TARGET_PCT,
        "courses": {},
    }
    for course in courses:
        payload["courses"][str(course.get("org_unit_id"))] = build_course_manual_entry(course)
    return payload


def write_manual_grades_template(courses: list[dict], path: Path) -> None:
    """Write a reference copy of the manual-grades schema (manual_grades.example.json)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(build_manual_payload(courses), indent=2), encoding="utf-8")


MANUAL_META_KEYS = {"_course", "_example_item"}


def ensure_manual_grades_file(courses: list[dict], path: Path) -> tuple[bool, bool]:
    """
    Create manual_grades.json if missing, otherwise add any new courses and refresh the
    informational '_' fields. User values (targets, items, overrides, category_weights) are kept.
    Returns (created, changed).
    """
    created = not path.exists()
    if created:
        payload = build_manual_payload(courses)
    else:
        payload = load_manual_grades(path)
        if not isinstance(payload, dict) or not payload:
            print(f"[MANUAL] {path} is empty or invalid; leaving it untouched. Fix or delete it.")
            return False, False

    courses_cfg = payload.get("courses")
    if not isinstance(courses_cfg, dict):
        courses_cfg = {}
        payload["courses"] = courses_cfg
    payload.setdefault("default_target_percentage", DEFAULT_TARGET_PCT)
    if not isinstance(payload.get("_help"), list):
        payload["_help"] = list(MANUAL_HELP)

    for course in courses:
        fresh = build_course_manual_entry(course)
        key = find_manual_key(courses_cfg, course)
        if key is None:
            courses_cfg[str(course.get("org_unit_id"))] = fresh
            continue
        block = courses_cfg.get(key)
        if not isinstance(block, dict):
            block = {}
        for stale_key in [k for k in block if str(k).startswith("_") and k not in MANUAL_META_KEYS]:
            del block[stale_key]
        for meta_key, value in fresh.items():
            if meta_key.startswith("_"):
                block[meta_key] = value
        block.setdefault("target_percentage", fresh["target_percentage"])
        block.setdefault("items", [])
        block.setdefault("overrides", {})
        block.setdefault("category_weights", {})
        courses_cfg[key] = block

    serialized = json.dumps(payload, indent=2)
    if created or not path.exists() or path.read_text(encoding="utf-8-sig").strip() != serialized.strip():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(serialized, encoding="utf-8")
        return created, True
    return False, False

def load_previous_snapshot() -> dict | None:
    """Load the latest archived grades snapshot from grades/history for delta computation."""
    if not GRADES_HISTORY_DIR.exists():
        return None
    snapshots = sorted(GRADES_HISTORY_DIR.glob("*.json"))
    if not snapshots:
        return None
    try:
        return json.loads(snapshots[-1].read_text(encoding="utf-8"))
    except Exception:
        return None


def enrich_grade_intelligence(current_courses: list[dict], prev_snapshot: dict | None) -> list[dict]:
    """Attach score deltas against the prior snapshot and flag item-level changes."""
    prev_version = prev_snapshot.get("grade_formula_version") if isinstance(prev_snapshot, dict) else None
    prev_by_org = {}
    if isinstance(prev_snapshot, dict):
        for c in prev_snapshot.get("courses") or []:
            if c.get("org_unit_id") is not None:
                prev_by_org[c["org_unit_id"]] = c

    enriched = []
    for course in current_courses:
        org_id = course["org_unit_id"]
        prev_course = prev_by_org.get(org_id)
        prev_standing = prev_course.get("standing_percentage") if isinstance(prev_course, dict) else None
        if prev_version != GRADE_FORMULA_VERSION:
            # Snapshot generated with an older/different standing formula: skip the course-level
            # delta for one run instead of showing a misleading jump.
            prev_standing = None
        curr_standing = course.get("standing_percentage")

        standing_delta = None
        if curr_standing is not None and prev_standing is not None:
            standing_delta = round(curr_standing - prev_standing, 2)

        prev_items_by_id = {
            it["grade_object_id"]: it
            for it in ((prev_course or {}).get("items") or [])
            if "grade_object_id" in it
        }

        changed_items = []
        for item in course.get("items") or []:
            p_item = prev_items_by_id.get(item["grade_object_id"])
            item_delta_pct = None
            if p_item and item.get("percentage") is not None and p_item.get("percentage") is not None:
                diff = round(item["percentage"] - p_item["percentage"], 2)
                if diff != 0:
                    item_delta_pct = diff
                    changed_items.append({
                        "name": item["name"],
                        "prev_pct": p_item["percentage"],
                        "curr_pct": item["percentage"],
                        "delta_pct": diff,
                    })
            elif p_item is None and item.get("points_earned") is not None:
                changed_items.append({
                    "name": item["name"],
                    "prev_pct": None,
                    "curr_pct": item.get("percentage"),
                    "delta_pct": None,
                })
            item["delta_percentage"] = item_delta_pct

        course["previous_standing_percentage"] = prev_standing
        course["standing_delta"] = standing_delta
        course["changed_items"] = changed_items
        enriched.append(course)

    return enriched


def export_grades_csv(courses_grades: list[dict], out_path: Path) -> None:
    """Export flattened grade records with course and item weights to a standard CSV file."""
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with out_path.open("w", newline="", encoding="utf-8-sig") as f:
        writer = csv.DictWriter(f, fieldnames=CSV_FIELDNAMES, extrasaction="ignore")
        writer.writeheader()

        for course in courses_grades:
            items = course.get("items") or []
            projection = course.get("projection") or {}
            cat_avg = {
                c.get("category"): c.get("percentage")
                for c in (course.get("category_summary") or [])
            }
            course_row = {
                "org_unit_id": course.get("org_unit_id"),
                "course_name": course.get("course_name"),
                "course_standing_pct": course.get("standing_percentage"),
                "course_standing_delta_pct": course.get("standing_delta"),
                "course_d2l_final_pct": course.get("d2l_final_percentage"),
                "course_invalid": course.get("invalid"),
                "course_invalid_reason": course.get("invalid_reason"),
                "course_defined_weight_raw_pct": course.get("defined_weight_raw_pct"),
                "course_weighting_mode": course.get("weighting_mode"),
                "course_weight_completed_pct": course.get("weight_completed_pct"),
                "course_weight_remaining_pct": course.get("weight_remaining_pct"),
                "course_projection_worst_pct": projection.get("worst_case_pct"),
                "course_projection_expected_pct": projection.get("expected_pct"),
                "course_projection_best_pct": projection.get("best_case_pct"),
                "course_target_pct": course.get("target_percentage"),
                "course_needed_for_target_pct": projection.get("needed_for_target_pct"),
            }

            if not items:
                writer.writerow({**course_row, "item_name": "(No grade items)"})
                continue

            for item in items:
                writer.writerow({
                    **course_row,
                    "grade_object_id": item.get("grade_object_id"),
                    "category": item.get("category"),
                    "category_weight_pct": item.get("category_weight"),
                    "category_avg_pct": cat_avg.get(item.get("category")),
                    "item_name": item.get("name"),
                    "item_weight": item.get("effective_weight"),
                    "weight_unit": course.get("weight_unit"),
                    "points_earned": item.get("points_earned"),
                    "points_possible": item.get("points_possible"),
                    "percentage": item.get("percentage"),
                    "delta_percentage": item.get("delta_percentage"),
                    "weighted_earned": item.get("weighted_earned"),
                    "weighted_possible": item.get("weighted_possible"),
                    "counts_toward_final": item.get("counts_toward_final"),
                    "is_bonus": item.get("is_bonus"),
                    "planned": item.get("planned"),
                    "source": item.get("source", "d2l"),
                    "displayed_grade": item.get("displayed_grade"),
                    "comments": item.get("comments"),
                })


# --------------------------------------------------------------------------------------
# Dashboard rendering
# --------------------------------------------------------------------------------------
DASH_BG = "#0B1220"
DASH_PANEL = "#16203A"
DASH_PANEL_ALT = "#1B2742"
DASH_BORDER = "#2C3A57"
DASH_TEXT = "#E2E8F0"
DASH_MUTED = "#93A3BC"
DASH_ACCENT = "#38BDF8"
DASH_GOOD = "#10B981"
DASH_WARN = "#F59E0B"
DASH_BAD = "#EF4444"
DASH_BONUS = "#A78BFA"


def standing_color(pct: float | None) -> str:
    if pct is None:
        return "#475569"
    if pct >= 80:
        return DASH_GOOD
    if pct >= 70:
        return DASH_ACCENT
    if pct >= 60:
        return DASH_WARN
    return DASH_BAD


def clip_text(value, limit: int) -> str:
    text = str(value if value is not None else "—")
    return text if len(text) <= limit else text[: max(1, limit - 1)] + "…"


def fmt_pct(value, digits: int = 2, missing: str = "—") -> str:
    number = as_float(value)
    return f"{number:.{digits}f}%" if number is not None else missing


def fmt_weight(value, unit: str = "%", digits: int = 1, missing: str = "—") -> str:
    number = as_float(value)
    if number is None:
        return missing
    return f"{number:.{digits}f}%" if unit == "%" else f"{number:.{digits}f} pts"


def style_panel(ax, title: str | None = None) -> None:
    ax.set_facecolor(DASH_PANEL)
    ax.tick_params(colors=DASH_TEXT, labelsize=8.6)
    for spine in ("top", "right"):
        ax.spines[spine].set_visible(False)
    for spine in ("bottom", "left"):
        ax.spines[spine].set_color(DASH_BORDER)
    if title:
        ax.set_title(title, loc="left", color=DASH_TEXT, fontsize=10.5, fontweight="bold", pad=9)


def style_table(table, header_color: str = DASH_ACCENT, row_height: float = 0.055) -> None:
    table.auto_set_font_size(False)
    table.set_fontsize(8.0)
    for (row_idx, _col_idx), cell in table.get_celld().items():
        cell.set_edgecolor(DASH_BORDER)
        cell.set_linewidth(0.6)
        cell.set_height(row_height)
        if row_idx == 0:
            cell.set_facecolor(DASH_PANEL_ALT)
            cell.set_text_props(color=header_color, fontweight="bold")
        else:
            cell.set_facecolor(DASH_PANEL if row_idx % 2 else DASH_BG)
            cell.set_text_props(color=DASH_TEXT)


def empty_note(ax, message: str) -> None:
    ax.axis("off")
    ax.text(0.5, 0.5, message, ha="center", va="center", color=DASH_MUTED, fontsize=10, transform=ax.transAxes)


def draw_overview_page(courses: list[dict], generated_at: str) -> "plt.Figure":
    fig = plt.figure(figsize=(13.33, 8.2), dpi=120)
    fig.patch.set_facecolor(DASH_BG)

    standings = [as_float(c.get("standing_percentage")) for c in courses]
    known = [s for s in standings if s is not None]
    average = round(sum(known) / len(known), 2) if known else None
    graded_items = sum(c.get("graded_item_count") or 0 for c in courses)

    fig.suptitle("D2L Grade Intelligence Dashboard", fontsize=18, fontweight="bold", color="#F8FAFC", y=0.965)
    fig.text(
        0.5,
        0.918,
        f"{len(courses)} active course(s) · {graded_items} graded item(s) · average standing "
        f"{fmt_pct(average)} ({letter_grade(average)}) · snapshot {generated_at}",
        ha="center",
        fontsize=9.5,
        color=DASH_MUTED,
    )

    gs = fig.add_gridspec(
        3,
        2,
        height_ratios=[1.55, 0.12, 1.0],
        width_ratios=[1.3, 1.0],
        hspace=0.30,
        wspace=0.22,
        left=0.235,
        right=0.965,
        top=0.86,
        bottom=0.075,
    )
    ax_bar = fig.add_subplot(gs[0, 0])
    ax_weight = fig.add_subplot(gs[0, 1])
    ax_key = fig.add_subplot(gs[1, :])
    ax_needed = fig.add_subplot(gs[2, 0])
    ax_changes = fig.add_subplot(gs[2, 1])
    ax_key.set_facecolor(DASH_BG)
    ax_key.axis("off")

    ordered = list(reversed(courses)) if courses else []
    y_pos = list(range(len(ordered)))
    labels = [clip_text(c.get("course_name"), 30) for c in ordered]
    values = [as_float(c.get("standing_percentage")) for c in ordered]

    if not ordered:
        empty_note(ax_bar, "No active courses discovered.")
        empty_note(ax_weight, "")
        empty_note(ax_needed, "")
        empty_note(ax_changes, "")
        return fig
    # --- Course standing -----------------------------------------------------------------
    style_panel(ax_bar, "Course Standing & Snapshot Delta")
    ax_bar.set_xlim(0, 108)
    ax_bar.set_xlabel("Graded standing (%)", color=DASH_MUTED, fontsize=8.6)
    ax_bar.axvline(80, color=DASH_MUTED, linestyle="--", linewidth=0.9, alpha=0.55)
    ax_bar.axvline(90, color=DASH_MUTED, linestyle=":", linewidth=0.9, alpha=0.35)

    bar_values = [v if v is not None else 0.0 for v in values]
    bars = ax_bar.barh(y_pos, bar_values, height=0.58, color=[standing_color(v) for v in values], edgecolor="none")
    ax_bar.set_yticks(y_pos)
    ax_bar.set_yticklabels(labels, color=DASH_TEXT, fontsize=8.8)
    ax_bar.grid(axis="x", color=DASH_BORDER, alpha=0.35, linewidth=0.6)
    ax_bar.set_axisbelow(True)

    for bar, course, value in zip(bars, ordered, values):
        delta = course.get("standing_delta")
        delta_text = ""
        if delta is not None:
            delta_text = f" ({delta:+.2f})"
        if value is not None:
            text = f"{value:.2f}%{delta_text}"
        elif course.get("invalid"):
            text = "invalid weights — result suppressed"
        else:
            text = "no grades"
        inside = bar.get_width() > 76
        ax_bar.text(
            bar.get_width() - 1.4 if inside else bar.get_width() + 1.4,
            bar.get_y() + bar.get_height() / 2,
            text,
            va="center",
            ha="right" if inside else "left",
            color=DASH_BG if inside else DASH_TEXT,
            fontsize=8.4,
            fontweight="bold",
        )
        d2l_pct = as_float(course.get("d2l_final_percentage"))
        if d2l_pct is not None:
            ax_bar.plot([min(d2l_pct, 108)], [bar.get_y() + bar.get_height() / 2], marker="|", markersize=11,
                        color="#F8FAFC", mew=1.6, alpha=0.85)

    ax_weight.set_xlim(0, 108)
    ax_weight.set_xlabel("Course weight / points", color=DASH_MUTED, fontsize=8.6)
    ax_weight.set_yticks(y_pos)
    ax_weight.set_yticklabels([""] * len(ordered))
    ax_weight.grid(axis="x", color=DASH_BORDER, alpha=0.35, linewidth=0.6)
    ax_weight.set_axisbelow(True)
    style_panel(ax_weight, "Weight Progress (earned / lost / remaining)")

    earned_w, lost_w, rem_w = [], [], []
    for course in ordered:
        completed = as_float(course.get("weight_completed_pct")) or 0.0
        earned = as_float(course.get("weighted_points_earned")) or 0.0
        remaining = as_float(course.get("weight_remaining_pct")) or 0.0
        earned_w.append(max(0.0, earned))
        lost_w.append(max(0.0, completed - earned))
        rem_w.append(max(0.0, remaining))

    ax_weight.barh(y_pos, earned_w, height=0.58, color=DASH_GOOD, label="Earned")
    ax_weight.barh(y_pos, lost_w, left=earned_w, height=0.58, color=DASH_BAD, alpha=0.85, label="Lost")
    left_rem = [earned + lost for earned, lost in zip(earned_w, lost_w)]
    ax_weight.barh(y_pos, rem_w, left=left_rem, height=0.58, color="#31415F", label="Remaining")

    for idx, course in enumerate(ordered):
        total = left_rem[idx] + rem_w[idx]
        completed = as_float(course.get("weight_completed_pct")) or 0.0
        defined = as_float(course.get("total_defined_weight_pct")) or 0.0
        unit = course.get("weight_unit") or "%"
        text = f"{completed:.1f}/{defined:.0f}{unit}" if defined else ""
        if text:
            ax_weight.text(
                min(total + 1.5, 104),
                y_pos[idx],
                text,
                va="center",
                ha="left",
                color=DASH_MUTED,
                fontsize=7.8,
                fontweight="bold",
            )

    # --- Weight progress -----------------------------------------------------------------
    ax_key.legend(
        handles=[
            Patch(facecolor=DASH_GOOD, label="Earned weight"),
            Patch(facecolor=DASH_BAD, alpha=0.85, label="Lost weight"),
            Patch(facecolor="#31415F", label="Remaining weight"),
            Line2D([], [], color="#F8FAFC", marker="|", linestyle="none", markersize=10, label="D2L final grade"),
            Patch(facecolor="#475569", label="No grades yet"),
        ],
        loc="center", ncol=5, frameon=False, fontsize=7.6, labelcolor=DASH_MUTED,
        handlelength=1.2, columnspacing=1.8,
    )

    # --- "What do I need" table ----------------------------------------------------------
    style_panel(ax_needed, "What You Need on Remaining Work (per-course target)")
    ax_needed.axis("off")
    rows = []
    for course in courses:
        projection = course.get("projection") or {}
        if course.get("invalid"):
            rows.append([
                clip_text(course.get("course_name"), 24),
                "—",
                "—",
                fmt_pct(course.get("target_percentage"), 0),
                "—",
                "invalid weights",
            ])
            continue
        needed = as_float(projection.get("needed_for_target_pct"))
        if needed is None:
            if course.get("standing_percentage") is None:
                needed_text = "no grades"
            else:
                needed_text = "complete" if (as_float(projection.get("remaining_weight")) or 0) <= 0 else "—"
        elif needed <= 0:
            needed_text = "met"
        elif needed > 100:
            needed_text = "not reachable"
        else:
            needed_text = f"{needed:.1f}%"
        rows.append([
            clip_text(course.get("course_name"), 24),
            fmt_pct(course.get("standing_percentage"), 1),
            letter_grade(as_float(course.get("standing_percentage"))),
            fmt_pct(course.get("target_percentage"), 0),
            fmt_pct(projection.get("remaining_weight"), 1),
            needed_text,
        ])
    if not rows:
        empty_note(ax_needed, "No courses.")
    else:
        table = ax_needed.table(
            cellText=rows,
            colLabels=["Course", "Now", "Letter", "Target", "Left", "Needed"],
            colWidths=[0.34, 0.12, 0.10, 0.12, 0.12, 0.20],
            loc="upper center",
            cellLoc="left",
            bbox=[0, 0, 1, 1],
        )
        style_table(table, row_height=min(0.22, 0.85 / max(1, len(rows) + 1)))
        table.auto_set_font_size(False)
        table.set_fontsize(8.0)
        for row_idx, row in enumerate(rows, start=1):
            cell = table[(row_idx, 5)]
            text = row[5]
            if text in {"not reachable", "invalid weights", "—"}:
                cell.set_text_props(color=DASH_BAD, fontweight="bold")
            elif text == "complete":
                cell.set_text_props(color=DASH_GOOD, fontweight="bold")
            elif text == "met":
                cell.set_text_props(color=DASH_GOOD, fontweight="bold")
            elif text == "no grades":
                cell.set_text_props(color=DASH_MUTED)
            else:
                cell.set_text_props(color=DASH_ACCENT, fontweight="bold")

    # --- Recent changes ------------------------------------------------------------------
    style_panel(ax_changes, "Recent Changes vs. Prior Snapshot")
    ax_changes.axis("off")
    rows = []
    for course in courses:
        for change in course.get("changed_items") or []:
            delta = as_float(change.get("delta_pct"))
            delta_text = f"{delta:+.2f}%" if delta is not None else "new"
            rows.append([
                clip_text(course.get("course_name"), 18),
                clip_text(change.get("name"), 30),
                fmt_pct(change.get("curr_pct"), 1),
                delta_text,
            ])
    if not rows:
        empty_note(ax_changes, "No score deltas detected vs. the previous snapshot.")
    else:
        table = ax_changes.table(
            cellText=rows[:8],
            colLabels=["Course", "Updated Item", "Current", "Delta"],
            colWidths=[0.27, 0.45, 0.14, 0.14],
            loc="upper center",
            cellLoc="left",
            bbox=[0, 0, 1, 1],
        )
        style_table(table, row_height=min(0.2, 0.8 / max(1, len(rows[:8]) + 1)))
        for row_idx, row in enumerate(rows[:8], start=1):
            delta_text = row[3]
            if delta_text not in {"new", "—"}:
                value = as_float(delta_text.rstrip("%"))
                color = DASH_GOOD if (value or 0) >= 0 else DASH_BAD
                table[(row_idx, 3)].set_text_props(color=color, fontweight="bold")

    fig.text(0.965, 0.02, "D2L-Downloader · manual + D2L grades merged", ha="right", fontsize=7.4, color="#64748B")
    return fig


def draw_course_pages(course: dict, page_size: int = 20) -> list["plt.Figure"]:
    items = list(course.get("items") or [])
    visible_items = [it for it in items if it.get("counts_toward_final", True)] or items
    chunks = [visible_items[i : i + page_size] for i in range(0, len(visible_items), page_size)] or [[]]

    figures = []
    for page_idx, chunk in enumerate(chunks):
        fig = plt.figure(figsize=(13.33, 8.2), dpi=120)
        fig.patch.set_facecolor(DASH_BG)

        standing = as_float(course.get("standing_percentage"))
        projection = course.get("projection") or {}
        unit = course.get("weight_unit") or "%"
        header_suffix = f"  ·  page {page_idx + 1}/{len(chunks)}" if len(chunks) > 1 else ""

        fig.text(0.035, 0.955, clip_text(course.get("course_name"), 62), fontsize=17, fontweight="bold", color="#F8FAFC")
        if course.get("invalid"):
            subtitle = (
                f"Standing — (result suppressed)  ·  weights total "
                f"{as_float(course.get('defined_weight_raw_pct')) or 0:.2f}% (>100%)  ·  "
                f"{course.get('graded_item_count', 0)}/{course.get('item_count', 0)} items graded"
                f"{header_suffix}"
            )
        else:
            completed_label = (
                f"{fmt_pct(course.get('weight_completed_pct'), 1)} of "
                f"{fmt_pct(course.get('total_defined_weight_pct'), 0)} course weight"
                if unit == "%"
                else f"{as_float(course.get('weight_completed_pct')) or 0:.1f} of "
                     f"{as_float(course.get('total_defined_weight_pct')) or 0:.0f} points"
            )
            subtitle = (
                f"Standing {fmt_pct(standing)} ({letter_grade(standing)})  ·  graded {completed_label}  ·  "
                f"{course.get('graded_item_count', 0)}/{course.get('item_count', 0)} items graded  ·  "
                f"D2L final {fmt_pct(course.get('d2l_final_percentage'))}{header_suffix}"
            )
        fig.text(0.035, 0.915, subtitle, fontsize=9.2, color=DASH_MUTED)

        warnings = (course.get("warnings") or [])[:2]
        warning_color = DASH_BAD if course.get("invalid") else DASH_WARN
        for idx, warning in enumerate(warnings):
            fig.text(0.035, 0.883 - idx * 0.024, "⚠ " + clip_text(warning, 150), fontsize=7.6, color=warning_color)

        gs = fig.add_gridspec(
            2,
            2,
            height_ratios=[0.95, 1.55],
            width_ratios=[1.25, 1.0],
            hspace=0.32,
            wspace=0.16,
            left=0.09,
            right=0.965,
            top=0.84 if not warnings else (0.825 if len(warnings) == 1 else 0.805),
            bottom=0.06,
        )
        ax_cat = fig.add_subplot(gs[0, 0])
        ax_proj = fig.add_subplot(gs[0, 1])
        ax_tbl = fig.add_subplot(gs[1, :])

        # --- Category breakdown ---------------------------------------------------------
        style_panel(ax_cat, "Category Breakdown")
        ax_cat.axis("off")
        categories = course.get("category_summary") or []
        if categories:
            cat_header = "Cat %" if unit == "%" else "Cat pts"
            rows = []
            for cat in categories[:8]:
                rows.append([
                    clip_text(cat.get("category"), 20),
                    fmt_weight(cat.get("category_weight"), unit),
                    fmt_weight(cat.get("weight_defined"), unit),
                    fmt_weight(cat.get("weight_graded"), unit),
                    fmt_pct(cat.get("percentage"), 1),
                    fmt_weight(cat.get("weight_earned"), unit, 2),
                ])
            table = ax_cat.table(
                cellText=rows,
                colLabels=["Category", cat_header, "Weight", "Graded", "Avg", "Earned"],
                colWidths=[0.30, 0.11, 0.13, 0.13, 0.13, 0.20],
                loc="upper center",
                cellLoc="left",
                bbox=[0, 0, 1, 1],
            )
            style_table(table, row_height=min(0.2, 0.82 / max(1, len(rows) + 1)))
            table.auto_set_font_size(False)
            table.set_fontsize(7.6)
            for row_idx, cat in enumerate(categories[:8], start=1):
                table[(row_idx, 4)].set_text_props(color=standing_color(as_float(cat.get("percentage"))), fontweight="bold")
        else:
            empty_note(ax_cat, "No category weights reported by D2L.")

        # --- Projections ----------------------------------------------------------------
        style_panel(ax_proj, "Projection")
        ax_proj.axis("off")
        needed = as_float(projection.get("needed_for_target_pct"))
        target = as_float(projection.get("target_pct"))
        remaining = as_float(projection.get("remaining_weight"))
        lines = [
            ("Current standing", fmt_pct(standing), DASH_TEXT),
            ("Worst case (0 on rest)", fmt_pct(projection.get("worst_case_pct")), DASH_BAD),
            ("Expected (planned items as entered)", fmt_pct(projection.get("expected_pct")), DASH_ACCENT),
            ("Best case (100 on rest)", fmt_pct(projection.get("best_case_pct")), DASH_GOOD),
            ("Remaining weight", fmt_weight(remaining, unit, 1), DASH_MUTED),
        ]
        if course.get("invalid"):
            needed_text = "suppressed (weights > 100%)"
            needed_color = DASH_BAD
        elif needed is None:
            needed_text = "nothing left" if (remaining or 0) <= 0 else "—"
            needed_color = DASH_MUTED
        elif needed <= 0:
            needed_text = f"already ≥ {fmt_pct(target, 0)}"
            needed_color = DASH_GOOD
        elif needed > 100:
            needed_text = f"{needed:.1f}%  (target {fmt_pct(target, 0)} not reachable)"
            needed_color = DASH_BAD
        else:
            needed_text = f"{needed:.1f}%  to reach {fmt_pct(target, 0)}"
            needed_color = DASH_GOOD if needed <= 80 else DASH_WARN
        lines.append(("Needed on remaining", needed_text, needed_color))

        for idx, (label, value, color) in enumerate(lines):
            y = 0.92 - idx * 0.155
            ax_proj.text(0.02, y, label, fontsize=8.4, color=DASH_MUTED, transform=ax_proj.transAxes, va="center")
            ax_proj.text(0.98, y, value, fontsize=9.8, fontweight="bold", color=color,
                         transform=ax_proj.transAxes, va="center", ha="right")
        if course.get("manual_entry_count"):
            ax_proj.text(0.98, 0.02, f"{course['manual_entry_count']} manual entr{'y' if course['manual_entry_count'] == 1 else 'ies'} merged",
                         ha="right", fontsize=7.4, color=DASH_BONUS, transform=ax_proj.transAxes)

        # --- Item table -----------------------------------------------------------------
        style_panel(ax_tbl, "Grade Items")
        ax_tbl.axis("off")
        if not chunk:
            empty_note(ax_tbl, "No grade items available or accessible.")
        else:
            rows = []
            for item in chunk:
                flags = []
                if item.get("source") == "manual":
                    flags.append("manual")
                elif item.get("source") == "manual-override":
                    flags.append("override")
                if item.get("planned"):
                    flags.append("planned")
                if item.get("is_bonus"):
                    flags.append("bonus")
                if item.get("excluded_rollup"):
                    flags.append("ignored aggregate")
                if not item.get("counts_toward_final", True):
                    flags.append("not counted")
                name = clip_text(item.get("name"), 40) + (f"  [{', '.join(flags)}]" if flags else "")
                earned = as_float(item.get("points_earned"))
                possible = as_float(item.get("points_possible"))
                score = f"{earned:g}/{possible:g}" if earned is not None and possible else "—"
                weight = as_float(item.get("effective_weight"))
                contribution = "—"
                if weight and as_float(item.get("percentage")) is not None:
                    contribution = f"{(as_float(item.get('percentage')) / 100.0) * weight:.2f}/{weight:.2f}"
                rows.append([
                    name,
                    clip_text(item.get("category"), 16),
                    score,
                    fmt_pct(item.get("percentage"), 1),
                    fmt_weight(weight, unit) if weight else "—",
                    contribution,
                ])
            table = ax_tbl.table(
                cellText=rows,
                colLabels=["Item", "Category", "Score", "%", "Weight", "Contribution"],
                colWidths=[0.40, 0.16, 0.11, 0.09, 0.10, 0.14],
                loc="upper center",
                cellLoc="left",
                bbox=[0, 0, 1, 1],
            )
            style_table(table, row_height=min(0.085, 0.92 / max(1, len(rows) + 1)))
            table.auto_set_font_size(False)
            table.set_fontsize(7.6)
            for row_idx, item in enumerate(chunk, start=1):
                pct = as_float(item.get("percentage"))
                table[(row_idx, 3)].set_text_props(color=standing_color(pct), fontweight="bold")
                if item.get("source") in {"manual", "manual-override"}:
                    table[(row_idx, 0)].set_text_props(color=DASH_BONUS)
                elif item.get("planned"):
                    table[(row_idx, 0)].set_text_props(color=DASH_MUTED, fontstyle="italic")
                if not item.get("counts_toward_final", True):
                    for col in range(6):
                        table[(row_idx, col)].set_text_props(color="#64748B")

        figures.append(fig)

    return figures


def render_grades_dashboard(
    courses_grades: list[dict],
    generated_at: str,
    out_base: Path,
    dashboard_format: str = "pdf",
) -> list[Path]:
    """Render the overview + per-course detail pages as PDF (default) and/or PNG."""
    if not HAS_MATPLOTLIB:
        print("[WARN] matplotlib is not installed; skipping dashboard generation.")
        return []

    out_base.parent.mkdir(parents=True, exist_ok=True)
    formats = ["pdf", "png"] if dashboard_format == "both" else [dashboard_format]
    written: list[Path] = []

    figures = [draw_overview_page(courses_grades, generated_at)]
    for course in courses_grades:
        figures.extend(draw_course_pages(course))

    if "pdf" in formats:
        pdf_path = out_base.with_suffix(".pdf")
        try:
            with PdfPages(pdf_path) as pdf:
                for fig in figures:
                    pdf.savefig(fig, facecolor=fig.get_facecolor())
                info = pdf.infodict()
                info["Title"] = "D2L Grade Intelligence Dashboard"
                info["Subject"] = f"Snapshot {generated_at}"
                info["Creator"] = "D2L-Downloader"
            written.append(pdf_path)
        except Exception as exc:
            print(f"[WARN] Could not write {pdf_path}: {exc}")

    if "png" in formats:
        for idx, fig in enumerate(figures, start=1):
            png_path = out_base.with_suffix(".png") if idx == 1 else out_base.with_name(f"{out_base.name}_p{idx}.png")
            fig.savefig(png_path, facecolor=fig.get_facecolor(), dpi=150)
            written.append(png_path)

    for fig in figures:
        plt.close(fig)

    return written


def render_grades_markdown(courses_grades: list[dict], generated_at: str) -> str:
    lines = [
        "# D2L Course Grades Intelligence Report",
        f"_Generated: {generated_at}_",
        "",
        "_Only graded work counts toward standing. Ungraded items are excluded (treated as remaining "
        "weight, not as zeros); add a manual override with points_earned 0 to count one as a zero. "
        "Projections use the course weight and the target below. Courses whose weights exceed 100% "
        "are suppressed._",
        "",
    ]

    for course in courses_grades:
        lines.append(f"## {course['course_name']} (`{course['org_unit_id']}`)")

        standing = as_float(course.get("standing_percentage"))
        delta = as_float(course.get("standing_delta"))
        final_g = course.get("final_grade") or {}
        unit = course.get("weight_unit") or "%"
        projection = course.get("projection") or {}
        if course.get("invalid"):
            lines.append(f"**Result suppressed:** {course.get('invalid_reason')}")
            lines.append("")
        w_comp = as_float(course.get("weight_completed_pct"))
        w_rem = as_float(course.get("weight_remaining_pct"))
        w_earned = as_float(course.get("weighted_points_earned"))

        meta_parts = []
        if standing is not None:
            delta_str = f" ({delta:+.2f}% vs prior)" if delta is not None else ""
            meta_parts.append(f"**Standing:** {standing:.2f}% ({letter_grade(standing)}){delta_str}")
        if final_g.get("displayed_grade"):
            displayed = str(final_g["displayed_grade"])
            d2l_pct = course.get("d2l_final_percentage")
            if d2l_pct is not None and f"{d2l_pct:.1f}" not in displayed:
                meta_parts.append(f"**D2L Final:** {displayed} ({fmt_pct(d2l_pct)})")
            else:
                meta_parts.append(f"**D2L Final:** {displayed}")
        elif course.get("d2l_final_percentage") is not None:
            meta_parts.append(f"**D2L Final:** {fmt_pct(course.get('d2l_final_percentage'))}")
        meta_parts.append(f"**Gradebook:** {course.get('weighting_mode')}")
        if w_comp is not None and (course.get("item_count") or 0) > 0:
            earned_str = f"{w_earned:.2f}{unit} earned / " if w_earned is not None else ""
            meta_parts.append(
                f"**Weight Progress:** {earned_str}{w_comp:.2f}{unit} graded, "
                f"{w_rem:.2f}{unit} remaining of {as_float(course.get('total_defined_weight_pct')) or 0:.2f}{unit}"
            )
        if meta_parts:
            lines.append(" | ".join(meta_parts))
            lines.append("")

        needed = as_float(projection.get("needed_for_target_pct"))
        if needed is None:
            needed_str = "—"
        elif needed <= 0:
            needed_str = "target already met"
        elif needed > 100:
            needed_str = f"{needed:.1f}% (not reachable)"
        else:
            needed_str = f"{needed:.1f}%"
        lines.append(
            f"**Projection:** worst case {fmt_pct(projection.get('worst_case_pct'))} | "
            f"expected {fmt_pct(projection.get('expected_pct'))} | best case "
            f"{fmt_pct(projection.get('best_case_pct'))} | target "
            f"{fmt_pct(course.get('target_percentage'), 0)} needs {needed_str} on the remaining weight"
        )
        lines.append("")

        for warning in course.get("warnings") or []:
            lines.append(f"> ⚠ {warning}")
        if course.get("warnings"):
            lines.append("")

        categories = course.get("category_summary") or []
        if categories:
            lines.append("| Category | Weight | Graded Weight | Average | Earned |")
            lines.append("| :--- | :--- | :--- | :--- | :--- |")
            for cat in categories:
                cat_weight = as_float(cat.get("category_weight"))
                lines.append(
                    f"| {str(cat.get('category')).replace('|', chr(92) + '|')} "
                    f"| {f'{cat_weight:.1f}%' if cat_weight else '—'} "
                    f"| {fmt_pct(cat.get('weight_graded'), 1)} "
                    f"| {fmt_pct(cat.get('percentage'), 2)} "
                    f"| {fmt_pct(cat.get('weight_earned'), 2)} |"
                )
            lines.append("")

        items = course.get("items") or []
        if not items:
            lines.append("_No grade items available or accessible._")
            lines.append("")
            continue

        lines.append(
            f"| Category | Grade Item | Score | % | Delta | Weight | Contribution | Displayed | Notes |"
        )
        lines.append("| :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- |")

        for item in items:
            cat = item.get("category") or "—"
            cat_weight = as_float(item.get("category_weight"))
            if cat_weight is not None:
                cat = f"{cat} ({cat_weight:.1f}%)"

            name = str(item.get("name")).replace("|", "\\|")
            flags = []
            if item.get("source") == "manual":
                flags.append("manual")
            elif item.get("source") == "manual-override":
                flags.append("override")
            if item.get("planned"):
                flags.append("planned")
            if item.get("is_bonus"):
                flags.append("bonus")
            if item.get("excluded_rollup"):
                flags.append("ignored aggregate")
            if not item.get("counts_toward_final", True):
                flags.append("not counted")

            earned = as_float(item.get("points_earned"))
            possible = as_float(item.get("points_possible"))
            if earned is not None and possible is not None:
                score = f"{earned:g} / {possible:g}"
            elif possible is not None:
                score = f"— / {possible:g}"
            else:
                score = "—"

            pct = fmt_pct(item.get("percentage"))
            i_delta = as_float(item.get("delta_percentage"))
            delta_cell = f"{i_delta:+.2f}%" if i_delta is not None else "—"
            weight = as_float(item.get("effective_weight"))
            weight_cell = fmt_weight(weight, unit, 2) if weight else "—"

            weighted_earned = as_float(item.get("weighted_earned"))
            weighted_possible = as_float(item.get("weighted_possible"))
            if weighted_earned is not None and weighted_possible is not None:
                contribution = f"{weighted_earned:.2f} / {weighted_possible:.2f}"
            else:
                contribution = "—"

            disp = str(item.get("displayed_grade") or "—").replace("|", "\\|")
            notes = ", ".join(flags) if flags else "—"

            lines.append(
                f"| {cat} | {name} | {score} | {pct} | {delta_cell} | {weight_cell} "
                f"| {contribution} | {disp} | {notes} |"
            )

        lines.append("")

    return "\n".join(lines)


def write_course_governance_index(course_dir: Path, course_name: str, links: list[dict], downloaded_files: list[str]) -> None:
    """Persist extracted links/pages and downloaded file paths for content governance."""
    gov_dir = course_dir / "_governance"
    gov_dir.mkdir(parents=True, exist_ok=True)

    payload = {
        "course_name": course_name,
        "downloaded_files": sorted(downloaded_files),
        "links_and_pages": links,
    }
    (gov_dir / "content_manifest.json").write_text(json.dumps(payload, indent=2), encoding="utf-8")

    md_lines = [
        f"# Content Governance Manifest — {course_name}",
        "",
        f"## Downloaded Files ({len(downloaded_files)})",
    ]
    for f_rel in sorted(downloaded_files):
        md_lines.append(f"- `{f_rel}`")

    md_lines.append("")
    md_lines.append(f"## Links, HTML Pages & Non-File Topics ({len(links)})")
    for entry in links:
        title = str(entry.get("title") or "Untitled").replace("|", "\\|")
        mod_path = str(entry.get("module_path") or "—").replace("|", "\\|")
        t_type = entry.get("type") or "—"
        url = entry.get("url") or "—"
        md_lines.append(f"- **[{mod_path}]** {title} (`{t_type}`): {url}")

    (gov_dir / "content_manifest.md").write_text("\n".join(md_lines) + "\n", encoding="utf-8")


async def sync_course_file_incremental(
    api: APIRequestContext,
    entry: dict,
    course_dir: Path,
    course_name: str,
    file_state: dict,
    force_download: bool,
) -> tuple[str, str]:
    """
    Incrementally sync a single file topic.
    Returns (status, rel_display) where status is one of: 'saved', 'updated', 'skipped', 'failed'.
    """
    state_key = f"{course_dir.name}::{entry.get('topic_id')}::{entry.get('title')}"
    prev = file_state.get(state_key) or {}
    toc_mod = entry.get("toc_last_modified")

    # Quick pre-check using cached path + TOC LastModifiedDate before hitting download endpoint
    cached_rel = prev.get("rel_path")
    if not force_download and cached_rel and toc_mod and prev.get("toc_last_modified") == toc_mod:
        candidate_path = course_dir / cached_rel
        if candidate_path.exists() and candidate_path.stat().st_size > 0:
            if not prev.get("sha256") or sha256_file(candidate_path) == prev.get("sha256"):
                return "skipped", cached_rel

    req_headers: dict[str, str] = {}
    if not force_download and isinstance(prev, dict):
        if prev.get("etag"):
            req_headers["If-None-Match"] = prev["etag"]
        elif prev.get("last_modified"):
            req_headers["If-Modified-Since"] = prev["last_modified"]

    file_resp = await api.get(entry["url"], headers=req_headers or None)

    if file_resp.status == 304 and cached_rel:
        candidate_path = course_dir / cached_rel
        if candidate_path.exists() and candidate_path.stat().st_size > 0:
            file_state[state_key] = {**prev, "toc_last_modified": toc_mod}
            return "skipped", cached_rel

    if not file_resp.ok:
        print(f"  [WARN] Failed {entry['title']} (HTTP {file_resp.status})")
        return "failed", ""

    disposition = file_resp.headers.get("content-disposition", "")
    filename = extract_filename(entry["title"], disposition)
    target_dir = course_dir / entry["rel_dir"]
    target_dir.mkdir(parents=True, exist_ok=True)
    target_path = target_dir / filename
    rel_display = str(target_path.relative_to(course_dir))

    resp_etag = file_resp.headers.get("etag")
    resp_last_mod = file_resp.headers.get("last-modified")
    resp_len = file_resp.headers.get("content-length")

    # If file already exists and headers match previous download, verify hash/skip redundant write
    if (
        not force_download
        and target_path.exists()
        and target_path.stat().st_size > 0
        and prev.get("rel_path") == rel_display
        and (
            (resp_etag and prev.get("etag") == resp_etag)
            or (resp_last_mod and prev.get("last_modified") == resp_last_mod)
            or (resp_len and str(target_path.stat().st_size) == str(resp_len) and prev.get("sha256"))
        )
    ):
        file_state[state_key] = {
            "rel_path": rel_display,
            "etag": resp_etag or prev.get("etag"),
            "last_modified": resp_last_mod or prev.get("last_modified"),
            "toc_last_modified": toc_mod,
            "sha256": prev.get("sha256") or sha256_file(target_path),
        }
        return "skipped", rel_display

    body = await file_resp.body()
    new_hash = sha256_bytes(body)
    existed_before = target_path.exists() and target_path.stat().st_size > 0
    old_hash = sha256_file(target_path) if existed_before else None

    if not force_download and existed_before and old_hash == new_hash:
        file_state[state_key] = {
            "rel_path": rel_display,
            "etag": resp_etag or prev.get("etag"),
            "last_modified": resp_last_mod or prev.get("last_modified"),
            "toc_last_modified": toc_mod,
            "sha256": new_hash,
        }
        return "skipped", rel_display

    target_path.write_bytes(body)
    file_state[state_key] = {
        "rel_path": rel_display,
        "etag": resp_etag,
        "last_modified": resp_last_mod,
        "toc_last_modified": toc_mod,
        "sha256": new_hash,
    }

    if existed_before:
        print(f"  [UPDATED] {course_name}/{rel_display}")
        return "updated", rel_display

    print(f"  [SAVED] {course_name}/{rel_display}")
    return "saved", rel_display


async def main() -> None:
    args = parse_args()
    home_url = resolve_home_url(args.url)
    if not home_url:
        print(
            "[ERROR] No D2L URL configured. Pass --url, set the D2L_HOME_URL environment variable, or "
            f"put {{\"home_url\": \"https://<your-lms>/d2l/home\"}} in {SETTINGS_PATH}."
        )
        sys.exit(2)

    if args.mode:
        sync_mode = args.mode if args.no_prompt or not sys.stdin.isatty() else prompt_sync_mode(args.mode)
    else:
        sync_mode = "both" if (args.no_prompt or not sys.stdin.isatty()) else prompt_sync_mode("both")

    sync_grades = sync_mode in {"both", "grades"}
    sync_docs = sync_mode in {"both", "docs"}

    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    PROFILE_DIR.mkdir(parents=True, exist_ok=True)
    sync_state_path = OUTPUT_DIR / "_sync_state.json"
    sync_state = load_sync_state(sync_state_path)
    file_state = sync_state.setdefault("files", {})

    manual_path = Path(args.manual) if args.manual else MANUAL_GRADES_PATH
    manual_data: dict = {}
    if sync_grades:
        GRADES_DIR.mkdir(parents=True, exist_ok=True)
        GRADES_HISTORY_DIR.mkdir(parents=True, exist_ok=True)
        GRADES_COURSES_DIR.mkdir(parents=True, exist_ok=True)
        if args.no_manual:
            print("[MANUAL] Manual grade entries disabled (--no-manual).")
        elif manual_path.exists():
            manual_data = load_manual_grades(manual_path)
        else:
            print(f"[MANUAL] No manual entries file at {manual_path}; using D2L grades only.")

    async with async_playwright() as p:
        context = await p.chromium.launch_persistent_context(
            user_data_dir=str(PROFILE_DIR),
            headless=args.headless,
        )
        page = context.pages[0] if context.pages else await context.new_page()
        await page.goto(home_url, wait_until="domcontentloaded")

        if not args.no_prompt and not args.headless:
            print("Complete SSO/MFA login in the browser window if prompted, then press ENTER here...")
            await asyncio.to_thread(input)
        else:
            await asyncio.sleep(2)

        origin = home_url.split("/d2l/")[0].rstrip("/")
        page_origin = page.url.split("/d2l/")[0].rstrip("/")
        if not origin.startswith("http"):
            origin = page_origin
        if "/d2l/" not in page.url:
            print(
                "[WARN] The browser does not appear to be on a D2L page. If SSO/MFA is still open, finish "
                "the login in the window and re-run (or use the interactive prompt instead of --headless)."
            )
        api = context.request

        enroll_resp = await api.get(
            f"{origin}/d2l/api/lp/{LP_API_VERSION}/enrollments/myenrollments/?orgUnitTypeId=3&isActive=true"
        )
        if not enroll_resp.ok:
            raise RuntimeError(
                f"Enrollment lookup failed with status {enroll_resp.status}. Verify the D2L URL or login session."
            )
        try:
            enroll_payload = await enroll_resp.json()
        except Exception:
            snippet = (await enroll_resp.text())[:160].replace("\n", " ")
            raise RuntimeError(
                "Enrollment lookup returned a non-JSON response, which usually means the browser session is not "
                f"logged in to D2L. Complete SSO/MFA login and re-run. Response starts with: {snippet!r}"
            )

        courses = enroll_payload.get("Items") or []
        print(f"Discovered {len(courses)} active courses (mode: {sync_mode}, force: {args.force}).")

        total_saved = 0
        total_updated = 0
        total_skipped = 0
        all_grades: list[dict] = []

        for item in courses:
            org_unit = item.get("OrgUnit") or {}
            org_id = org_unit.get("Id")
            course_name = sanitize_name(org_unit.get("Name") or f"Course_{org_id}")
            if not org_id:
                continue

            course_dir = OUTPUT_DIR / course_name
            course_dir.mkdir(parents=True, exist_ok=True)

            if sync_grades:
                course_grades = await fetch_course_grades(api, origin, org_id, course_name)
                all_grades.append(course_grades)
                print(f"[GRADES] {course_name}: {len(course_grades['items'])} items fetched.")

            if sync_docs:
                toc_resp = await api.get(f"{origin}/d2l/api/le/{LE_API_VERSION}/{org_id}/content/toc")
                if not toc_resp.ok:
                    print(f"[SKIP TOC] {course_name} (HTTP {toc_resp.status})")
                    continue

                toc_json = await toc_resp.json()
                file_topics: list[dict] = []
                link_entries: list[dict] = []
                collect_content_governance(
                    origin,
                    org_id,
                    toc_json.get("Modules") or [],
                    [],
                    file_topics,
                    link_entries,
                )

                downloaded_rel_paths: list[str] = []
                for entry in file_topics:
                    status, rel_display = await sync_course_file_incremental(
                        api=api,
                        entry=entry,
                        course_dir=course_dir,
                        course_name=course_name,
                        file_state=file_state,
                        force_download=args.force,
                    )
                    if rel_display:
                        downloaded_rel_paths.append(rel_display)
                    if status == "saved":
                        total_saved += 1
                    elif status == "updated":
                        total_updated += 1
                    elif status == "skipped":
                        total_skipped += 1

                write_course_governance_index(course_dir, course_name, link_entries, downloaded_rel_paths)

        save_sync_state(sync_state_path, sync_state)

        now_utc = datetime.now(timezone.utc)
        timestamp_human = now_utc.strftime("%Y-%m-%d %H:%M:%S UTC")
        timestamp_slug = now_utc.strftime("%Y%m%d_%H%M%S")

        print(f"\nSync complete ({sync_mode}).")

        if sync_docs:
            print(f"Content Files -> New: {total_saved}, Updated: {total_updated}, Unchanged/Skipped: {total_skipped}")

        if sync_grades:
            if not args.no_manual:
                example_path = GRADES_DIR / "manual_grades.example.json"
                write_manual_grades_template(all_grades, example_path)
                created, changed = ensure_manual_grades_file(all_grades, manual_path)
                if created:
                    print(
                        f"[MANUAL] Created {manual_path} with {len(all_grades)} course block(s). "
                        f"Set 'target_percentage' and copy blocks from '_templates' into 'items'."
                    )
                elif changed:
                    print(
                        f"[MANUAL] Updated {manual_path} with current course/category data "
                        f"(your targets and entries were kept)."
                    )

            apply_manual_grades(all_grades, manual_data, args.target)
            prev_snapshot = load_previous_snapshot()
            enriched_grades = enrich_grade_intelligence(all_grades, prev_snapshot)

            for course in enriched_grades:
                for warning in course.get("warnings") or []:
                    print(f"[CHECK] {course['course_name']}: {warning}")

            snapshot_payload = {
                "generated_at": timestamp_human,
                "grade_formula_version": GRADE_FORMULA_VERSION,
                "target_percentage": args.target,
                "courses": enriched_grades,
            }

            master_json_path = GRADES_DIR / "all_grades.json"
            master_csv_path = GRADES_DIR / "all_grades.csv"
            master_md_path = GRADES_DIR / "all_grades.md"
            history_json_path = GRADES_HISTORY_DIR / f"{timestamp_slug}_grades.json"

            serialized = json.dumps(snapshot_payload, indent=2)
            master_json_path.write_text(serialized, encoding="utf-8")
            history_json_path.write_text(serialized, encoding="utf-8")
            export_grades_csv(enriched_grades, master_csv_path)
            master_md_path.write_text(
                render_grades_markdown(enriched_grades, timestamp_human),
                encoding="utf-8",
            )

            for course in enriched_grades:
                per_course_json = GRADES_COURSES_DIR / f"{course['org_unit_id']}_{course['course_name']}.json"
                per_course_csv = GRADES_COURSES_DIR / f"{course['org_unit_id']}_{course['course_name']}.csv"
                per_course_json.write_text(json.dumps(course, indent=2), encoding="utf-8")
                export_grades_csv([course], per_course_csv)

            dashboard_paths = render_grades_dashboard(
                enriched_grades,
                timestamp_human,
                GRADES_DIR / "dashboard",
                args.dashboard_format,
            )

            print("Grades vault outputs:")
            for path in (master_json_path, master_csv_path, master_md_path, history_json_path, *dashboard_paths):
                print(f"  - {path}")
            if not dashboard_paths:
                print("  - (dashboard skipped: matplotlib unavailable)")

        await context.close()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        print("\nCancelled.")
    except RuntimeError as exc:
        print(f"[ERROR] {exc}")
        sys.exit(1)
