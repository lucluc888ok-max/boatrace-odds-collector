"""保存したデータと turnmark（非公式の公開データ）を突き合わせる。保存先は読むだけで、書き換えない。

ログに出すのは件数だけ（比べたレース数、一致、違い、片方にしかない数と、違いの種類の件数）。値は出さない。
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .storage import LocalStore, R2Store, StorageError

ITEMS = ("3連単", "3連複", "単勝", "複勝", "展示タイム", "チルト", "風速", "波高")


def _num(value):
    if value is None:
        return None
    match = re.search(r"-?\d+(?:\.\d+)?", str(value))
    return round(float(match[0]), 2) if match else None


def ours_values(record):
    """保存した1レースから、比べる項目を {項目: {キー: 数値}} で取り出す。"""
    pages = record.get("pages", {})
    t3 = (pages.get("odds3t") or {}).get("data") or {}
    t3f = (pages.get("odds3f") or {}).get("data") or {}
    tf = (pages.get("oddstf") or {}).get("data") or {}
    bi = (pages.get("beforeinfo") or {}).get("data") or {}
    boats = bi.get("boats") or {}
    weather = bi.get("weather") or {}
    out = {
        "3連単": {k: _num(v) for k, v in t3.items()},
        "3連複": {"-".join(k.split("=")): _num(v) for k, v in t3f.items()},
        "単勝": {k: _num(v) for k, v in (tf.get("win") or {}).items()},
        "複勝": {k: tuple(_num(x) for x in v) for k, v in (tf.get("place") or {}).items()},
        "展示タイム": {k: _num(b.get("exhibition_time")) for k, b in boats.items()},
        "チルト": {k: _num(b.get("tilt")) for k, b in boats.items()},
        "風速": {"": _num(weather.get("風速"))} if weather.get("風速") else {},
        "波高": {"": _num(weather.get("波高"))} if weather.get("波高") else {},
    }
    return {item: {k: v for k, v in values.items() if v is not None and v != (None, None)}
            for item, values in out.items()}


def turnmark_values(race):
    odds = race.get("odds") or {}
    preview = race.get("preview") or {}
    racers = preview.get("racers") or {}

    def nested3(tree):
        return {f"{a}-{b}-{c}": _num(v) for a, x in (tree or {}).items()
                for b, y in x.items() for c, v in y.items()}
    out = {
        "3連単": nested3(odds.get("trifecta")),
        "3連複": nested3(odds.get("trio")),
        "単勝": {k: _num(v) for k, v in (odds.get("win") or {}).items()},
        "複勝": {k: (_num(v.get("lower_limit")), _num(v.get("upper_limit")))
               for k, v in (odds.get("place") or {}).items() if isinstance(v, dict)},
        "展示タイム": {k: _num(r.get("exhibition_time")) for k, r in racers.items()},
        "チルト": {k: _num(r.get("tilt_adjustment")) for k, r in racers.items()},
        "風速": {"": _num(preview.get("wind_speed"))} if preview.get("wind_speed") is not None else {},
        "波高": {"": _num(preview.get("wave_height"))} if preview.get("wave_height") is not None else {},
    }
    return {item: {k: v for k, v in values.items() if v is not None and v != (None, None)}
            for item, values in out.items()}


def compare_values(ours, theirs):
    """1レース・1項目の比較結果の種類を返す。"""
    if not ours and not theirs:
        return "両方なし"
    if not theirs:
        return "保存側だけ"
    if not ours:
        return "turnmark側だけ"
    if ours == theirs:
        return "一致"
    common = set(ours) & set(theirs)
    if set(ours) != set(theirs):
        if all(ours[k] == theirs[k] for k in common):
            return "違い: 組み合わせの数だけ違う（値は一致）"
        return "違い: 組み合わせの数も値も違う"
    diffs = [k for k in common if ours[k] != theirs[k]]
    def gap(a, b):
        if isinstance(a, tuple):
            return max(abs((x or 0) - (y or 0)) for x, y in zip(a, b))
        return abs(a - b)
    largest = max(gap(ours[k], theirs[k]) for k in diffs)
    share = len(diffs) / len(common)
    size = "0.1以下" if largest <= 0.1 + 1e-9 else ("1以下" if largest <= 1 + 1e-9 else "1より大きい")
    part = "一部" if share < 0.5 else "大半"
    return f"違い: {part}の値（最大の差 {size}）"


def run(store, turnmark_root, dates=None):
    keys = [k for k in store.list("races/") if k.endswith(".json")]
    by_day = defaultdict(list)
    for key in keys:
        _, y, m, d, venue, race = key[:-5].split("/")
        day = f"{y}-{m}-{d}"
        if dates and day not in dates:
            continue
        by_day[day].append((venue, int(race), key))
    finished = {k.split("/", 1)[1][:-5].replace("/", "-") for k in store.list("days/") if k.endswith(".json")}
    result = {item: Counter() for item in ITEMS}
    races = Counter()
    cancelled = Counter()
    for day in sorted(by_day):
        path = Path(turnmark_root) / "docs/v1" / day[:4] / f"{day.replace('-', '')}.json"
        stadiums = {}
        if path.exists():
            stadiums = json.loads(path.read_text())["programs"]["stadiums"]
        else:
            races["turnmark にその日のファイルがない（レース数）"] += len(by_day[day])
        seen = set()
        for venue, number, key in by_day[day]:
            record = json.loads(store.get(key))
            races["保存側のレース"] += 1
            theirs_race = ((stadiums.get(str(int(venue))) or {}).get("races") or {}).get(str(number))
            if record.get("status") == "cancelled":
                races["保存側で中止"] += 1
                kind = list(record["pages"])[-1]
                page = record["pages"][kind]
                size = page.get("bytes") or 0
                has = bool(theirs_race and (theirs_race.get("odds") or {}).get("trifecta"))
                cancelled[f"日 {day}"] += 1
                cancelled[f"中止と判定したページ {kind}"] += 1
                cancelled[f"ページの大きさ {'10KB未満' if size < 10_000 else ('50KB未満' if size < 50_000 else '50KB以上')}"] += 1
                cancelled[f"表の数 {len(page.get('tables') or [])}"] += 1
                cancelled[f"turnmark にオッズ {'あり' if has else 'なし'}"] += 1
                cancelled[f"取得した時刻 {page.get('fetched_at', '')[11:13]}時台"] += 1
                cancelled[f"取得した実行 {record.get('run_id', '').split('-')[0][-4:]}"] += 1
                continue
            if theirs_race is None:
                races["保存側だけにあるレース"] += 1
                continue
            seen.add((str(int(venue)), str(number)))
            races["比べたレース"] += 1
            fetched = ((record.get("pages") or {}).get("odds3t") or {}).get("fetched_at", "")
            races[f"比べたレースの取得時刻 {fetched[11:13]}時台"] += 1
            ours, theirs = ours_values(record), turnmark_values(theirs_race)
            for item in ITEMS:
                result[item][compare_values(ours[item], theirs[item])] += 1
        if day in finished:
            for venue, data in stadiums.items():
                for number in (data.get("races") or {}):
                    if (venue, number) not in seen:
                        races["turnmark側だけにあるレース（取り終えた日）"] += 1
    return races, result, cancelled


def report(races, result, cancelled=None):
    lines = ["レース: " + " / ".join(f"{k} {v}" for k, v in races.items())]
    if cancelled:
        lines.append("中止と判定したレースの内訳: " + " / ".join(f"{k} {v}" for k, v in sorted(cancelled.items())))
    for item in ITEMS:
        counts = result[item]
        lines.append(f"{item}: " + " / ".join(f"{k} {v}" for k, v in sorted(counts.items(), key=lambda x: -x[1])))
    return "\n".join(lines)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--turnmark", required=True, help="turnmark の gh-pages を clone した場所")
    parser.add_argument("--dates", help="比べる日 YYYY-MM-DD をカンマ区切りで（省略時は保存済みの全部）")
    parser.add_argument("--recent-days", type=int, help="昨日までの直近この日数だけ比べる（毎日の確認用）")
    parser.add_argument("--local-dir")
    args = parser.parse_args(argv)
    store = LocalStore(args.local_dir) if args.local_dir else R2Store.from_env()
    dates = {d.strip() for d in args.dates.split(",")} if args.dates else None
    if args.recent_days:
        today = datetime.now(timezone(timedelta(hours=9))).date()
        dates = {(today - timedelta(days=n)).isoformat() for n in range(1, args.recent_days + 1)}
    try:
        races, result, cancelled = run(store, args.turnmark, dates)
    except StorageError as error:
        print(f"保存先エラー: {error}")
        return 1
    print(report(races, result, cancelled))
    return 0


if __name__ == "__main__":
    sys.exit(main())
