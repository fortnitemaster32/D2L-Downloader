import asyncio
import json
import re
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import unquote
from playwright.async_api import APIRequestContext, async_playwright

## pip install playwright
## playwright install chromium

D2L_HOME_URL = ""
OUTPUT_DIR = Path("./d2l_downloads")
PROFILE_DIR = Path("./d2l_profile")
LE_API_VERSION = "1.67"
LP_API_VERSION = "1.43"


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


def collect_file_topics(origin: str, org_unit_id: int, modules: list, results: list) -> None:
    for mod in modules or []:
        for topic in mod.get("Topics") or []:
            if topic.get("TypeIdentifier") == "File" and topic.get("Url"):
                topic_id = topic.get("TopicId")
                download_url = (
                    f"{origin}/d2l/le/content/{org_unit_id}/topics/files/download/{topic_id}/DirectFileTopicDownload"
                )
                results.append({
                    "title": topic.get("Title") or f"topic_{topic_id}",
                    "url": download_url,
                })
        if mod.get("Modules"):
            collect_file_topics(origin, org_unit_id, mod["Modules"], results)


async def fetch_json_safe(api: APIRequestContext, url: str) -> tuple[int, dict | list | None]:
    resp = await api.get(url)
    if not resp.ok:
        return resp.status, None
    try:
        return resp.status, await resp.json()
    except Exception:
        return resp.status, None


async def fetch_course_grades(api: APIRequestContext, origin: str, org_id: int, course_name: str) -> dict:
    base = f"{origin}/d2l/api/le/{LE_API_VERSION}/{org_id}/grades"

    # Fetch grade values, grade definitions, categories, and final grade concurrently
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
            cid = cat.get("Id")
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
            oid = obj.get("Id")
            if oid is not None:
                objects_by_id[oid] = obj

    values_by_id = {}
    if isinstance(vals_data, list):
        for val in vals_data:
            oid = val.get("GradeObjectIdentifier")
            if oid is not None:
                # D2L returns GradeObjectIdentifier as a string in myGradeValues
                values_by_id[int(oid)] = val

    # Merge grade definitions and student values
    all_ids = sorted(set(objects_by_id.keys()) | set(values_by_id.keys()))
    items = []

    for oid in all_ids:
        obj = objects_by_id.get(oid, {})
        val = values_by_id.get(oid, {})

        cat_id = obj.get("CategoryId")
        cat_info = categories_by_id.get(cat_id) if cat_id else None

        points_num = val.get("PointsNumerator")
        points_den = val.get("PointsDenominator") or obj.get("MaxPoints")
        weighted_num = val.get("WeightedNumerator")
        weighted_den = val.get("WeightedDenominator")
        item_weight = obj.get("Weight") if obj.get("Weight") is not None else weighted_den

        percentage = None
        if points_num is not None and points_den:
            percentage = round((points_num / points_den) * 100, 2)

        items.append({
            "grade_object_id": oid,
            "name": obj.get("Name") or val.get("GradeObjectName") or f"Item_{oid}",
            "type_id": obj.get("GradeType") or val.get("GradeObjectType"),
            "category": cat_info["name"] if cat_info else None,
            "category_weight": cat_info["weight"] if cat_info else None,
            "item_weight": item_weight,
            "points_earned": points_num,
            "points_possible": points_den,
            "percentage": percentage,
            "weighted_earned": weighted_num,
            "weighted_possible": weighted_den,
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

    return {
        "org_unit_id": org_id,
        "course_name": course_name,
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


def render_grades_markdown(courses_grades: list[dict], generated_at: str) -> str:
    lines = [
        "# D2L Course Grades Summary",
        f"_Generated: {generated_at}_",
        "",
    ]

    for course in courses_grades:
        lines.append(f"## {course['course_name']} (`{course['org_unit_id']}`)")
        final_g = course.get("final_grade")
        if final_g and final_g.get("displayed_grade"):
            lines.append(f"**Final Grade:** {final_g['displayed_grade']}")
        lines.append("")

        items = course.get("items") or []
        if not items:
            lines.append("_No grade items available or accessible._")
            lines.append("")
            continue

        lines.append("| Category | Grade Item | Score | % | Item Weight | Weighted Score | Displayed |")
        lines.append("| :--- | :--- | :--- | :--- | :--- | :--- | :--- |")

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
            weight = f"{item['item_weight']}%" if item["item_weight"] is not None else "—"

            if item["weighted_earned"] is not None and item["weighted_possible"] is not None:
                w_score = f"{item['weighted_earned']} / {item['weighted_possible']}"
            else:
                w_score = "—"

            disp = str(item["displayed_grade"] or "—").replace("|", "\\|")

            lines.append(f"| {cat} | {name} | {score} | {pct} | {weight} | {w_score} | {disp} |")

        lines.append("")

    return "\n".join(lines)


async def main() -> None:
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    PROFILE_DIR.mkdir(parents=True, exist_ok=True)

    async with async_playwright() as p:
        context = await p.chromium.launch_persistent_context(
            user_data_dir=str(PROFILE_DIR),
            headless=False,
        )
        page = context.pages[0] if context.pages else await context.new_page()
        await page.goto(D2L_HOME_URL, wait_until="domcontentloaded")

        print("Complete SSO/MFA login in the browser window if prompted, then press ENTER here...")
        await asyncio.to_thread(input)

        origin = page.url.split("/d2l/")[0].rstrip("/")
        api = context.request

        enroll_resp = await api.get(
            f"{origin}/d2l/api/lp/{LP_API_VERSION}/enrollments/myenrollments/?orgUnitTypeId=3&isActive=true"
        )
        if not enroll_resp.ok:
            raise RuntimeError(f"Enrollment lookup failed with status {enroll_resp.status}. Verify D2L_HOME_URL.")

        courses = (await enroll_resp.json()).get("Items") or []
        print(f"Discovered {len(courses)} active courses.")

        total_saved = 0
        total_skipped = 0
        all_grades = []

        for item in courses:
            org_unit = item.get("OrgUnit") or {}
            org_id = org_unit.get("Id")
            course_name = sanitize_name(org_unit.get("Name") or f"Course_{org_id}")
            if not org_id:
                continue

            course_dir = OUTPUT_DIR / course_name
            course_dir.mkdir(parents=True, exist_ok=True)

            # 1. Fetch and save course grades
            course_grades = await fetch_course_grades(api, origin, org_id, course_name)
            all_grades.append(course_grades)
            (course_dir / "grades.json").write_text(json.dumps(course_grades, indent=2), encoding="utf-8")
            print(f"[GRADES] {course_name}: {len(course_grades['items'])} items exported")

            # 2. Fetch and download course content files
            toc_resp = await api.get(f"{origin}/d2l/api/le/{LE_API_VERSION}/{org_id}/content/toc")
            if not toc_resp.ok:
                print(f"[SKIP TOC] {course_name} (HTTP {toc_resp.status})")
                continue

            toc_json = await toc_resp.json()
            topics = []
            collect_file_topics(origin, org_id, toc_json.get("Modules") or [], topics)

            for entry in topics:
                file_resp = await api.get(entry["url"])
                if not file_resp.ok:
                    print(f"  [WARN] Failed {entry['title']} (HTTP {file_resp.status})")
                    continue

                disposition = file_resp.headers.get("content-disposition", "")
                filename = extract_filename(entry["title"], disposition)
                target_path = course_dir / filename

                if target_path.exists() and target_path.stat().st_size > 0:
                    total_skipped += 1
                    continue

                body = await file_resp.body()
                target_path.write_bytes(body)
                total_saved += 1
                print(f"  [SAVED] {course_name}/{filename}")

        # Write consolidated Markdown and JSON reports at the root output directory
        timestamp = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
        master_json_path = OUTPUT_DIR / "all_grades.json"
        master_md_path = OUTPUT_DIR / "all_grades.md"

        master_json_path.write_text(
            json.dumps({"generated_at": timestamp, "courses": all_grades}, indent=2),
            encoding="utf-8",
        )
        master_md_path.write_text(
            render_grades_markdown(all_grades, timestamp),
            encoding="utf-8",
        )

        print(f"\nSync complete. Files Saved: {total_saved}, Skipped: {total_skipped}")
        print(f"Grades exported to:\n  - {master_json_path}\n  - {master_md_path}")
        await context.close()


if __name__ == "__main__":
    asyncio.run(main())
