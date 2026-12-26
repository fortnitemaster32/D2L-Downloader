import argparse
import asyncio
import csv
import hashlib
import json
import os
import re
import shutil
import sys
from datetime import datetime
from pathlib import Path
from urllib.parse import unquote
from playwright.async_api import APIRequestContext, async_playwright

## pip install playwright
## playwright install chromium

# Optional URL overrides (first match wins): --url, D2L_HOME_URL env var, ./d2l_settings.local.json,
# then the constant below. Keep the constant empty so personal URLs are never committed.
D2L_HOME_URL = ""
SETTINGS_PATH = Path("./d2l_settings.local.json")
OUTPUT_DIR = Path("./d2l_downloads")
GRADES_DIR = OUTPUT_DIR / "grades"
PROFILE_DIR = Path("./.d2l_profile")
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
    "grade_object_id",
    "item_name",
    "item_type",
    "category",
    "category_weight",
    "item_weight",
    "points_earned",
    "points_possible",
    "percentage",
    "displayed_grade",
    "comments",
    "final_grade_displayed",
    "final_points_earned",
    "final_points_possible",
    "final_percentage",
]


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Sync D2L Brightspace course files and a simple grades CSV."
    )
    parser.add_argument(
        "-m",
        "--mode",
        choices=["both", "grades", "docs"],
        default=None,
        help="Sync scope: 'both' (default), 'grades' (grades CSV only), or 'docs' (files & governance).",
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
    print("\nScope  [1] both  [2] grades  [3] docs")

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


def normalize_id(value):
    if value is None:
        return None
    parsed = to_int(value)
    return parsed if parsed is not None else str(value)


def as_float(value):
    try:
        if value is None or isinstance(value, bool):
            return None
        return float(value)
    except (TypeError, ValueError):
        return None


async def fetch_course_grade_rows(
    api: APIRequestContext,
    origin: str,
    org_id: int,
    course_name: str,
) -> list[dict]:
    """Fetch raw gradebook values and flatten them into CSV-friendly rows."""
    base = f"{origin}/d2l/api/le/{LE_API_VERSION}/{org_id}/grades"
    (
        (_vals_status, vals_data),
        (_objs_status, objs_data),
        (_cats_status, cats_data),
        (_final_status, final_data),
    ) = await asyncio.gather(
        fetch_json_safe(api, f"{base}/values/myGradeValues/"),
        fetch_json_safe(api, f"{base}/"),
        fetch_json_safe(api, f"{base}/categories/"),
        fetch_json_safe(api, f"{base}/final/values/myGradeValue"),
    )

    categories_by_id = {}
    if isinstance(cats_data, list):
        for cat in cats_data:
            if not isinstance(cat, dict):
                continue
            cid = normalize_id(cat.get("Id"))
            if cid is not None:
                categories_by_id[cid] = cat

    objects_by_id = {}
    if isinstance(objs_data, list):
        for obj in objs_data:
            if not isinstance(obj, dict):
                continue
            oid = normalize_id(obj.get("Id"))
            if oid is not None:
                objects_by_id[oid] = obj

    values_by_id = {}
    if isinstance(vals_data, list):
        for val in vals_data:
            if not isinstance(val, dict):
                continue
            oid = normalize_id(val.get("GradeObjectIdentifier"))
            if oid is not None:
                values_by_id[oid] = val

    final_fields = {
        "final_grade_displayed": None,
        "final_points_earned": None,
        "final_points_possible": None,
        "final_percentage": None,
    }
    if isinstance(final_data, dict):
        f_num = as_float(final_data.get("PointsNumerator"))
        f_den = as_float(final_data.get("PointsDenominator"))
        final_fields = {
            "final_grade_displayed": final_data.get("DisplayedGrade"),
            "final_points_earned": f_num,
            "final_points_possible": f_den,
            "final_percentage": (
                round((f_num / f_den) * 100, 2)
                if (f_num is not None and f_den not in (None, 0))
                else None
            ),
        }

    all_ids = sorted(
        set(objects_by_id.keys()) | set(values_by_id.keys()),
        key=lambda value: (isinstance(value, str), value),
    )
    rows: list[dict] = []
    for oid in all_ids:
        obj = objects_by_id.get(oid, {})
        val = values_by_id.get(oid, {})
        cat_id = normalize_id(obj.get("CategoryId"))
        cat = categories_by_id.get(cat_id) if cat_id is not None else None

        points_num = as_float(val.get("PointsNumerator"))
        points_den = as_float(val.get("PointsDenominator"))
        if points_den is None:
            points_den = as_float(obj.get("MaxPoints"))
        percentage = (
            round((points_num / points_den) * 100, 2)
            if (points_num is not None and points_den not in (None, 0))
            else None
        )
        comments_value = val.get("Comments")
        comments = (
            comments_value.get("Text")
            if isinstance(comments_value, dict)
            else comments_value
        )
        rows.append({
            "org_unit_id": org_id,
            "course_name": course_name,
            "grade_object_id": oid,
            "item_name": obj.get("Name") or val.get("GradeObjectName") or f"Item_{oid}",
            "item_type": obj.get("GradeType") or val.get("GradeObjectType"),
            "category": cat.get("Name") if isinstance(cat, dict) else None,
            "category_weight": cat.get("Weight") if isinstance(cat, dict) else None,
            "item_weight": obj.get("Weight"),
            "points_earned": points_num,
            "points_possible": points_den,
            "percentage": percentage,
            "displayed_grade": val.get("DisplayedGrade"),
            "comments": comments,
            **final_fields,
        })

    if not rows and any(value is not None for value in final_fields.values()):
        rows.append({
            "org_unit_id": org_id,
            "course_name": course_name,
            "grade_object_id": None,
            "item_name": "(final grade)",
            "item_type": None,
            "category": None,
            "category_weight": None,
            "item_weight": None,
            "points_earned": None,
            "points_possible": None,
            "percentage": None,
            "displayed_grade": None,
            "comments": None,
            **final_fields,
        })
    return rows


def load_existing_grade_rows(path: Path) -> list[dict]:
    """Read prior CSV rows so closed/inaccessible courses keep their last known grades."""
    if not path.exists():
        return []
    try:
        with path.open(encoding="utf-8-sig", newline="") as f:
            reader = csv.DictReader(f)
            rows = []
            for raw in reader:
                row = {field: raw.get(field) for field in CSV_FIELDNAMES}
                # Map column names from the older dashboard-oriented CSV format.
                if not row.get("category_weight") and raw.get("category_weight_pct"):
                    row["category_weight"] = raw.get("category_weight_pct")
                if not row.get("item_weight") and raw.get("item_weight_pct"):
                    row["item_weight"] = raw.get("item_weight_pct")
                rows.append(row)
            return rows
    except Exception as exc:
        print(f"[WARN] Could not read existing grade CSV: {exc}")
        return []


def merge_grade_rows(existing_rows: list[dict], refreshed_by_org: dict[str, list[dict]]) -> list[dict]:
    """Replace rows only for courses refreshed this run; keep rows for closed/unavailable courses."""
    if not refreshed_by_org:
        return existing_rows
    merged: list[dict] = []
    emitted: set[str] = set()
    for row in existing_rows:
        org_key = str(row.get("org_unit_id") or "")
        if org_key in refreshed_by_org:
            if org_key not in emitted:
                merged.extend(refreshed_by_org[org_key])
                emitted.add(org_key)
        else:
            merged.append(row)
    for org_key, rows in refreshed_by_org.items():
        if org_key not in emitted:
            merged.extend(rows)
    return merged


def export_grades_csv(rows: list[dict], out_path: Path) -> None:
    """Write all grade rows to one simple CSV file atomically."""
    out_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = out_path.with_name(f".{out_path.name}.tmp")
    with tmp_path.open("w", newline="", encoding="utf-8-sig") as f:
        writer = csv.DictWriter(f, fieldnames=CSV_FIELDNAMES, extrasaction="ignore")
        writer.writeheader()
        for row in rows:
            writer.writerow(row)
    os.replace(tmp_path, out_path)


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
                print("[WARN] No active courses found. Existing downloads and grade CSV will be left unchanged.")

            total_saved = 0
            total_updated = 0
            total_skipped = 0
            grade_failures = 0
            refreshed_by_org: dict[str, list[dict]] = {}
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
                            course_rows = await fetch_course_grade_rows(api, origin, org_id, course_name)
                            if course_rows:
                                refreshed_by_org[str(org_id)] = course_rows
                                print(f"[GRADES] {course_name}: {len(course_rows)} rows")
                            else:
                                print(f"[GRADES] {course_name}: no rows (keeping existing CSV rows)")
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

            print(f"\nSync complete ({sync_mode}).")

            if sync_docs:
                print(f"Content Files -> New: {total_saved}, Updated: {total_updated}, Unchanged/Skipped: {total_skipped}")

            if sync_grades:
                if grade_failures:
                    print(f"[WARN] {grade_failures} course(s) failed grade sync.")
                csv_path = GRADES_DIR / "all_grades.csv"
                existing_rows = load_existing_grade_rows(csv_path)
                if refreshed_by_org:
                    merged_rows = merge_grade_rows(existing_rows, refreshed_by_org)
                    export_grades_csv(merged_rows, csv_path)
                    print(f"Grades CSV -> {csv_path}")
                elif existing_rows:
                    print("[WARN] No grades fetched; existing grade CSV was left unchanged.")
                else:
                    print("[WARN] No grades fetched; no grade CSV was written.")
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
