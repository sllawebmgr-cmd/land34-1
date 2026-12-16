#!/usr/bin/env python3
"""
自動更新台灣國定假日與補行上班日資料（data/holidays.json）
- 主來源：政府資料開放平臺（data.gov.tw）資料集 14718（行政院人事行政總處政府行政機關辦公日曆表 CSV）
- 備援來源：政府資料開放平臺資料集 123662 / 新北市政府資料開放平臺官方開放資料 API（JSON）
- 僅使用 Python 標準函式庫，無須額外安裝套件
- 具備資料完整性防呆驗證（失敗時中止且不覆蓋原檔）
- 每次成功執行皆更新 lastChecked（台北時間），防止 GitHub Actions 60 天無活動停用
"""

import csv
import io
import json
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

TAIPEI_TZ = timezone(timedelta(hours=8))
OUTPUT_PATH = Path(__file__).resolve().parent.parent / "data" / "holidays.json"

# 主來源：政府資料開放平臺（行政院人事行政總處）資料集 14718 Metadata API
DGPA_DATASET_API = "https://data.gov.tw/api/v2/rest/dataset/14718"

# 備援來源：官方開放資料 API（政府行政機關辦公日曆表，資料集 123662）
BACKUP_OFFICIAL_API = (
    "https://data.ntpc.gov.tw/api/datasets/"
    "308dcd75-6434-45bc-a95f-584da4fed251/json"
)

REQUEST_TIMEOUT = 30
MIN_HOLIDAYS_PER_YEAR = 10
USER_AGENT = "TW-Holiday-Calendar-Updater/1.0"


def http_get_bytes(url: str) -> bytes:
    """發送 HTTP GET 並回傳原始位元組。"""
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=REQUEST_TIMEOUT) as resp:
        if resp.status != 200:
            raise RuntimeError(f"HTTP {resp.status}")
        return resp.read()


def decode_csv_bytes(raw: bytes) -> str:
    """依序嘗試 UTF-8 (含 BOM) 與 CP950/Big5 解碼官方 CSV。"""
    for enc in ("utf-8-sig", "utf-8", "cp950", "big5"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    raise ValueError("無法辨識 CSV 檔案編碼")


def extract_ad_year_from_desc(desc: str):
    """從資料集資源描述中辨識西元年度（排除 Google 行事曆專用檔）。"""
    if not desc:
        return None
    if "google" in desc.lower():
        return None

    # 先比對西元年（如 2026年）
    m_ad = re.search(r"(20\d{2})\s*年", desc)
    if m_ad:
        return int(m_ad.group(1))

    # 再比對民國年（如 115年 -> 2026）
    m_roc = re.search(r"(?<!\d)(1\d{2})\s*年", desc)
    if m_roc:
        return int(m_roc.group(1)) + 1911

    return None


def fetch_dgpa_csv_urls() -> dict:
    """向 data.gov.tw 查詢資料集 14718，取得各年度官方 CSV 下載網址。"""
    raw = http_get_bytes(DGPA_DATASET_API)
    payload = json.loads(raw.decode("utf-8"))
    distributions = payload.get("result", {}).get("distribution", [])

    year_urls = {}
    for dist in distributions:
        desc = str(dist.get("resourceDescription", "")).strip()
        fmt = str(dist.get("formatDescription", "")).strip().upper()
        url = str(dist.get("resourceDownloadUrl", "")).strip()

        if not url or (fmt and "CSV" not in fmt):
            continue
        if "google" in url.lower():
            continue

        year = extract_ad_year_from_desc(desc)
        if year is not None and year not in year_urls:
            year_urls[year] = url

    return year_urls


def parse_dgpa_csv(csv_text: str, expected_year: int):
    """解析人事行政總處官方 CSV（欄位：西元日期、星期、是否放假、備註）。"""
    reader = csv.DictReader(io.StringIO(csv_text))
    if not reader.fieldnames:
        raise ValueError("CSV 缺少標題列")

    # 清除欄位名稱前後空白與殘留 BOM
    field_map = {name.strip().lstrip("\ufeff"): name for name in reader.fieldnames if name}
    required = ("西元日期", "星期", "是否放假")
    if not all(col in field_map for col in required):
        raise ValueError(f"CSV 欄位不符預期，實際欄位：{list(field_map.keys())}")

    holidays = {}
    makeup_workdays = {}
    row_count = 0

    for row in reader:
        raw_date = str(row.get(field_map["西元日期"], "")).strip()
        if len(raw_date) != 8 or not raw_date.isdigit():
            continue
        if int(raw_date[:4]) != expected_year:
            continue

        row_count += 1
        iso_date = f"{raw_date[:4]}-{raw_date[4:6]}-{raw_date[6:8]}"
        week = str(row.get(field_map["星期"], "")).strip()
        flag = str(row.get(field_map["是否放假"], "")).strip()
        desc = str(row.get(field_map.get("備註", ""), "")).strip() if "備註" in field_map else ""

        is_weekend = week in ("六", "日")
        is_holiday = flag == "2"

        if is_holiday:
            if desc:
                holidays[iso_date] = desc
            elif not is_weekend:
                holidays[iso_date] = "放假日（依人事行政總處公告）"
        else:
            if is_weekend:
                makeup_workdays[iso_date] = desc if desc else "補行上班日"

    if row_count < 365:
        raise ValueError(f"{expected_year} 年有效日期列數異常（僅 {row_count} 列）")

    return holidays, makeup_workdays


def fetch_backup_official_year(year: int):
    """備援：向官方開放資料 API 查詢指定年度行事曆。"""
    query = urllib.parse.urlencode({"$filter": f"year eq {year}", "size": 500})
    url = f"{BACKUP_OFFICIAL_API}?{query}"
    raw = http_get_bytes(url)
    entries = json.loads(raw.decode("utf-8"))

    if not isinstance(entries, list) or len(entries) < 10:
        raise ValueError(f"備援來源無 {year} 年完整資料")

    holidays = {}
    makeup_workdays = {}

    for item in entries:
        raw_date = str(item.get("date", "")).strip().replace("/", "-")
        m = re.match(r"^(\d{4})-(\d{1,2})-(\d{1,2})$", raw_date)
        if not m:
            continue
        iso_date = f"{int(m.group(1)):04d}-{int(m.group(2)):02d}-{int(m.group(3)):02d}"
        if int(m.group(1)) != year:
            continue

        dt = datetime(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        is_weekend = dt.weekday() in (5, 6)
        is_holiday_str = str(item.get("isholiday", "")).strip()
        category = str(item.get("holidaycategory", "")).strip()
        name = str(item.get("name", "")).strip()
        desc = str(item.get("description", "")).strip()
        label = name or desc or category

        if is_holiday_str == "是":
            if name or not is_weekend:
                holidays[iso_date] = label if label else "放假日（依人事行政總處公告）"
        elif is_holiday_str == "否" and is_weekend:
            makeup_workdays[iso_date] = label if label else "補行上班日"

    return holidays, makeup_workdays


def load_existing_data() -> dict:
    """讀取現有 holidays.json 以供比對。"""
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

    # 涵蓋範圍：去年、今年、明年、後年（尚未公告之未來年度自動略過）
    target_years = [current_year - 1, current_year, current_year + 1, current_year + 2]

    dgpa_urls = {}
    try:
        dgpa_urls = fetch_dgpa_csv_urls()
        print(f"[INFO] 已向 data.gov.tw 取得資料集 14718 清單，可下載年度：{sorted(dgpa_urls.keys())}")
    except Exception as e:
        print(f"[WARN] 查詢 data.gov.tw Metadata 失敗，將嘗試官方備援 API：{e}", file=sys.stderr)

    existing = load_existing_data()
    merged_holidays = {}
    merged_makeup = {}
    covered_years = []
    used_backup = False

    for year in target_years:
        year_holidays = None
        year_makeup = None

        # 1. 優先抓取 data.gov.tw 人事行政總處官方 CSV
        if year in dgpa_urls:
            try:
                csv_bytes = http_get_bytes(dgpa_urls[year])
                csv_text = decode_csv_bytes(csv_bytes)
                year_holidays, year_makeup = parse_dgpa_csv(csv_text, year)
                print(
                    f"[OK] {year} 年（data.gov.tw 官方 CSV）解析完成："
                    f"假日 {len(year_holidays)} 筆、補班日 {len(year_makeup)} 筆"
                )
            except Exception as e:
                print(f"[WARN] {year} 年官方 CSV 解析失敗：{e}", file=sys.stderr)

        # 2. 若主來源失敗或尚未列出該年度，嘗試官方開放資料備援 API
        if year_holidays is None:
            try:
                year_holidays, year_makeup = fetch_backup_official_year(year)
                used_backup = True
                print(
                    f"[OK] {year} 年（官方開放資料備援 API）解析完成："
                    f"假日 {len(year_holidays)} 筆、補班日 {len(year_makeup)} 筆"
                )
            except Exception as e:
                print(f"[INFO] {year} 年尚未取得遠端資料（可能尚未公告）：{e}")
                continue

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

    # 核心防呆：至少必須成功取得當年度資料
    if current_year not in covered_years:
        print(
            f"[FATAL] 無法取得當年度（{current_year}）官方國定假日資料，中止更新並保留原有檔案！",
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

    source_label = (
        "政府資料開放平臺（data.gov.tw）— 行政院人事行政總處政府行政機關辦公日曆表"
        if not used_backup
        else "政府資料開放平臺（data.gov.tw）— 政府行政機關辦公日曆表（含官方備援）"
    )

    new_payload = {
        "source": source_label,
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
