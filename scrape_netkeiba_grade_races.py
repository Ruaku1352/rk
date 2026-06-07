"""
netkeiba から過去の重賞(G2/G3)レース結果を収集して CSV に保存するスクリプト。

使い方:
    python scrape_netkeiba_grade_races.py --start-year 2021 --end-year 2025 \
        --grades G2 G3 --out races.csv

処理の流れ:
    1. 開催カレンダーから「開催日」一覧 (YYYYMMDD) を取得
    2. 各開催日のレース一覧から race_id とグレード(G1/G2/G3 等)を取得
    3. 指定グレードのレースのみ db.netkeiba.com の結果ページを取得し、
       レース情報・出走馬ごとの成績をパースして1行ずつ蓄積
    4. 取得済み race_id は途中保存した CSV から読み込んでスキップ（再開可能）

注意:
    - netkeiba のページ構造は変更されることがあるため、セレクタが
      合わなくなった場合は該当箇所を調整してください。
    - サーバへの負荷軽減のため、リクエスト間に sleep を入れています。
      間隔を詰めすぎないようにしてください。
"""

from __future__ import annotations

import argparse
import os
import random
import re
import time

import pandas as pd
import requests
from bs4 import BeautifulSoup

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
    )
}

CALENDAR_URL = "https://race.netkeiba.com/top/calendar.html"
RACE_LIST_URL = "https://race.netkeiba.com/top/race_list.html"
RACE_RESULT_URL = "https://db.netkeiba.com/race/{race_id}/"

GRADE_ICON_MAP = {"1": "G1", "2": "G2", "3": "G3", "5": "L"}


def sleep_a_bit(min_sec: float = 1.0, max_sec: float = 2.5) -> None:
    time.sleep(random.uniform(min_sec, max_sec))


def fetch_soup(url: str, params: dict | None = None, encoding: str | None = None) -> BeautifulSoup:
    res = requests.get(url, headers=HEADERS, params=params, timeout=30)
    res.raise_for_status()
    if encoding:
        res.encoding = encoding
    else:
        res.encoding = res.apparent_encoding
    return BeautifulSoup(res.text, "lxml")


def get_kaisai_dates(year: int) -> list[str]:
    """指定年に開催日があった日付 (YYYYMMDD) の一覧を取得する"""
    dates: set[str] = set()
    for month in range(1, 13):
        soup = fetch_soup(CALENDAR_URL, params={"year": year, "month": month})
        for a in soup.select("a[href*='kaisai_date=']"):
            m = re.search(r"kaisai_date=(\d{8})", a.get("href", ""))
            if m:
                dates.add(m.group(1))
        sleep_a_bit()
    return sorted(dates)


def get_races_for_date(date_str: str) -> list[tuple[str, str | None]]:
    """指定日に開催されたレースの (race_id, grade) 一覧を取得する"""
    soup = fetch_soup(RACE_LIST_URL, params={"kaisai_date": date_str})
    races: list[tuple[str, str | None]] = []
    seen: set[str] = set()
    for a in soup.select("a[href*='race_id=']"):
        m = re.search(r"race_id=(\d+)", a.get("href", ""))
        if not m:
            continue
        race_id = m.group(1)
        if race_id in seen:
            continue
        seen.add(race_id)

        grade = None
        icon = a.select_one("[class*='Icon_GradeType']")
        if icon is not None:
            for cls in icon.get("class", []):
                gm = re.match(r"Icon_GradeType(\d+)", cls)
                if gm:
                    grade = GRADE_ICON_MAP.get(gm.group(1))
                    break
        races.append((race_id, grade))
    return races


def parse_race_result(race_id: str) -> list[dict]:
    """レース結果ページをパースして、出走馬ごとの行データのリストを返す"""
    soup = fetch_soup(RACE_RESULT_URL.format(race_id=race_id))

    race_name_el = soup.select_one(".race_name, .RaceName")
    race_name = race_name_el.get_text(strip=True) if race_name_el else None

    race_data_el = soup.select_one(".race_otherdata, .RaceData01, .RaceData02")
    race_data_text = race_data_el.get_text(" ", strip=True) if race_data_el else ""

    date_text_el = soup.select_one("p.smalltxt")
    date_text = date_text_el.get_text(" ", strip=True) if date_text_el else ""
    date_m = re.search(r"(\d{4})年(\d{1,2})月(\d{1,2})日", date_text)
    race_date = f"{date_m.group(1)}-{int(date_m.group(2)):02d}-{int(date_m.group(3)):02d}" if date_m else None

    place_m = re.search(r"\d回(\S+?)\d日目", date_text)
    place = place_m.group(1) if place_m else None

    distance_m = re.search(r"(芝|ダ|障)(\d+)m", race_data_text)
    surface = distance_m.group(1) if distance_m else None
    distance = int(distance_m.group(2)) if distance_m else None

    condition_m = re.search(r"馬場[:：]\s*(\S+)", race_data_text)
    track_condition = condition_m.group(1) if condition_m else None

    rows: list[dict] = []
    table = soup.select_one("table.race_table_01, table.RaceTable01")
    if table is None:
        return rows

    trs = table.select("tr")
    headers = [th.get_text(strip=True) for th in trs[0].select("th, td")]

    def col(cells: list, name_candidates: list[str]):
        for cand in name_candidates:
            if cand in headers:
                idx = headers.index(cand)
                if idx < len(cells):
                    return cells[idx].get_text(strip=True)
        return None

    for tr in trs[1:]:
        cells = tr.select("td")
        if not cells:
            continue
        row = {
            "race_id": race_id,
            "race_name": race_name,
            "race_date": race_date,
            "place": place,
            "surface": surface,
            "distance": distance,
            "track_condition": track_condition,
            "finish_position": col(cells, ["着順"]),
            "horse_number": col(cells, ["馬番"]),
            "frame_number": col(cells, ["枠番"]),
            "horse_name": col(cells, ["馬名"]),
            "jockey": col(cells, ["騎手"]),
            "trainer": col(cells, ["調教師"]),
            "time": col(cells, ["タイム"]),
            "margin": col(cells, ["着差"]),
            "win_odds": col(cells, ["単勝"]),
            "popularity": col(cells, ["人気"]),
        }
        rows.append(row)

    return rows


def load_done_race_ids(out_path: str) -> set[str]:
    if not os.path.exists(out_path):
        return set()
    df = pd.read_csv(out_path, usecols=["race_id"], dtype=str)
    return set(df["race_id"].unique())


def append_rows_to_csv(rows: list[dict], out_path: str) -> None:
    if not rows:
        return
    df = pd.DataFrame(rows)
    write_header = not os.path.exists(out_path)
    df.to_csv(out_path, mode="a", header=write_header, index=False, encoding="utf-8-sig")


def main() -> None:
    parser = argparse.ArgumentParser(description="netkeiba 重賞レース結果スクレイパー")
    parser.add_argument("--start-year", type=int, required=True)
    parser.add_argument("--end-year", type=int, required=True)
    parser.add_argument("--grades", nargs="+", default=["G2", "G3"], help="対象グレード (例: G1 G2 G3)")
    parser.add_argument("--out", default="grade_races.csv", help="出力CSVファイルパス")
    args = parser.parse_args()

    target_grades = set(args.grades)
    done_ids = load_done_race_ids(args.out)
    print(f"既に取得済みの race_id: {len(done_ids)} 件")

    for year in range(args.start_year, args.end_year + 1):
        print(f"=== {year}年の開催日を取得中 ===")
        kaisai_dates = get_kaisai_dates(year)
        print(f"{year}年: 開催日 {len(kaisai_dates)} 件")

        for date_str in kaisai_dates:
            races = get_races_for_date(date_str)
            target_races = [(rid, g) for rid, g in races if g in target_grades]
            if not target_races:
                continue

            for race_id, grade in target_races:
                if race_id in done_ids:
                    continue
                print(f"取得中: {date_str} race_id={race_id} grade={grade}")
                try:
                    rows = parse_race_result(race_id)
                    append_rows_to_csv(rows, args.out)
                    done_ids.add(race_id)
                except Exception as e:
                    print(f"  失敗: race_id={race_id}: {e}")
                sleep_a_bit()

            sleep_a_bit()

    print(f"完了。出力先: {args.out}")


if __name__ == "__main__":
    main()
