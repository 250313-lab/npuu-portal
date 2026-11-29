import http.cookiejar
import json
import os
import re
import sys
import urllib.request
from datetime import datetime, timedelta, timezone

BASE_URL = "https://npuu.edupage.org"
OUT_FILE = "timetable.json"
TZ_TASHKENT = timezone(timedelta(hours=5))


def make_opener():
    cj = http.cookiejar.CookieJar()
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(cj))
    opener.addheaders = [
        ("User-Agent", "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"),
        ("Referer", f"{BASE_URL}/timetable/"),
        ("Origin", BASE_URL),
    ]
    return opener


def fetch_gsh(opener):
    with opener.open(f"{BASE_URL}/timetable/", timeout=25) as resp:
        html = resp.read().decode("utf-8", errors="ignore")
    m = re.search(r'gsechash["\']?\s*[:=]\s*["\']([0-9a-fA-F]+)["\']', html)
    return m.group(1) if m else "00000000"


def rpc_post(opener, path, args, gsh):
    payload = json.dumps({"__args": args, "__gsh": gsh}).encode("utf-8")
    req = urllib.request.Request(
        f"{BASE_URL}{path}",
        data=payload,
        headers={"Content-Type": "application/json; charset=utf-8"},
        method="POST",
    )
    with opener.open(req, timeout=30) as resp:
        return json.loads(resp.read().decode("utf-8"))


def get_academic_year(now):
    # O'quv yili sentabrdan boshlanadi (2026-2027 -> 2026)
    return now.year if now.month >= 8 else now.year - 1


def pick_latest_tt_num(viewer_res):
    r = viewer_res.get("r", {})
    regular = r.get("regular", {})
    default_num = str(regular.get("default_num") or "").strip()
    tts = regular.get("timetables") or []
    visible = [t for t in tts if not t.get("hidden")]
    if visible:
        # Eng so'nggi sanali yoki eng katta tt_num ni tanlash
        visible.sort(key=lambda t: (t.get("datefrom") or "", int(t.get("tt_num") or 0)))
        return str(visible[-1].get("tt_num") or default_num)
    return default_num


def index_table(tables, table_id):
    for t in tables:
        if t.get("id") == table_id:
            return {str(row["id"]): row for row in t.get("data_rows", []) if "id" in row}
    return {}


def teacher_name(row):
    if not row:
        return ""
    full = f"{row.get('firstname', '')} {row.get('lastname', '')}".strip()
    return full or row.get("name") or row.get("short") or ""


def parse_timetable(tt_num, raw):
    tables = raw.get("r", {}).get("dbiAccessorRes", {}).get("tables", [])
    if not tables:
        raise RuntimeError(f"EduPage bo'sh javob qaytardi (tt_num={tt_num})")

    classes = index_table(tables, "classes")
    subjects = index_table(tables, "subjects")
    teachers = index_table(tables, "teachers")
    classrooms = index_table(tables, "classrooms")
    groups_tbl = index_table(tables, "groups")
    lessons = index_table(tables, "lessons")
    cards = index_table(tables, "cards")

    periods_by_num = {}
    for p in index_table(tables, "periods").values():
        pnum = str(p.get("period") or p.get("short") or p.get("id"))
        periods_by_num[pnum] = {
            "num": pnum,
            "start": p.get("starttime") or "",
            "end": p.get("endtime") or "",
        }

    # Har bir guruh bo'yicha darslarni yig'ish
    result_groups = {}
    for cid, crow in classes.items():
        gname = (crow.get("short") or crow.get("name") or "").strip()
        if not gname:
            continue
        result_groups[gname] = {
            "edupage_id": cid,
            "days": {str(d): [] for d in range(1, 7)},  # 1=Dush .. 6=Shan
            "periods": [],
        }

    class_id_to_name = {v["edupage_id"]: k for k, v in result_groups.items()}

    for card in cards.values():
        lesson = lessons.get(str(card.get("lessonid", "")))
        if not lesson:
            continue

        days_mask = str(card.get("days") or "")
        period_str = str(card.get("period") or "")
        duration = int(lesson.get("durationperiods") or 1)

        p_start = periods_by_num.get(period_str, {})
        end_key = str(int(period_str) + duration - 1) if period_str.isdigit() else period_str
        p_end = periods_by_num.get(end_key, p_start)

        subj_row = subjects.get(str(lesson.get("subjectid", "")), {})
        subj_name = (subj_row.get("name") or subj_row.get("short") or "").strip()

        t_names = [teacher_name(teachers.get(str(tid))) for tid in (lesson.get("teacherids") or [])]
        t_names = [t for t in t_names if t]

        r_names = [
            (classrooms.get(str(rid), {}).get("short") or classrooms.get(str(rid), {}).get("name") or "").strip()
            for rid in (card.get("classroomids") or [])
        ]
        r_names = [r for r in r_names if r]

        # Podgruppa (agar butun sinf bo'lmasa)
        subgroups = []
        for gid in lesson.get("groupids") or []:
            grow = groups_tbl.get(str(gid))
            if grow and not grow.get("entireclass"):
                gn = (grow.get("name") or "").strip()
                if gn:
                    subgroups.append(gn)

        entry = {
            "period": int(period_str) if period_str.isdigit() else period_str,
            "start": p_start.get("start", ""),
            "end": p_end.get("end", ""),
            "subject": subj_name,
            "teacher": ", ".join(t_names),
            "room": ", ".join(r_names),
        }
        if subgroups:
            entry["subgroup"] = ", ".join(subgroups)

        for cid in lesson.get("classids") or []:
            gname = class_id_to_name.get(str(cid))
            if not gname:
                continue
            for idx, bit in enumerate(days_mask[:6]):
                if bit == "1":
                    result_groups[gname]["days"][str(idx + 1)].append(dict(entry))

    # Har bir kunni para tartibi bo'yicha saralash va guruhning haqiqiy para vaqtlarini chiqarish
    for gname, gdata in result_groups.items():
        used_periods = {}
        for d in gdata["days"]:
            # Takrorlanishlarni tozalab saralash
            seen = set()
            unique = []
            for item in gdata["days"][d]:
                key = (item["period"], item["subject"], item["room"], item.get("subgroup", ""))
                if key not in seen:
                    seen.add(key)
                    unique.append(item)
                    if item["start"] and item["end"]:
                        used_periods[item["start"]] = [item["start"], item["end"]]
            unique.sort(key=lambda x: (x["start"] or "99:99", str(x["period"]), x.get("subgroup", "")))
            gdata["days"][d] = unique
        gdata["periods"] = [used_periods[k] for k in sorted(used_periods.keys())]

    return dict(sorted(result_groups.items()))


def main():
    now = datetime.now(TZ_TASHKENT)
    opener = make_opener()
    gsh = fetch_gsh(opener)

    year = get_academic_year(now)
    viewer = rpc_post(opener, "/timetable/server/ttviewer.js?__func=getTTViewerData", [None, year], gsh)
    tt_num = pick_latest_tt_num(viewer)
    if not tt_num:
        raise RuntimeError("Faol tt_num topilmadi! Viewer javobi: " + json.dumps(viewer)[:400])

    raw = rpc_post(opener, "/timetable/server/regulartt.js?__func=regularttGetData", [None, tt_num], gsh)
    groups = parse_timetable(tt_num, raw)

    # Eski fayl bilan solishtirish — faqat haqiqiy o'zgarish bo'lsa yangilash
    if os.path.exists(OUT_FILE):
        try:
            with open(OUT_FILE, "r", encoding="utf-8") as f:
                old = json.load(f)
            if old.get("tt_num") == tt_num and old.get("groups") == groups:
                print(f"O'zgarish yo'q (tt_num={tt_num}, guruhlar={len(groups)}).")
                return
        except Exception:
            pass

    output = {
        "updated_at": now.strftime("%Y-%m-%d %H:%M"),
        "tt_num": tt_num,
        "groups": groups,
    }
    with open(OUT_FILE, "w", encoding="utf-8") as f:
        json.dump(output, f, ensure_ascii=False, separators=(",", ":"))
    print(f"Yangilandi! tt_num={tt_num}, guruhlar={len(groups)}")


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        print(f"XATOLIK: {e}", file=sys.stderr)
        sys.exit(1)
