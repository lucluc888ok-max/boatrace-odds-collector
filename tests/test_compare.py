"""突き合わせの仕組みを作り物のデータで確かめる。"""
import json
from datetime import date, datetime, timedelta, timezone

from collector import backfill, compare, pages, storage
from tests.test_backfill import Clock, official

DAY = date(2026, 12, 25)


def saved_store(tmp_path):
    clock = Clock()
    fetcher = pages.Fetcher(download=lambda url: official(url).encode(), sleep=clock.sleep, clock=clock.mono)
    store = storage.LocalStore(tmp_path / "r2")
    backfill.Backfill(store, fetcher, clock.t + timedelta(hours=5), now=clock.now,
                      venues=["12"], max_races=2).run([DAY])
    return store


def turnmark_race(tri=12.3, trio=5.5, wind=3, tilt=-0.5):
    trifecta = {}
    for a in range(1, 7):
        for b in range(1, 7):
            for c in range(1, 7):
                if len({a, b, c}) == 3:
                    trifecta.setdefault(str(a), {}).setdefault(str(b), {})[str(c)] = tri
    trio_tree = {}
    for a in range(1, 7):
        for b in range(a + 1, 7):
            for c in range(b + 1, 7):
                trio_tree.setdefault(str(a), {}).setdefault(str(b), {})[str(c)] = trio
    return {
        "odds": {"trifecta": trifecta, "trio": trio_tree,
                 "win": {str(n): n + 0.5 for n in range(1, 7)},
                 "place": {str(n): {"lower_limit": float(f"1.{n}"), "upper_limit": float(f"2.{n}")}
                           for n in range(1, 7)}},
        "preview": {"wind_speed": wind, "wave_height": 2,
                    "racers": {str(n): {"exhibition_time": float(f"6.7{n}"), "tilt_adjustment": tilt}
                               for n in range(1, 7)}},
    }


def write_turnmark(root, races):
    path = root / "docs/v1/2026/20261225.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"programs": {"stadiums": {"12": {"races": races}}}}))


def test_everything_matches(tmp_path):
    store = saved_store(tmp_path)
    write_turnmark(tmp_path / "tm", {"1": turnmark_race(), "2": turnmark_race()})
    races, result, _ = compare.run(store, tmp_path / "tm")
    assert races["比べたレース"] == 2
    for item in compare.ITEMS:
        assert result[item] == {"一致": 2}, item


def test_differences_are_classified_without_values(tmp_path):
    store = saved_store(tmp_path)
    write_turnmark(tmp_path / "tm", {"1": turnmark_race(tri=12.4, wind=5, tilt=0.0), "3": turnmark_race()})
    races, result, _ = compare.run(store, tmp_path / "tm")
    assert races["比べたレース"] == 1 and races["保存側だけにあるレース"] == 1
    assert result["3連単"] == {"違い: 大半の値（最大の差 0.1以下）": 1}
    assert result["風速"] == {"違い: 大半の値（最大の差 1より大きい）": 1}
    assert result["3連複"] == {"一致": 1}
    text = compare.report(races, result)
    assert "12.3" not in text and "12.4" not in text


def test_missing_turnmark_day_is_counted(tmp_path):
    store = saved_store(tmp_path)
    (tmp_path / "tm").mkdir()
    races, _, _ = compare.run(store, tmp_path / "tm")
    assert races["turnmark にその日のファイルがない（レース数）"] == 2


def test_list_and_get_on_local_store(tmp_path):
    store = saved_store(tmp_path)
    keys = store.list("races/")
    assert keys == ["races/2026/12/25/12/01.json", "races/2026/12/25/12/02.json"]
    assert json.loads(store.get(keys[0]))["race_no"] == 1


def test_canonical_query_sorts_and_encodes():
    assert storage.canonical_query("prefix=races/&list-type=2") == "list-type=2&prefix=races%2F"
