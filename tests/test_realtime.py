"""締切5分前の取得を作り物のページで確かめる。"""
import json
from datetime import date, datetime, timedelta, timezone

from collector import pages, realtime, storage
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
    assert c.counts["before_deadline"] == 3 and c.counts["parsed"] == 3
    record = json.loads((tmp_path / "realtime/odds3t/2026/12/25/12/01.json").read_text())
    assert record["timing"] == "締切前" and 4.9 < record["minutes_before_deadline"] <= 5.0
    assert record["odds_count"] == 120


def test_next_run_skips_saved_and_counts_missed(tmp_path):
    clock = Clock(9, 0)
    c = collector(tmp_path, clock, realtime.at(DAY, "10:20"))
    c.collect(c.plan())
    clock.t = realtime.at(DAY, "10:35")                 # 引き継ぎが遅れた
    c2 = collector(tmp_path, clock, realtime.at(DAY, "16:00"))
    left = c2.collect(c2.plan())
    assert c2.counts["already_saved"] == 1               # 10:00 締切は前の実行で保存済み
    assert c2.counts["after_deadline"] == 1              # 10:30 締切は締切後に取った
    assert left == 0 and c2.counts["before_deadline"] == 10


def test_log_has_only_counts(tmp_path):
    clock = Clock(9, 0)
    c = collector(tmp_path, clock, realtime.at(DAY, "10:20"))
    c.collect(c.plan())
    text = realtime.log_counts(c.counts, c.fetcher.counts, None, True)
    assert "12.3" not in text and "引き継ぐ: はい" in text
