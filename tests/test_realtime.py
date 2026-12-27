"""締切5分前の取得を作り物のページで確かめる。"""
import json
from datetime import date, datetime, timedelta, timezone

from collector import pages, realtime, storage
from tests.test_backfill import exacta_quinella_page, trio_page, wide_page, win_place_page
from tests.test_pages_storage import INDEX, TIMES, odds_page

JST = timezone(timedelta(hours=9))
DAY = date(2026, 12, 25)


class Clock:
    def __init__(self, h, m):
        self.t = datetime(2026, 12, 25, h, m, tzinfo=JST)

    def now(self):
        return self.t

    def sleep(self, seconds):
        self.t += timedelta(seconds=seconds)

    def mono(self):
        return self.t.timestamp()


def site(clock):
    def download(url):
        if "index?" in url:
            return INDEX.encode()
        if "racelist" in url:
            return odds_page().encode()
        if "oddstf" in url:
            return win_place_page().encode()
        if "odds3f" in url:
            return trio_page().encode()
        if "oddsk" in url:
            return wide_page().encode()
        if "odds2tf" in url:
            return exacta_quinella_page().encode()
        race = int(url.split("rno=")[1].split("&")[0])
        closed = clock.now() >= realtime.at(DAY, TIMES[race - 1])
        return odds_page(closed=closed).encode()
    return download


def collector(tmp_path, clock, stop_at, venues=("12",)):
    fetcher = pages.Fetcher(download=site(clock), sleep=clock.sleep, clock=clock.mono)
    return realtime.Collector(storage.LocalStore(tmp_path), fetcher, DAY, stop_at, now=clock.now,
                              sleep=clock.sleep, venues=list(venues), run_id="t")


def test_takes_five_minutes_before_and_hands_over_the_rest(tmp_path):
    clock = Clock(9, 0)
    c = collector(tmp_path, clock, realtime.at(DAY, "11:00"))
    left = c.collect(c.plan())
    # 取る時刻（締切5分前）が11:00より前の 10:00・10:30・11:00 締切が担当。残り9レースは次の実行へ
    assert c.counts["this_run"] == 3 and left == 9
    # 1レースにつき3連単・単勝複勝・3連複・拡連複・2連単2連複の5ページ
    assert c.counts["before_deadline"] == 15 and c.counts["parsed"] == 15
    assert c.saved == {"odds3t": 3, "oddstf": 3, "odds3f": 3, "oddsk": 3, "odds2tf": 3}
    record = json.loads((tmp_path / "realtime/odds3t/2026/12/25/12/01.json").read_text())
    assert record["timing"] == "締切前" and 4.9 < record["minutes_before_deadline"] <= 5.0
    assert record["odds_count"] == 120 and record["kind"] == "odds3t"
    win = json.loads((tmp_path / "realtime/oddstf/2026/12/25/12/01.json").read_text())
    trio = json.loads((tmp_path / "realtime/odds3f/2026/12/25/12/01.json").read_text())
    assert win["odds"]["win"]["1"] == "1.5" and win["timing"] == "締切前"
    assert trio["odds_count"] == 20 and trio["minutes_before_deadline"] > 4.5
    wide = json.loads((tmp_path / "realtime/oddsk/2026/12/25/12/01.json").read_text())
    assert wide["odds_count"] == 15 and wide["odds"]["1=2"] == ["1.2", "2.1"]
    assert wide["minutes_before_deadline"] > 4.5 and "tables" not in wide


def test_next_run_skips_saved_and_counts_missed(tmp_path):
    clock = Clock(9, 0)
    c = collector(tmp_path, clock, realtime.at(DAY, "10:20"))
    c.collect(c.plan())
    clock.t = realtime.at(DAY, "10:35")                 # 引き継ぎが遅れた
    c2 = collector(tmp_path, clock, realtime.at(DAY, "16:00"))
    left = c2.collect(c2.plan())
    assert c2.counts["already_saved"] == 1               # 10:00 締切は前の実行で保存済み
    assert c2.counts["after_deadline"] == 5              # 10:30 締切は締切後に取った
    assert left == 0 and c2.counts["before_deadline"] == 50


def test_log_has_only_counts(tmp_path):
    clock = Clock(9, 0)
    c = collector(tmp_path, clock, realtime.at(DAY, "10:20"))
    c.collect(c.plan())
    text = realtime.log_counts(c.counts, c.fetcher.counts, None, True, c.saved)
    assert "12.3" not in text and "5.5" not in text and "保存 3連単" in text and "引き継ぐ: はい" in text


def test_unreadable_wide_page_keeps_table_text_and_other_odds(tmp_path):
    clock = Clock(9, 0)
    normal = site(clock)
    fetcher = pages.Fetcher(download=lambda url: win_place_page().encode() if "oddsk" in url else normal(url),
                            sleep=clock.sleep, clock=clock.mono)
    c = realtime.Collector(storage.LocalStore(tmp_path), fetcher, DAY, realtime.at(DAY, "10:20"), now=clock.now,
                           sleep=clock.sleep, venues=["12"], run_id="t")
    c.collect(c.plan())
    assert c.counts["parsed"] == 4 and c.counts["unreadable"] == 1
    wide = json.loads((tmp_path / "realtime/oddsk/2026/12/25/12/01.json").read_text())
    assert wide["odds_count"] == 0 and wide["tables"]


def read(tmp_path, folder, kind, race):
    return json.loads((tmp_path / f"{folder}/{kind}/2026/12/25/12/{race:02d}.json").read_text())


def test_takes_all_kinds_again_two_minutes_before(tmp_path):
    clock = Clock(9, 0)
    c = collector(tmp_path, clock, realtime.at(DAY, "10:45"))
    c.collect(c.plan())
    assert c.late == {"saved": 10, "before_deadline": 10, "after_deadline": 0, "unreadable": 0, "missed": 0}
    for race in (1, 2):
        for kind in realtime.KINDS:
            late = read(tmp_path, "realtime2min", kind, race)
            assert 1.6 < late["minutes_before_deadline"] <= 2.0 and late["lead_minutes"] == 2
            assert read(tmp_path, "realtime", kind, race)["minutes_before_deadline"] > 4.5
    both = read(tmp_path, "realtime2min", "odds2tf", 1)["odds"]
    assert both["exacta"]["1-2"] == "12.0" and both["quinella"]["1=2"] == "1.2"
    assert "締切2分前 保存 10" in realtime.log_counts(c.counts, c.fetcher.counts, None, True, c.saved, c.late, c.page_seconds)


def test_handover_between_five_and_two_minutes_before(tmp_path):
    clock = Clock(9, 0)
    c = collector(tmp_path, clock, realtime.at(DAY, "15:26"))    # 最終 15:30 の5分前は取り、2分前は残る
    left = c.collect(c.plan())
    assert c.counts["left_for_next_run"] == 0 and left == 1      # 2分前の分が残るので引き継ぐ
    clock.t = realtime.at(DAY, "15:27")
    c2 = collector(tmp_path, clock, realtime.at(DAY, "21:00"))
    assert c2.collect(c2.plan()) == 0
    assert c2.counts["fetched"] == 0 and c2.counts["already_saved"] == 12
    assert c2.late["saved"] == 5 and c2.late["before_deadline"] == 5


def test_order_when_races_overlap(tmp_path):
    """3分後に締切のレースが重なっても、2分前の単勝複勝・拡連複、5分前の全種類、2分前の残りの順になる。"""
    clock = Clock(9, 0)
    c = collector(tmp_path, clock, realtime.at(DAY, "10:20"))
    seen = []
    c.fetch_one = lambda target, key, kind, late=False: (seen.append((target.race, late, kind)), clock.sleep(4))
    at = lambda t: realtime.at(DAY, t)  # noqa: E731
    five = timedelta(minutes=5)
    targets = [realtime.Target(at(t) - five, at(t), "12", n) for n, t in ((1, "10:00"), (2, "10:03"))]
    c.collect(targets)
    first, rest = [(1, True, k) for k in ("oddstf", "oddsk")], [(1, True, k) for k in ("odds2tf", "odds3f", "odds3t")]
    assert seen[5:15] == first + [(2, False, k) for k in realtime.KINDS] + rest
    assert len(seen) == 20


def test_two_minute_pages_are_not_taken_after_deadline(tmp_path):
    clock = Clock(10, 1)                                          # 10:00 締切のあと
    c = collector(tmp_path, clock, realtime.at(DAY, "10:20"))
    c.collect(c.plan())
    assert c.late["missed"] == 1 and c.late["saved"] == 0
    assert c.counts["after_deadline"] == 5                       # 5分前の分は今までどおり10分後まで取る


def test_after_handover_upcoming_race_goes_before_past_ones(tmp_path):
    clock = Clock(15, 28)                                         # 15:30 締切の2分前に引き継いだ
    c = collector(tmp_path, clock, realtime.at(DAY, "21:00"))
    seen = []
    fetch = c.fetch_one
    c.fetch_one = lambda t, key, kind, late=False: (seen.append((t.race, late)), fetch(t, key, kind, late))
    c.collect(c.plan())
    assert seen[:10] == [(12, True)] * 2 + [(12, False)] * 5 + [(12, True)] * 3
    assert c.counts["missed"] == 11 and c.late["missed"] == 11
