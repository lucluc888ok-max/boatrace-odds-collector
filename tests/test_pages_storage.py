"""作り物のページだけを使ったテスト。公式サイトにはつながない。"""
import gzip
import json
from datetime import date, datetime, timedelta
from urllib.error import HTTPError

import pytest

from datetime import timezone

from collector import pages, storage

JST = timezone(timedelta(hours=9))

DAY = date(2026, 12, 25)


def deadline_row(times):
    cells = "".join(f"<td>{t}</td>" for t in times)
    return f"<table><tr><td>締切予定時刻</td>{cells}</tr></table>"


TIMES = [f"{10 + i // 2}:{'00' if i % 2 == 0 else '30'}" for i in range(12)]  # 10:00, 10:30, ... 15:30


def odds_page(value="12.3", closed=False, times=TIMES):
    head = "".join(f'<th class="is-boatColor{lane}">{lane}</th>' for lane in range(1, 7))
    rows = []
    for second_index in range(5):
        for third_index in range(4):
            cells = []
            for first in range(1, 7):
                others = [x for x in range(1, 7) if x != first]
                second = others[second_index]
                third = [x for x in others if x != second][third_index]
                if third_index == 0:
                    cells.append(f'<td class="is-boatColor{second}" rowspan="4">{second}</td>')
                cells.append(f'<td class="is-boatColor{third}">{third}</td>')
                cells.append(f'<td class="oddsPoint">{value}</td>')
            rows.append("<tr>" + "".join(cells) + "</tr>")
    label = "締切時オッズ" if closed else "オッズ更新時間 10:52"
    return (f"{deadline_row(times)}{label}<thead class=\"is-p15-7 is-fs14\"><tr>{head}</tr></thead>"
            f"<tbody class=\"is-p3-0\">{''.join(rows)}</tbody>")


INDEX = ('<a href="/owpc/pc/race/raceindex?jcd=01&amp;hd=20261225">桐生</a>'
         '<a href="/owpc/pc/race/raceindex?jcd=12&hd=20261225">住之江</a>'
         '<a href="/owpc/pc/race/raceindex?jcd=12&hd=20261225">再掲</a>'
         '<a href="/owpc/pc/race/raceindex?jcd=05&hd=20261226">翌日</a>')


def test_parse_venues_deadlines_and_odds():
    assert pages.parse_venues(INDEX, DAY) == ["01", "12"]
    deadlines = pages.parse_deadlines(deadline_row(TIMES))
    assert deadlines[1].strftime("%H:%M") == "10:00" and deadlines[12].strftime("%H:%M") == "15:30"
    odds = pages.parse_odds(odds_page())
    assert len(odds) == 120 and odds[(1, 2, 3)] == "12.3"
    assert pages.parse_odds("<html></html>") == {}
    assert pages.page_labels(odds_page(closed=True))["closed_label"]
    assert pages.page_labels(odds_page())["odds_updated"] == "10:52"


def test_page_url_rejects_bad_keys():
    assert pages.page_url("odds3t", DAY, "07", 3).endswith("odds3t?rno=3&jcd=07&hd=20261225")
    with pytest.raises(ValueError):
        pages.page_url("odds3t", DAY, "25", 3)
    with pytest.raises(ValueError):
        pages.page_url("raceresult", DAY, "01", 1)


class FakeClock:
    def __init__(self, start):
        self.t = start

    def now(self):
        return self.t

    def sleep(self, seconds):
        self.t += timedelta(seconds=seconds)

    def mono(self):
        return self.t.timestamp()


def test_fetcher_waits_three_seconds_and_stops():
    clock = FakeClock(datetime(2026, 12, 25, 10, tzinfo=JST))
    waits = []

    def sleep(seconds):
        waits.append(round(seconds, 3))
        clock.sleep(seconds)
    fetcher = pages.Fetcher(download=lambda url: b"ok", sleep=sleep, clock=clock.mono)
    fetcher.get("a")
    clock.sleep(1)
    fetcher.get("b")
    assert waits == [2.0]

    def refuse(url):
        raise HTTPError(url, 429, "busy", None, None)
    with pytest.raises(pages.Stop):
        pages.Fetcher(download=refuse, sleep=lambda s: None).get("x")

    def broken(url):
        raise OSError("down")
    fetcher = pages.Fetcher(download=broken, sleep=lambda s: None)
    for _ in range(pages.MAX_ERRORS_IN_ROW - 1):
        assert fetcher.get("x") is None
    with pytest.raises(pages.Stop):
        fetcher.get("x")

def test_r2_store_requires_settings_and_hides_errors():
    with pytest.raises(storage.StorageError):
        storage.R2Store("", "b", "k", "s")

    def deny(request, timeout):
        raise HTTPError(request.full_url, 403, "secret-body", None, None)
    store = storage.R2Store("https://acct.r2.cloudflarestorage.com", "bucket", "AKID", "SECRET", opener=deny)
    with pytest.raises(storage.StorageError) as error:
        store.put("a/b.json", b"{}")
    assert "SECRET" not in str(error.value) and "secret-body" not in str(error.value)


def test_signature_matches_aws_documented_example():
    """AWS の公開ドキュメントにある S3 署名の例（GET Object）と一致すること。"""
    headers = storage.signed_headers(
        "GET", "https://examplebucket.s3.amazonaws.com/test.txt", b"",
        "AKIAIOSFODNN7EXAMPLE", "wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY",
        now=datetime(2013, 5, 24, tzinfo=timezone.utc), extra={"Range": "bytes=0-9"}, region="us-east-1")
    assert headers["authorization"].endswith(
        "SignedHeaders=host;range;x-amz-content-sha256;x-amz-date,"
        " Signature=f0e8bdb87c964420e857bd35b5d6ed310bd44f0170aba48dd91039c6036bdb41")
