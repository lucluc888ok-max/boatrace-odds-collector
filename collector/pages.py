"""公式サイトのページを読む部分（取得と読み取り）。"""
from __future__ import annotations

import re
import time
from datetime import date, time as clock_time
from html import unescape
from urllib.error import HTTPError
from urllib.request import HTTPRedirectHandler, Request, build_opener

HOST = "https://www.boatrace.jp"
MIN_INTERVAL = 3.0          # 1ページごとに空ける秒数
MAX_ERRORS_IN_ROW = 5       # 続けて失敗したら止める回数
MAX_PAGE = 2 * 1024 * 1024
USER_AGENT = "boatrace-odds-collector (personal research; low frequency)"
VENUE = re.compile(r"0[1-9]|1[0-9]|2[0-4]")
# 3連単、3連複、単勝・複勝、拡連複、2連単・2連複、直前情報（出走表は締切時刻の確認用）
PAGE_KINDS = ("odds3t", "odds3f", "oddstf", "oddsk", "odds2tf", "beforeinfo", "racelist")


class Stop(Exception):
    """取得をすべて止める（拒否された、エラーが続いた、など）。"""


class NoRedirects(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def page_url(kind, day: date, venue=None, race=None):
    if kind == "index":
        return f"{HOST}/owpc/pc/race/index?hd={day:%Y%m%d}"
    if kind not in PAGE_KINDS or not VENUE.fullmatch(venue or "") or not 1 <= race <= 12:
        raise ValueError("ページの指定が正しくありません")
    return f"{HOST}/owpc/pc/race/{kind}?rno={race}&jcd={venue}&hd={day:%Y%m%d}"


def _download(url):
    request = Request(url, headers={"User-Agent": USER_AGENT})
    with build_opener(NoRedirects()).open(request, timeout=20) as response:
        body = response.read(MAX_PAGE + 1)
    if len(body) > MAX_PAGE:
        raise ValueError("ページが大きすぎます")
    return body


class Fetcher:
    """同時に1つだけ、前の取得から3秒以上空けて取りに行く。"""

    def __init__(self, download=_download, sleep=time.sleep, clock=time.monotonic, interval=MIN_INTERVAL):
        self.download, self.sleep, self.clock, self.interval = download, sleep, clock, interval
        self.last = None
        self.errors_in_row = 0
        self.counts = {"pages": 0, "errors": 0}

    def get(self, url):
        if self.last is not None:
            wait = self.interval - (self.clock() - self.last)
            if wait > 0:
                self.sleep(wait)
        self.last = self.clock()
        self.counts["pages"] += 1
        try:
            body = self.download(url)
        except HTTPError as error:
            if error.code in {403, 429}:
                raise Stop(f"公式サイトに断られました（HTTP {error.code}）") from error
            return self._failed()
        except (OSError, ValueError):
            return self._failed()
        finally:
            self.last = self.clock()
        self.errors_in_row = 0
        return body

    def _failed(self):
        self.counts["errors"] += 1
        self.errors_in_row += 1
        if self.errors_in_row >= MAX_ERRORS_IN_ROW:
            raise Stop("エラーが続いたので止めました")
        return None


def text(body):
    return unescape(body.decode("utf-8", errors="replace"))


def parse_venues(html, day: date):
    """その日の開催場（場コード）を、ページに出てくる順に返す。"""
    found = []
    for venue, hd in re.findall(r"raceindex\?jcd=(\d\d)&(?:amp;)?hd=(\d{8})", html):
        if hd == f"{day:%Y%m%d}" and VENUE.fullmatch(venue) and venue not in found:
            found.append(venue)
    return found


def parse_deadlines(html):
    """出走表・オッズのページ上部にある「締切予定時刻」の行から、レース番号→時刻 を返す。"""
    match = re.search(r"締切予定時刻</td>(.*?)</tr>", html, re.S)
    if not match:
        return {}
    times = re.findall(r"<td[^>]*>\s*(\d{1,2}:\d\d)\s*</td>", match[1])
    deadlines = {}
    for number, value in enumerate(times[:12], 1):
        hour, minute = map(int, value.split(":"))
        if hour <= 23 and minute <= 59:
            deadlines[number] = clock_time(hour, minute)
    return deadlines


def parse_odds(html):
    """3連単オッズ表を {(1着, 2着, 3着): 倍率の文字列} で返す。形が想定と違えば空にする。"""
    table = re.search(r'<thead class="is-p15-7 is-fs14">(.*?)</thead>\s*'
                      r'<tbody class="is-p3-0">(.*?)</tbody>', html, re.S)
    if not table:
        return {}
    first = tuple(map(int, re.findall(r'<th class="is-boatColor([1-6])">\s*\1\s*</th>', table[1])))
    rows = re.findall(r"<tr>(.*?)</tr>", table[2], re.S)
    if sorted(first) != [1, 2, 3, 4, 5, 6] or len(rows) != 20:
        return {}
    second = ()
    quotes = {}
    for index, row in enumerate(rows):
        cells = re.findall(r"<td([^>]*)>([^<]*)</td>", row)
        width = 3 if index % 4 == 0 else 2
        if len(cells) != 6 * width:
            return {}
        if width == 3:
            if any('rowspan="4"' not in attrs or not re.fullmatch(r"[1-6]", value.strip())
                   for attrs, value in cells[::3]):
                return {}
            second = tuple(int(value.strip()) for _, value in cells[::3])
        for column, (win, place) in enumerate(zip(first, second)):
            show_attrs, show = cells[column * width + width - 2]
            value_attrs, value = cells[column * width + width - 1]
            if ("is-boatColor" not in show_attrs or not re.fullmatch(r"[1-6]", show.strip())
                    or not re.search(r'class="oddsPoint(?:\s|")', value_attrs)):
                return {}
            key = (win, place, int(show.strip()))
            if len(set(key)) != 3 or key in quotes:
                return {}
            value = value.strip()
            quotes[key] = value if re.fullmatch(r"\d+(?:\.\d+)?", value) else None
    return {key: value for key, value in quotes.items() if value is not None}


def page_labels(html):
    """ページ上の表示: 締切後の表示か、オッズ更新時間はいつか。"""
    updated = re.search(r"オッズ更新時間\s*(\d\d:\d\d)", html)
    return {"closed_label": "締切時オッズ" in html, "odds_updated": updated[1] if updated else None}
