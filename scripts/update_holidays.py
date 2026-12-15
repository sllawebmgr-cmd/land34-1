#!/usr/bin/env python3
"""
自動更新台灣國定假日與補行上班日資料（data/holidays.json）
- 僅使用 Python 標準函式庫，無須額外安裝套件
- 具備雙來源備援、資料完整性防呆驗證（失敗時中止且不覆蓋原檔）
- 每次成功執行皆更新 lastChecked（台北時間），防止 GitHub Actions 60 天無活動停用
"""

import json
import sys
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

TAIPEI_TZ = timezone(timedelta(hours=8))
OUTPUT_PATH = Path(__file__).resolve().parent.parent / "data" / "holidays.json"

# 雙來源備援（資料皆源自行政院人事行政總處辦公日曆表）
SOURCE_URLS = [
    "https://cdn.jsdelivr.net/gh/ruyut/TaiwanCalendar/data/{year}.json",
    "https://raw.githubusercontent.com/ruyut/TaiwanCalendar/master/data/{year}.json",
]

REQUEST_TIMEOUT = 20
MIN_HOLIDAYS_PER_YEAR = 10


def fetch_year_calendar(year: int):
    """嘗試從主來源與備援來源抓取指定年度行事曆 JSON。"""
    headers = {"User-Agent": "ShilinLand-HolidayUpdater/1.0"}
    last_error = None

    for template in SOURCE_URLS:
        url = template.format(year=year)
        req = urllib.request.Request(url, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=REQUEST_TIMEOUT) as resp:
                if resp.status == 200:
                    raw = resp.read().decode("utf-8")
                    data = json.loads(raw)
                    if isinstance(data, list) and len(data) >= 365:
                        return data
                    last_error = f"資料筆數異常（僅 {len(data) if isinstance(data, list) else 0} 筆）"
        except urllib.error.HTTPError as e:
            if e.code == 404:
                last_error = "尚未公告（HTTP 404）"
            else:
                last_error = f"HTTP {e.code}"
        except Exception as e:
            last_error = str(e)

    return None, last_error


def parse_year_entries(entries: list):
    """從單一年度資料中萃取國定假日與補行上班日。"""
    holidays = {}
    makeup_workdays = {}

    for item in entries:
        raw_date = str(item.get("date", "")).strip()
        if len(raw_date) != 8 or not raw_date.isdigit():
            continue

        iso_date = f"{raw_date[:4]}-{raw_date[4:6]}-{raw_date[6:8]}"
        week = str(item.get("week", "")).strip()
        is_holiday = bool(item.get("isHoliday", False))
        desc = str(item.get("description", "")).strip()
        is_weekend = week in ("六", "日")

        if is_holiday:
            # 僅記錄有節日名稱者，或平日（週一至週五）卻放假之調整放假日
            if desc:
                holidays[iso_date] = desc
            elif not is_weekend:
                holidays[iso_date] = "放假日（依人事總處公告）"
        else:
            # 週六或週日但 isHoliday 為 False，即為補行上班日
            if is_weekend:
                makeup_workdays[iso_date] = desc if desc else "補行上班日"

    return holidays, makeup_workdays


def load_existing_data() -> dict:
    """讀取現有 holidays.json 以供比對與歷史年度保留。"""
    if not OUTPUT_PATH.exists():
        return {}
    try:
        return json.loads(OUTPUT_PATH.read_text(encoding="utf-8"))
    except Exception:
        return {}


def main() -> int:
    now_tpe = datetime.now(TAIPEI_TZ)
    today_str = now_tpe.strftime("%Y-%m-%d")
    current_year = now_tpe.year

    # 涵蓋範圍：去年、今年、明年、後年（後年若尚未公告會自動略過）
    target_years = [current_year - 1, current_year, current_year + 1, current_year + 2]

    existing = load_existing_data()
    merged_holidays = {}
    merged_makeup = {}
    covered_years = []

    for year in target_years:
        result = fetch_year_calendar(year)
        if isinstance(result, tuple):
            _, err = result
            print(f"[INFO] {year} 年未取得遠端資料：{err}")
            continue

        year_holidays, year_makeup = parse_year_entries(result)
        if len(year_holidays) < MIN_HOLIDAYS_PER_YEAR:
            print(
                f"[ERROR] {year} 年解析出的國定假日僅 {len(year_holidays)} 筆，低於防呆門檻 {MIN_HOLIDAYS_PER_YEAR} 筆。",
                file=sys.stderr,
            )
            if year == current_year:
                return 1
            continue

        merged_holidays.update(year_holidays)
        merged_makeup.update(year_makeup)
        covered_years.append(year)
        print(f"[OK] {year} 年解析完成：假日 {len(year_holidays)} 筆、補班日 {len(year_makeup)} 筆")

    # 核心防呆：至少必須成功取得當年度資料
    if current_year not in covered_years:
        print(
            f"[FATAL] 無法取得當年度（{current_year}）國定假日資料，中止更新並保留原有檔案！",
            file=sys.stderr,
        )
        return 1

    sorted_holidays = dict(sorted(merged_holidays.items()))
    sorted_makeup = dict(sorted(merged_makeup.items()))
    covered_years = sorted(covered_years)

    data_changed = (
        existing.get("holidays") != sorted_holidays
        or existing.get("makeupWorkdays") != sorted_makeup
        or existing.get("coveredYears") != covered_years
    )

    last_data_changed = (
        today_str if data_changed else existing.get("lastDataChanged", today_str)
    )

    new_payload = {
        "source": "行政院人事行政總處政府行政機關辦公日曆表（透過排程自動同步）",
        "lastChecked": today_str,
        "lastDataChanged": last_data_changed,
        "coveredYears": covered_years,
        "holidays": sorted_holidays,
        "makeupWorkdays": sorted_makeup,
    }

    OUTPUT_PATH.parent.mkdir(parents=True, exist_ok=True)
    OUTPUT_PATH.write_text(
        json.dumps(new_payload, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )

    status_msg = "假日資料有更新" if data_changed else "假日資料無異動（僅更新檢核日期防停用）"
    print(f"[DONE] 已寫入 {OUTPUT_PATH}：{status_msg}（lastChecked={today_str}）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
