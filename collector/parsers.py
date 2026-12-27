"""3連複・単勝複勝・拡連複・2連単2連複・直前情報のページを読む。ページそのものは残さず、読み取った値と表の文字だけを残す。"""
from __future__ import annotations

import re

from bs4 import BeautifulSoup

CANCELLED = "該当レースは中止になりました"


def _number(text):
    text = (text or "").strip()
    return text if re.fullmatch(r"-?\d+(?:\.\d+)?", text) else None


def _clean(text):
    return " ".join((text or "").split())


def soup_of(html):
    return BeautifulSoup(html, "html.parser")


def cancelled(soup):
    return CANCELLED in soup.get_text()


def tables_text(soup):
    """データの表（div.table1）と水面気象の文字だけを、行ごとのセルの並びで返す。読み取りの予備。"""
    tables = []
    for block in soup.select("div.table1"):
        rows = []
        for tr in block.select("tr"):
            cells = [_clean(cell.get_text(" ")) for cell in tr.select("th, td")]
            if any(cells):
                rows.append(cells)
        if rows:
            tables.append(rows)
    weather = soup.select_one("div.weather1")
    if weather:
        tables.append([[_clean(weather.get_text(" "))]])
    return tables


def parse_trio(soup):
    """3連複 {"1=2=3": "倍率"}。"""
    blocks = soup.select("div.table1")
    if not blocks:
        return {}
    quotes = {}
    second = None
    for tr in blocks[-1].select("table > tbody > tr"):
        tds = tr.select("td")
        if not tds:
            continue
        if "is-fs14" in (tds[0].get("class") or []):
            second = _number(tds[0].get_text())
            pairs = zip(tds[1::3], tds[2::3])
        else:
            pairs = zip(tds[::2], tds[1::2])
        if second is None:
            return {}
        for first, (third_cell, odds_cell) in enumerate(pairs, 1):
            third = _number(third_cell.get_text())
            value = _number(odds_cell.get_text())
            if third is None:
                break
            a, b, c = first, int(second), int(third)
            if not a < b < c <= 6:
                break
            if value is not None:
                quotes[f"{a}={b}={c}"] = value
    return quotes


def parse_win_place(soup):
    """単勝 {"1": "倍率"} と複勝 {"1": ["下限", "上限"]}。"""
    units = soup.select("div.grid_unit")
    if len(units) < 2:
        return {}

    def rows(unit):
        return [tr.select("td") for tr in unit.select("div.table1 > table > tbody > tr")]
    win, place = {}, {}
    for tds in rows(units[0]):
        if len(tds) >= 3 and _number(tds[0].get_text()) and _number(tds[2].get_text()):
            win[_clean(tds[0].get_text())] = _number(tds[2].get_text())
    for tds in rows(units[1]):
        if len(tds) >= 3 and _number(tds[0].get_text()):
            values = [_number(part) for part in tds[2].get_text().split("-")]
            if values and all(values):
                place[_clean(tds[0].get_text())] = values
    return {"win": win, "place": place} if win or place else {}


def parse_wide(soup):
    """拡連複 {"1=2": ["下限", "上限"]}。

    列は1番目の艇（1〜6）、行は2番目の艇（2〜6）で、1マスは (2番目の艇, 倍率) の2セル。
    1番目 < 2番目 でないマスは空欄。形が想定と違えば空にする。
    """
    for block in soup.select("div.table1"):
        rows = [tr.select("td") for tr in block.select("table > tbody > tr")]
        if len(rows) != 5 or any(len(tds) != 12 for tds in rows):
            continue
        quotes = {}
        for second, tds in enumerate(rows, 2):
            for first in range(1, second):
                lane, odds = tds[2 * first - 2], tds[2 * first - 1]
                if _number(lane.get_text()) != str(second):
                    return {}
                values = [_number(part) for part in odds.get_text().split("-")]
                if len(values) == 2 and all(values):
                    quotes[f"{first}={second}"] = values
        return quotes
    return {}


def parse_exacta_quinella(soup):
    """2連単 {"1-2": "倍率"} と2連複 {"1=2": "倍率"}。形が想定と違えば空にする。

    どちらの表も5行×6列で、列が1番目の艇、1マスは (相手の艇, 倍率) の2セル。
    2連単は全部のマスが埋まり、2連複は 1番目 < 2番目 のマスだけが埋まる。
    """
    tables = []
    for block in soup.select("div.table1"):
        rows = [tr.select("td") for tr in block.select("table > tbody > tr")]
        if len(rows) == 5 and all(len(tds) == 12 for tds in rows):
            tables.append(rows)
    if len(tables) != 2:
        return {}
    exacta, quinella = {}, {}
    for row in range(5):
        for first in range(1, 7):
            other = [n for n in range(1, 7) if n != first][row]
            lane, odds = tables[0][row][2 * first - 2], tables[0][row][2 * first - 1]
            if _number(lane.get_text()) != str(other):
                return {}
            if value := _number(odds.get_text()):
                exacta[f"{first}-{other}"] = value
            second = row + 2
            if first < second:
                lane, odds = tables[1][row][2 * first - 2], tables[1][row][2 * first - 1]
                if _number(lane.get_text()) != str(second):
                    return {}
                if value := _number(odds.get_text()):
                    quinella[f"{first}={second}"] = value
    return {"exacta": exacta, "quinella": quinella} if exacta or quinella else {}


def _unit(text, suffix):
    text = _clean(text).replace(suffix, "")
    return _number(text)


def parse_beforeinfo(soup):
    """直前情報: 艇ごとの体重・展示タイム・チルト・プロペラ・部品交換・調整重量、スタート展示、水面気象。"""
    units = soup.select("div.grid_unit")
    if len(units) < 2:
        return {}
    boats = {}
    for tbody in units[0].select("div.table1 > table > tbody"):
        trs = tbody.select("tr")
        if len(trs) < 3:
            continue
        first = trs[0].select("td")
        lane = _number(first[0].get_text()) if first else None
        if lane is None or len(first) < 9:
            continue
        third = trs[2].select("td")
        boats[lane] = {
            "weight": _unit(first[3].get_text(), "kg"),
            "exhibition_time": _number(first[4].get_text()),
            "tilt": _number(first[5].get_text()),
            "propeller": _clean(first[6].get_text()) or None,
            "parts_exchange": [_clean(li.get_text()) for li in first[7].select("li") if _clean(li.get_text())],
            "weight_adjustment": _number(third[-3].get_text()) if len(third) >= 3 else None,
        }
    start = []
    for tr in units[1].select("div.table1 > table > tbody > tr"):
        spans = tr.select("div > span")
        if len(spans) >= 3:
            st = _clean(spans[2].get_text())
            start.append({"lane": _number(spans[0].get_text()), "st": st or None})
        else:
            start.append({"lane": None, "st": None})
    weather = {}
    block = units[1].select_one("div.weather1")
    if block:
        title = block.select_one(".weather1_title")
        weather["as_of"] = _clean(title.get_text()).split(" ")[-1] if title else None
        for item in block.select("div.weather1_bodyUnit"):
            label = item.select_one(".weather1_bodyUnitLabelTitle")
            value = item.select_one(".weather1_bodyUnitLabelData")
            if label and value:
                weather[_clean(label.get_text())] = _clean(value.get_text())
            elif label:
                weather["天候"] = _clean(label.get_text())
            image = item.select_one(".weather1_bodyUnitImage")
            codes = [c for c in (image.get("class") or []) if c.startswith("is-")] if image else []
            for code in codes:
                if code.startswith("is-wind"):
                    weather["風向コード"] = code
                elif code.startswith("is-direction"):
                    weather["水面の向きコード"] = code
    return {"boats": boats, "start_exhibition": start, "weather": weather}
