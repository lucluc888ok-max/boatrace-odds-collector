"""締切5分前の取得を作り物のページで確かめる。"""
import json
from datetime import date, datetime, timedelta, timezone

from collector import pages, realtime, storage
from tests.test_backfill import trio_page, wide_page, win_place_page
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
    # 1レースにつき3連単・単勝複勝・3連複・拡連複の4ページ
    assert c.counts["before_deadline"] == 12 and c.counts["parsed"] == 12
    assert c.saved == {"odds3t": 3, "oddstf": 3, "odds3f": 3, "oddsk": 3}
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
    assert c2.counts["after_deadline"] == 4              # 10:30 締切は締切後に取った
    assert left == 0 and c2.counts["before_deadline"] == 40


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
    assert c.counts["parsed"] == 3 and c.counts["unreadable"] == 1
    wide = json.loads((tmp_path / "realtime/oddsk/2026/12/25/12/01.json").read_text())
    assert wide["odds_count"] == 0 and wide["tables"]
