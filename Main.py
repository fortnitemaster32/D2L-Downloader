import argparse
import asyncio
import csv
import hashlib
import json
import os
import re
import shutil
import sys
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import unquote
from playwright.async_api import APIRequestContext, async_playwright

try:
    import matplotlib.pyplot as plt
    HAS_MATPLOTLIB = True
except ImportError:
    HAS_MATPLOTLIB = False

## pip install playwright matplotlib
## playwright install chromium

# Optional URL overrides (first match wins): --url, D2L_HOME_URL env var, ./d2l_settings.local.json,
# then the constant below. Keep the constant empty so personal URLs are never committed.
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

CSV_FIELDNAMES = [
    "org_unit_id",
    "course_name",
    "course_standing_pct",
    "course_standing_delta_pct",
    "course_weight_completed_pct",
    "course_weight_remaining_pct",
    "grade_object_id",
    "category",
    "category_weight_pct",
    "item_name",
    "item_weight_pct",
    "points_earned",
    "points_possible",
    "percentage",
    "delta_percentage",
    "weighted_earned",
    "weighted_possible",
    "displayed_grade",
    "comments",
]


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Sync D2L Brightspace grades (with CSV/MD/JSON/PNG dashboard) and course content."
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
        help="D2L home URL (e.g. https://your-lms/d2l/home). Overrides settings/env.",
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
    print(f"\nScope  [1] both  [2] grades  [3] docs")

    while True:
        choice = input(f"› [{default_label}] ").strip().lower()
        if not choice:
            return default_label
        if choice in SYNC_MODES:
            return SYNC_MODES[choice]
        print("Choose 1, 2, 3 (or both/grades/docs).")


def sanitize_name(name: str) -> str:
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1F]', "_", name).strip()
    return cleaned or "Untitled"


TERM_CODES = {
    "FA": "Fall",
    "FL": "Fall",
    "WI": "Winter",
    "WN": "Winter",
    "SP": "Spring",
    "SU": "Summer",
}


def semester_from_date(value) -> str | None:
    try:
        text = str(value).strip()
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        dt = datetime.fromisoformat(text)
    except Exception:
        return None
    if dt.month <= 4:
        season = "Winter"
    elif dt.month <= 8:
        season = "Summer"
    else:
        season = "Fall"
    return f"{season} {dt.year}"


def detect_semester(text: str | None, org_unit: dict | None = None) -> str:
    """Detect a human-readable semester folder such as 'Fall 2026' from D2L names/codes."""
    candidates: list[str] = []
    for value in (text, (org_unit or {}).get("Name"), (org_unit or {}).get("Code")):
        if value and str(value) not in candidates:
            candidates.append(str(value))

    for candidate in candidates:
        # Examples: 2026_FA_CHEM_1046, (2026FA), 2027_WI_CHEM_1077
        m = re.search(
            r"(?<!\d)(20\d{2})\s*[_-]?\s*(FA|WI|SP|SU|WN|FL)(?![A-Za-z])",
            candidate,
            re.IGNORECASE,
        )
        if m:
            return f"{TERM_CODES[m.group(2).upper()]} {m.group(1)}"
        # Examples: Fall 2026, Winter 2027
        m = re.search(
            r"\b(Fall|Winter|Spring|Summer)\s*[_-]?\s*(20\d{2})\b",
            candidate,
            re.IGNORECASE,
        )
        if m:
            return f"{m.group(1).capitalize()} {m.group(2)}"
        # Examples: 2026 Fall, 2027-Winter
        m = re.search(
            r"\b(20\d{2})\s*[_-]?\s*(Fall|Winter|Spring|Summer)\b",
            candidate,
            re.IGNORECASE,
        )
        if m:
            return f"{m.group(2).capitalize()} {m.group(1)}"
        # Examples: FA2026, WI_2027
        m = re.search(
            r"(?<![A-Za-z])(FA|WI|SP|SU|WN|FL)\s*[_-]?\s*(20\d{2})(?!\d)",
            candidate,
            re.IGNORECASE,
        )
        if m:
            return f"{TERM_CODES[m.group(1).upper()]} {m.group(2)}"

    if isinstance(org_unit, dict):
        for key in ("StartDate", "startDate", "EndDate", "endDate"):
            value = org_unit.get(key)
            if value:
                season = semester_from_date(value)
                if season:
                    return season
    return "Other"


def is_semester_folder(name: str) -> bool:
    return name == "Other" or bool(re.fullmatch(r"(Fall|Winter|Spring|Summer) 20\d{2}", name))


def migrate_legacy_layout(sync_state: dict) -> bool:
    """Move flat course folders/exports into semester subfolders and update sync-state keys."""
    changed = False

    if OUTPUT_DIR.exists():
        for path in sorted(OUTPUT_DIR.iterdir()):
            if not path.is_dir() or path.name == "grades" or is_semester_folder(path.name):
                continue
            semester = detect_semester(path.name)
            if semester == "Other":
                continue
            dest_parent = OUTPUT_DIR / semester
            dest = dest_parent / path.name
            if dest.exists():
                print(f"[WARN] Leaving {path.name} in place: {dest.relative_to(OUTPUT_DIR)} already exists")
                continue
            try:
                dest_parent.mkdir(parents=True, exist_ok=True)
                shutil.move(str(path), str(dest))
            except OSError as exc:
                print(f"[WARN] Could not move {path.name}: {exc}")
                continue
            old_prefix = f"{path.name}::"
            new_prefix = f"{semester}/{path.name}::"
            files_state = sync_state.get("files")
            if isinstance(files_state, dict):
                for key in list(files_state.keys()):
                    if key.startswith(old_prefix):
                        files_state[new_prefix + key[len(old_prefix):]] = files_state.pop(key)
            print(f"[SORT] {path.name} -> {semester}/{path.name}")
            changed = True

    if GRADES_COURSES_DIR.exists():
        for path in sorted(GRADES_COURSES_DIR.iterdir()):
            if not path.is_file():
                continue
            semester = detect_semester(path.stem)
            if semester == "Other":
                continue
            dest_parent = GRADES_COURSES_DIR / semester
            dest = dest_parent / path.name
            if dest.exists():
                continue
            try:
                dest_parent.mkdir(parents=True, exist_ok=True)
                shutil.move(str(path), str(dest))
            except OSError as exc:
                print(f"[WARN] Could not move {path.name}: {exc}")
                continue
            changed = True

    return changed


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


def write_text_atomic(path: Path, text: str) -> None:
    """Write a file via a temp sibling + replace so an interrupted run cannot truncate it."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


async def api_get_with_retry(
    api: APIRequestContext,
    url: str,
    headers: dict[str, str] | None = None,
    attempts: int = 3,
):
    """GET with a few retries for transient network errors / 429 / 5xx responses."""
    delay = 1.5
    last_exc: Exception | None = None
    last_resp = None
    for attempt in range(attempts):
        try:
            resp = await api.get(url, headers=headers or None)
        except Exception as exc:
            last_exc = exc
            resp = None
        else:
            last_resp = resp
            if resp.status not in (429, 500, 502, 503, 504):
                return resp
        if attempt < attempts - 1:
            await asyncio.sleep(delay)
            delay *= 2
    if last_resp is not None:
        return last_resp
    if last_exc is not None:
        raise last_exc
    raise RuntimeError(f"Request failed: {url}")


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
    write_text_atomic(state_path, json.dumps(state, indent=2, sort_keys=True))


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
    try:
        resp = await api_get_with_retry(api, url)
    except Exception as exc:
        print(f"  [WARN] Request error for {url}: {exc}")
        return 0, None
    if not resp.ok:
        return resp.status, None
    try:
        return resp.status, await resp.json()
    except Exception:
        return resp.status, None


def to_int(value):
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


async def fetch_active_courses(api: APIRequestContext, origin: str) -> list[dict]:
    """Fetch all active course enrollments, following pagination when D2L returns a Next link."""
    base = f"{origin}/d2l/api/lp/{LP_API_VERSION}/enrollments/myenrollments/"
    url: str | None = f"{base}?orgUnitTypeId=3&isActive=true"
    courses: list[dict] = []
    seen_ids: set = set()
    pages = 0
    while url and pages < 100:
        resp = await api_get_with_retry(api, url)
        if not resp.ok:
            if pages == 0:
                raise RuntimeError(
                    f"Enrollment lookup failed with status {resp.status}. Verify D2L_HOME_URL or login session."
                )
            print(f"[WARN] Enrollment pagination stopped at page {pages + 1} (HTTP {resp.status}).")
            break
        try:
            payload = await resp.json()
        except Exception:
            snippet = (await resp.text())[:160].replace("\n", " ")
            raise RuntimeError(
                "Enrollment lookup returned a non-JSON response, which usually means the browser session is not "
                f"logged in to D2L. Complete SSO/MFA login and re-run. Response starts with: {snippet!r}"
            )
        for item in payload.get("Items") or []:
            org_unit = item.get("OrgUnit") or {}
            org_id = to_int(org_unit.get("Id"))
            if org_id is None or org_id in seen_ids:
                continue
            seen_ids.add(org_id)
            courses.append(item)
        next_url = payload.get("Next") or payload.get("next")
        if next_url:
            next_url = str(next_url)
            url = next_url if next_url.startswith("http") else f"{origin}{next_url}"
        else:
            url = None
        pages += 1
    return courses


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

    categories_by_id = {}
    if isinstance(cats_data, list):
        for cat in cats_data:
            cid = to_int(cat.get("Id"))
            if cid is not None:
                categories_by_id[cid] = {
                    "id": cid,
                    "name": cat.get("Name"),
                    "weight": cat.get("Weight"),
                    "max_points": cat.get("MaxPoints"),
                }

    objects_by_id = {}
    if isinstance(objs_data, list):
        for obj in objs_data:
            oid = to_int(obj.get("Id"))
            if oid is not None:
                objects_by_id[oid] = obj

    values_by_id = {}
    if isinstance(vals_data, list):
        for val in vals_data:
            oid = to_int(val.get("GradeObjectIdentifier"))
            if oid is not None:
                values_by_id[oid] = val

    items_per_category: dict[int, int] = {}
    for oid in set(objects_by_id.keys()) | set(values_by_id.keys()):
        cid = to_int((objects_by_id.get(oid) or {}).get("CategoryId"))
        if cid is not None:
            items_per_category[cid] = items_per_category.get(cid, 0) + 1

    all_ids = sorted(set(objects_by_id.keys()) | set(values_by_id.keys()))
    items = []
    graded_earned = 0.0
    graded_possible = 0.0
    weighted_earned_sum = 0.0
    weighted_possible_sum = 0.0
    total_defined_weight = 0.0

    for oid in all_ids:
        obj = objects_by_id.get(oid, {})
        val = values_by_id.get(oid, {})

        cat_id = to_int(obj.get("CategoryId"))
        cat_info = categories_by_id.get(cat_id) if cat_id else None

        points_num = val.get("PointsNumerator")
        points_den = val.get("PointsDenominator") or obj.get("MaxPoints")
        weighted_num = val.get("WeightedNumerator")
        weighted_den = val.get("WeightedDenominator")

        raw_item_weight = obj.get("Weight")
        if raw_item_weight is not None:
            effective_weight = float(raw_item_weight)
        elif weighted_den is not None:
            effective_weight = float(weighted_den)
        elif cat_info and cat_info.get("weight") is not None and cat_id in items_per_category:
            effective_weight = round(float(cat_info["weight"]) / items_per_category[cat_id], 4)
        else:
            effective_weight = None

        if effective_weight is not None:
            total_defined_weight += effective_weight

        percentage = None
        is_graded = points_num is not None and points_den not in (None, 0)
        if is_graded:
            percentage = round((float(points_num) / float(points_den)) * 100, 2)
            graded_earned += float(points_num)
            graded_possible += float(points_den)

        if weighted_num is not None and weighted_den not in (None, 0):
            weighted_earned_sum += float(weighted_num)
            weighted_possible_sum += float(weighted_den)
        elif is_graded and effective_weight is not None:
            weighted_earned_sum += (float(points_num) / float(points_den)) * effective_weight
            weighted_possible_sum += effective_weight

        items.append({
            "grade_object_id": oid,
            "name": obj.get("Name") or val.get("GradeObjectName") or f"Item_{oid}",
            "type_id": obj.get("GradeType") or val.get("GradeObjectType"),
            "category": cat_info["name"] if cat_info else None,
            "category_weight": cat_info["weight"] if cat_info else None,
            "item_weight": round(effective_weight, 2) if effective_weight is not None else None,
            "points_earned": points_num,
            "points_possible": points_den,
            "percentage": percentage,
            "weighted_earned": round(weighted_num, 3) if weighted_num is not None else (
                round((float(points_num) / float(points_den)) * effective_weight, 3)
                if (is_graded and effective_weight is not None) else None
            ),
            "weighted_possible": round(weighted_den, 3) if weighted_den is not None else (
                round(effective_weight, 3) if effective_weight is not None else None
            ),
            "displayed_grade": val.get("DisplayedGrade"),
            "comments": (val.get("Comments") or {}).get("Text"),
        })

    final_grade = None
    if isinstance(final_data, dict):
        f_num = final_data.get("PointsNumerator")
        f_den = final_data.get("PointsDenominator")
        final_grade = {
            "displayed_grade": final_data.get("DisplayedGrade"),
            "points_earned": f_num,
            "points_possible": f_den,
            "percentage": round((f_num / f_den) * 100, 2) if (f_num is not None and f_den) else None,
        }

    computed_standing_pct = None
    if final_grade and final_grade.get("percentage") is not None:
        computed_standing_pct = final_grade["percentage"]
    elif weighted_possible_sum > 0:
        computed_standing_pct = round((weighted_earned_sum / weighted_possible_sum) * 100, 2)
    elif graded_possible > 0:
        computed_standing_pct = round((graded_earned / graded_possible) * 100, 2)

    weight_cap = round(total_defined_weight, 2) if total_defined_weight > 0 else 100.0
    weight_completed = round(weighted_possible_sum, 2) if weighted_possible_sum > 0 else 0.0
    weight_remaining = round(max(0.0, weight_cap - weight_completed), 2)
    weighted_earned_total = round(weighted_earned_sum, 2) if weighted_possible_sum > 0 else None

    return {
        "org_unit_id": org_id,
        "course_name": course_name,
        "standing_percentage": computed_standing_pct,
        "weighted_points_earned": weighted_earned_total,
        "weight_completed_pct": weight_completed,
        "weight_remaining_pct": weight_remaining,
        "total_defined_weight_pct": weight_cap,
        "graded_points_earned": round(graded_earned, 2),
        "graded_points_possible": round(graded_possible, 2),
        "api_statuses": {
            "values": vals_status,
            "objects": objs_status,
            "categories": cats_status,
            "final": final_status,
        },
        "final_grade": final_grade,
        "categories": list(categories_by_id.values()),
        "items": items,
    }


def load_previous_snapshot() -> dict | None:
    """Load the latest readable archived grades snapshot from grades/history."""
    if not GRADES_HISTORY_DIR.exists():
        return None
    snapshots = sorted(GRADES_HISTORY_DIR.glob("*.json"), reverse=True)
    for snapshot in snapshots:
        try:
            data = json.loads(snapshot.read_text(encoding="utf-8"))
            if isinstance(data, dict) and isinstance(data.get("courses"), list):
                return data
        except Exception:
            print(f"[WARN] Skipping unreadable grade snapshot {snapshot.name}")
    return None


def enrich_grade_intelligence(current_courses: list[dict], prev_snapshot: dict | None) -> list[dict]:
    """Attach score deltas against the prior snapshot and flag item-level changes."""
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
    tmp_path = out_path.with_name(f".{out_path.name}.tmp")
    with tmp_path.open("w", newline="", encoding="utf-8-sig") as f:
        writer = csv.DictWriter(f, fieldnames=CSV_FIELDNAMES)
        writer.writeheader()

        for course in courses_grades:
            items = course.get("items") or []
            if not items:
                writer.writerow({
                    "org_unit_id": course.get("org_unit_id"),
                    "course_name": course.get("course_name"),
                    "course_standing_pct": course.get("standing_percentage"),
                    "course_standing_delta_pct": course.get("standing_delta"),
                    "course_weight_completed_pct": course.get("weight_completed_pct"),
                    "course_weight_remaining_pct": course.get("weight_remaining_pct"),
                    "item_name": "(No grade items)",
                })
                continue

            for item in items:
                writer.writerow({
                    "org_unit_id": course.get("org_unit_id"),
                    "course_name": course.get("course_name"),
                    "course_standing_pct": course.get("standing_percentage"),
                    "course_standing_delta_pct": course.get("standing_delta"),
                    "course_weight_completed_pct": course.get("weight_completed_pct"),
                    "course_weight_remaining_pct": course.get("weight_remaining_pct"),
                    "grade_object_id": item.get("grade_object_id"),
                    "category": item.get("category"),
                    "category_weight_pct": item.get("category_weight"),
                    "item_name": item.get("name"),
                    "item_weight_pct": item.get("item_weight"),
                    "points_earned": item.get("points_earned"),
                    "points_possible": item.get("points_possible"),
                    "percentage": item.get("percentage"),
                    "delta_percentage": item.get("delta_percentage"),
                    "weighted_earned": item.get("weighted_earned"),
                    "weighted_possible": item.get("weighted_possible"),
                    "displayed_grade": item.get("displayed_grade"),
                    "comments": item.get("comments"),
                })
    os.replace(tmp_path, out_path)


def render_grades_dashboard_png(courses_grades: list[dict], generated_at: str, out_path: Path) -> bool:
    """Render an executive grade intelligence PNG dashboard with standing, weight progress, and deltas."""
    if not HAS_MATPLOTLIB:
        print("[WARN] matplotlib is not installed; skipping dashboard.png generation.")
        return False

    plt.rcParams["font.sans-serif"] = "DejaVu Sans"

    if not courses_grades:
        fig, ax = plt.subplots(figsize=(10, 3.2), dpi=150)
        fig.patch.set_facecolor("#0F172A")
        ax.set_facecolor("#0F172A")
        ax.axis("off")
        ax.text(0.5, 0.62, "D2L Grade Intelligence Dashboard", ha="center", va="center",
                fontsize=14, fontweight="bold", color="#F8FAFC")
        ax.text(0.5, 0.36, f"No active courses found. Snapshot: {generated_at}",
                ha="center", va="center", fontsize=9.5, color="#94A3B8")
        out_path.parent.mkdir(parents=True, exist_ok=True)
        fig.savefig(out_path, facecolor=fig.get_facecolor())
        plt.close(fig)
        return True
    fig = plt.figure(figsize=(14, max(6.2, 1.15 * len(courses_grades) + 2.8)), dpi=150)
    fig.patch.set_facecolor("#0F172A")

    gs = fig.add_gridspec(
        2,
        2,
        height_ratios=[3.2, 1.45],
        width_ratios=[1.35, 1.0],
        hspace=0.45,
        wspace=0.16,
        left=0.22,
        right=0.96,
        top=0.84,
        bottom=0.09,
    )
    ax_bar = fig.add_subplot(gs[0, 0])
    ax_wt = fig.add_subplot(gs[0, 1])
    ax_tbl = fig.add_subplot(gs[1, :])

    fig.suptitle("D2L Grade Intelligence Dashboard", fontsize=15, fontweight="bold", color="#F8FAFC", y=0.95)
    fig.text(0.5, 0.905, f"Snapshot: {generated_at}", ha="center", fontsize=9.5, color="#94A3B8")

    ordered = list(reversed(courses_grades))
    labels = [c["course_name"][:32] for c in ordered]
    y_pos = list(range(len(ordered)))

    ax_bar.set_facecolor("#1E293B")
    ax_bar.tick_params(colors="#E2E8F0", labelsize=9.5)
    for spine in ("top", "right"):
        ax_bar.spines[spine].set_visible(False)
    for spine in ("bottom", "left"):
        ax_bar.spines[spine].set_color("#475569")
    ax_bar.set_xlim(0, 114)
    ax_bar.set_xlabel("Standing (%)", color="#CBD5E1", fontsize=9.5)
    ax_bar.set_title("Course Standing & Snapshot Delta", loc="left", color="#F8FAFC", fontsize=11, fontweight="bold", pad=10)
    ax_bar.axvline(80, color="#64748B", linestyle="--", linewidth=1, alpha=0.75)

    values = [c["standing_percentage"] if c.get("standing_percentage") is not None else 0.0 for c in ordered]
    has_val = [c.get("standing_percentage") is not None for c in ordered]

    colors = []
    for pct, valid in zip(values, has_val):
        if not valid:
            colors.append("#475569")
        elif pct >= 80:
            colors.append("#10B981")
        elif pct >= 70:
            colors.append("#38BDF8")
        elif pct >= 60:
            colors.append("#F59E0B")
        else:
            colors.append("#EF4444")

    bars = ax_bar.barh(y_pos, values, height=0.56, color=colors, edgecolor="none")
    ax_bar.set_yticks(y_pos)
    ax_bar.set_yticklabels(labels, color="#F1F5F9", fontsize=9.5)

    for bar, course, valid in zip(bars, ordered, has_val):
        pct = course.get("standing_percentage")
        delta = course.get("standing_delta")
        delta_str = f" ({delta:+.2f}%)" if delta is not None else ""
        text_label = f"{pct:.2f}%{delta_str}" if valid else "N/A"
        ax_bar.text(
            min(bar.get_width() + 1.4, 112.0),
            bar.get_y() + bar.get_height() / 2,
            text_label,
            va="center",
            ha="left",
            color="#F8FAFC",
            fontsize=8.8,
            fontweight="bold",
        )

    ax_wt.set_facecolor("#1E293B")
    ax_wt.tick_params(colors="#E2E8F0", labelsize=9.5)
    for spine in ("top", "right"):
        ax_wt.spines[spine].set_visible(False)
    for spine in ("bottom", "left"):
        ax_wt.spines[spine].set_color("#475569")
    ax_wt.set_xlim(0, 118)
    ax_wt.set_xlabel("Course Weight (%)", color="#CBD5E1", fontsize=9.5)
    ax_wt.set_title("Weight Progress (Earned / Lost / Remaining)", loc="left", color="#F8FAFC", fontsize=11, fontweight="bold", pad=10)
    ax_wt.set_yticks(y_pos)
    ax_wt.set_yticklabels([""] * len(ordered))

    earned_w = []
    lost_w = []
    rem_w = []
    for c in ordered:
        w_comp = float(c.get("weight_completed_pct") or 0.0)
        w_rem = float(c.get("weight_remaining_pct") or 0.0)
        w_earn = float(c.get("weighted_points_earned") or 0.0)
        w_lost = max(0.0, round(w_comp - w_earn, 2))
        earned_w.append(w_earn)
        lost_w.append(w_lost)
        rem_w.append(w_rem)

    ax_wt.barh(y_pos, earned_w, height=0.56, color="#10B981", label="Earned Weight")
    ax_wt.barh(y_pos, lost_w, left=earned_w, height=0.56, color="#EF4444", alpha=0.85, label="Lost Weight")
    left_rem = [e + l for e, l in zip(earned_w, lost_w)]
    ax_wt.barh(y_pos, rem_w, left=left_rem, height=0.56, color="#334155", label="Remaining Weight")

    for idx, c in enumerate(ordered):
        w_comp = float(c.get("weight_completed_pct") or 0.0)
        w_cap = float(c.get("total_defined_weight_pct") or 100.0)
        total_bar = left_rem[idx] + rem_w[idx]
        ax_wt.text(
            min(total_bar + 1.5, 116.0),
            y_pos[idx],
            f"{w_comp:.1f}/{w_cap:.0f}%",
            va="center",
            ha="left",
            color="#CBD5E1",
            fontsize=8.5,
            fontweight="bold",
        )

    ax_wt.legend(loc="lower right", frameon=True, facecolor="#0F172A", edgecolor="#334155", labelcolor="#E2E8F0", fontsize=8)

    ax_tbl.set_facecolor("#0F172A")
    ax_tbl.axis("off")

    recent_rows = []
    for c in courses_grades:
        for ch in c.get("changed_items") or []:
            d_txt = f"{ch['delta_pct']:+.2f}%" if ch.get("delta_pct") is not None else "New"
            curr_txt = f"{ch['curr_pct']:.2f}%" if ch.get("curr_pct") is not None else "—"
            recent_rows.append([c["course_name"][:28], ch["name"][:44], curr_txt, d_txt])

    if not recent_rows:
        recent_rows = [["—", "No score deltas detected vs. prior snapshot", "—", "—"]]

    table = ax_tbl.table(
        cellText=recent_rows[:6],
        colLabels=["Course", "Updated Item", "Current %", "Delta"],
        colWidths=[0.26, 0.46, 0.14, 0.14],
        loc="center",
        cellLoc="left",
    )
    table.auto_set_font_size(False)
    table.set_fontsize(8.5)
    for (row_idx, _col_idx), cell in table.get_celld().items():
        cell.set_edgecolor("#334155")
        if row_idx == 0:
            cell.set_facecolor("#1E293B")
            cell.set_text_props(color="#93C5FD", fontweight="bold")
        else:
            cell.set_facecolor("#162032")
            cell.set_text_props(color="#E2E8F0")

    out_path.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(out_path, facecolor=fig.get_facecolor())
    plt.close(fig)
    return True


def render_grades_markdown(courses_grades: list[dict], generated_at: str) -> str:
    lines = [
        "# D2L Course Grades Intelligence Report",
        f"_Generated: {generated_at}_",
        "",
    ]

    for course in courses_grades:
        lines.append(f"## {course['course_name']} (`{course['org_unit_id']}`)")

        standing = course.get("standing_percentage")
        delta = course.get("standing_delta")
        final_g = course.get("final_grade") or {}
        w_comp = course.get("weight_completed_pct")
        w_rem = course.get("weight_remaining_pct")
        w_earned = course.get("weighted_points_earned")

        meta_parts = []
        if final_g.get("displayed_grade"):
            meta_parts.append(f"**Displayed Final:** {final_g['displayed_grade']}")
        if standing is not None:
            d_str = f" ({delta:+.2f}% vs prior)" if delta is not None else ""
            meta_parts.append(f"**Standing:** {standing:.2f}%{d_str}")
        if w_comp is not None:
            earned_str = f"{w_earned:.2f}% earned / " if w_earned is not None else ""
            meta_parts.append(f"**Course Weight Progress:** {earned_str}{w_comp:.2f}% graded, {w_rem:.2f}% remaining")
        if meta_parts:
            lines.append(" | ".join(meta_parts))
        lines.append("")

        items = course.get("items") or []
        if not items:
            lines.append("_No grade items available or accessible._")
            lines.append("")
            continue

        lines.append("| Category | Grade Item | Score | % | Delta | Item Weight | Weighted Score | Displayed |")
        lines.append("| :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- |")

        for item in items:
            cat = item["category"] or "—"
            if item["category_weight"] is not None:
                cat = f"{cat} ({item['category_weight']}%)"

            name = str(item["name"]).replace("|", "\\|")

            if item["points_earned"] is not None and item["points_possible"] is not None:
                score = f"{item['points_earned']} / {item['points_possible']}"
            elif item["points_possible"] is not None:
                score = f"— / {item['points_possible']}"
            else:
                score = "—"

            pct = f"{item['percentage']}%" if item["percentage"] is not None else "—"
            i_delta = item.get("delta_percentage")
            delta_cell = f"{i_delta:+.2f}%" if i_delta is not None else "—"
            weight = f"{item['item_weight']}%" if item["item_weight"] is not None else "—"

            if item["weighted_earned"] is not None and item["weighted_possible"] is not None:
                w_score = f"{item['weighted_earned']} / {item['weighted_possible']}"
            else:
                w_score = "—"

            disp = str(item["displayed_grade"] or "—").replace("|", "\\|")

            lines.append(f"| {cat} | {name} | {score} | {pct} | {delta_cell} | {weight} | {w_score} | {disp} |")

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
    write_text_atomic(gov_dir / "content_manifest.json", json.dumps(payload, indent=2))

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

    write_text_atomic(gov_dir / "content_manifest.md", "\n".join(md_lines) + "\n")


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
    try:
        state_prefix = course_dir.relative_to(OUTPUT_DIR).as_posix()
    except ValueError:
        state_prefix = course_dir.name
    state_key = f"{state_prefix}::{entry.get('topic_id')}::{entry.get('title')}"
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

    file_resp = await api_get_with_retry(api, entry["url"], headers=req_headers or None)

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

    # If file already exists and headers match previous download, verify hash/skip redundant write
    if (
        not force_download
        and target_path.exists()
        and target_path.stat().st_size > 0
        and prev.get("rel_path") == rel_display
        and (
            (resp_etag and prev.get("etag") == resp_etag)
            or (resp_last_mod and prev.get("last_modified") == resp_last_mod)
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

    target_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = target_path.with_name(f".{target_path.name}.tmp")
    tmp_path.write_bytes(body)
    os.replace(tmp_path, target_path)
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

    if sync_grades:
        GRADES_DIR.mkdir(parents=True, exist_ok=True)
        GRADES_HISTORY_DIR.mkdir(parents=True, exist_ok=True)
        GRADES_COURSES_DIR.mkdir(parents=True, exist_ok=True)

    if migrate_legacy_layout(sync_state):
        save_sync_state(sync_state_path, sync_state)
    file_state = sync_state.setdefault("files", {})

    async with async_playwright() as p:
        context = await p.chromium.launch_persistent_context(
            user_data_dir=str(PROFILE_DIR),
            headless=args.headless,
        )
        try:
            page = context.pages[0] if context.pages else await context.new_page()
            try:
                await page.goto(home_url, wait_until="domcontentloaded")
            except Exception as exc:
                print(f"[WARN] Could not load {home_url}: {exc}")

            if not args.no_prompt and not args.headless:
                print("Sign in in the browser if prompted, then press ENTER.")
                await asyncio.to_thread(input)
            else:
                await asyncio.sleep(2)

            origin = home_url.split("/d2l/")[0].rstrip("/")
            page_origin = page.url.split("/d2l/")[0].rstrip("/")
            if not origin.startswith("http"):
                origin = page_origin
            if not origin.startswith("http"):
                origin = home_url.rstrip("/").split("/d2l")[0]
            if "/d2l/" not in page.url:
                print(
                    "[WARN] The browser does not appear to be on a D2L page. If SSO/MFA is still open, finish "
                    "the login in the window and re-run (or omit --headless)."
                )
            api = context.request

            courses = await fetch_active_courses(api, origin)
            print(f"Discovered {len(courses)} active courses (mode: {sync_mode}, force: {args.force}).")
            if not courses:
                print("[WARN] No active courses found. Existing downloads and grade outputs will be left unchanged.")

            total_saved = 0
            total_updated = 0
            total_skipped = 0
            grade_failures = 0
            all_grades: list[dict] = []
            used_dirs: dict[tuple[str, str], int] = {}

            try:
                for item in courses:
                    org_unit = item.get("OrgUnit") or {}
                    org_id = to_int(org_unit.get("Id"))
                    if org_id is None:
                        continue
                    raw_course_name = org_unit.get("Name") or f"Course_{org_id}"
                    semester = sanitize_name(detect_semester(raw_course_name, org_unit))
                    course_name = sanitize_name(raw_course_name)
                    dir_key = (semester, course_name)
                    if dir_key in used_dirs and used_dirs[dir_key] != org_id:
                        course_name = sanitize_name(f"{course_name} ({org_id})")
                        dir_key = (semester, course_name)
                    used_dirs[dir_key] = org_id

                    course_dir = OUTPUT_DIR / semester / course_name
                    course_dir.mkdir(parents=True, exist_ok=True)

                    if sync_grades:
                        try:
                            course_grades = await fetch_course_grades(api, origin, org_id, course_name)
                            all_grades.append(course_grades)
                            per_course_json = GRADES_COURSES_DIR / semester / f"{org_id}_{course_name}.json"
                            per_course_csv = GRADES_COURSES_DIR / semester / f"{org_id}_{course_name}.csv"
                            write_text_atomic(per_course_json, json.dumps(course_grades, indent=2))
                            export_grades_csv([course_grades], per_course_csv)
                            print(f"[GRADES] {course_name}: {len(course_grades['items'])} items -> {per_course_json.name} & .csv")
                        except Exception as exc:
                            grade_failures += 1
                            print(f"[WARN] Grade sync failed for {course_name}: {exc}")

                    if sync_docs:
                        try:
                            toc_resp = await api_get_with_retry(
                                api, f"{origin}/d2l/api/le/{LE_API_VERSION}/{org_id}/content/toc"
                            )
                            if not toc_resp.ok:
                                print(f"[SKIP TOC] {course_name} (HTTP {toc_resp.status})")
                            else:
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
                                    try:
                                        status, rel_display = await sync_course_file_incremental(
                                            api=api,
                                            entry=entry,
                                            course_dir=course_dir,
                                            course_name=course_name,
                                            file_state=file_state,
                                            force_download=args.force,
                                        )
                                    except Exception as exc:
                                        print(f"  [WARN] Failed {entry.get('title')}: {exc}")
                                        status, rel_display = "failed", ""
                                    if rel_display:
                                        downloaded_rel_paths.append(rel_display)
                                    if status == "saved":
                                        total_saved += 1
                                    elif status == "updated":
                                        total_updated += 1
                                    elif status == "skipped":
                                        total_skipped += 1

                                write_course_governance_index(course_dir, course_name, link_entries, downloaded_rel_paths)
                        except Exception as exc:
                            print(f"[WARN] Content sync failed for {course_name}: {exc}")
            finally:
                save_sync_state(sync_state_path, sync_state)

            now_utc = datetime.now(timezone.utc)
            timestamp_human = now_utc.strftime("%Y-%m-%d %H:%M:%S UTC")
            timestamp_slug = now_utc.strftime("%Y%m%d_%H%M%S")

            print(f"\nSync complete ({sync_mode}).")

            if sync_docs:
                print(f"Content Files -> New: {total_saved}, Updated: {total_updated}, Unchanged/Skipped: {total_skipped}")

            if sync_grades:
                if grade_failures:
                    print(f"[WARN] {grade_failures} course(s) failed grade sync.")
                if not all_grades:
                    print("[WARN] No grades fetched; existing grade outputs were left unchanged.")
                else:
                    prev_snapshot = load_previous_snapshot()
                    enriched_grades = enrich_grade_intelligence(all_grades, prev_snapshot)

                    snapshot_payload = {
                        "generated_at": timestamp_human,
                        "courses": enriched_grades,
                    }

                    master_json_path = GRADES_DIR / "all_grades.json"
                    master_csv_path = GRADES_DIR / "all_grades.csv"
                    master_md_path = GRADES_DIR / "all_grades.md"
                    history_json_path = GRADES_HISTORY_DIR / f"{timestamp_slug}_grades.json"
                    dashboard_png_path = GRADES_DIR / "dashboard.png"

                    serialized = json.dumps(snapshot_payload, indent=2)
                    write_text_atomic(master_json_path, serialized)
                    write_text_atomic(history_json_path, serialized)
                    export_grades_csv(enriched_grades, master_csv_path)
                    write_text_atomic(
                        master_md_path,
                        render_grades_markdown(enriched_grades, timestamp_human),
                    )
                    try:
                        render_grades_dashboard_png(enriched_grades, timestamp_human, dashboard_png_path)
                    except Exception as exc:
                        print(f"[WARN] Could not render dashboard.png: {exc}")

                    print("Grades vault outputs:")
                    print(f"  - {master_json_path}")
                    print(f"  - {master_csv_path}")
                    print(f"  - {master_md_path}")
                    print(f"  - {history_json_path}")
                    print(f"  - {dashboard_png_path}")
        finally:
            await context.close()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        print("\nCancelled.")
    except RuntimeError as exc:
        print(f"[ERROR] {exc}")
        sys.exit(1)
