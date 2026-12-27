"""過去レース取得の仕組みを、作り物のページだけで確かめる。公式サイトにはつながない。"""
import json
from datetime import date, datetime, timedelta, timezone

import pytest

from collector import backfill, pages, parsers, storage
from tests.test_pages_storage import INDEX, odds_page

JST = timezone(timedelta(hours=9))
DAY = date(2026, 12, 25)


def trio_page(value="5.5"):
    """3連複: 2番目の艇ごとに行がまとまり、最初の行は列ごとに (2番目, 3番目, 倍率) の3セル。"""
    rows = []
    for b in range(2, 6):
        for i, c in enumerate(range(b + 1, 7)):
            cells = []
            for a in range(1, 7):
                if i == 0:
                    cells.append(f'<td class="is-fs14 is-boatColor{b}">{b}</td>')
                if a < b:
                    cells.append(f'<td class="is-boatColor{c}">{c}</td><td class="oddsPoint">{value}</td>')
                else:
                    cells.append('<td class="is-disabled"></td><td class="is-disabled"></td>')
            rows.append("<tr>" + "".join(cells) + "</tr>")
    return (f'<div class="table1"><table><tbody><tr><td>x</td></tr></tbody></table></div>'
            f'<div class="table1"><table><tbody>{"".join(rows)}</tbody></table></div>')


def win_place_page():
    win = "".join(f"<tr><td>{n}</td><td>選手{n}</td><td>{n}.5</td></tr>" for n in range(1, 7))
    place = "".join(f"<tr><td>{n}</td><td>選手{n}</td><td>1.{n}-2.{n}</td></tr>" for n in range(1, 7))
    unit = '<div class="grid_unit"><div class="table1"><table><tbody>{}</tbody></table></div></div>'
    return unit.format(win) + unit.format(place)


def wide_page(value=lambda a, b: f"{a}.{b}-{b}.{a}"):
    """拡連複: 行が2番目の艇、列が1番目の艇。1マスは (2番目の艇, 下限-上限) の2セル。"""
    head = "".join(f'<th class="is-boatColor{a}">{a}</th><th>選手{a}</th>' for a in range(1, 7))
    rows = []
    for b in range(2, 7):
        cells = "".join(f'<td class="is-boatColor{b}">{b}</td><td class="oddsPoint">{value(a, b)}</td>' if a < b
                        else '<td class="is-disabled"></td><td class="is-disabled"></td>' for a in range(1, 7))
        rows.append(f"<tr>{cells}</tr>")
    return ('<div class="table1"><table><tbody><tr><td>x</td></tr></tbody></table></div>'
            f'<div class="table1"><table><thead><tr>{head}</tr></thead><tbody>{"".join(rows)}</tbody></table></div>')


def exacta_quinella_page(absent=None):
    """2連単（全部のマス）と2連複（1番目 < 2番目 のマスだけ）。1マスは (相手の艇, 倍率) の2セル。"""
    def cell(a, b, value):
        return f'<td class="is-boatColor{b}">{b}</td><td class="oddsPoint">{"欠場" if absent in (a, b) else value}</td>'
    blank = '<td class="is-disabled"></td><td class="is-disabled"></td>'
    exacta, quinella = "", ""
    for row in range(5):
        others = {a: [n for n in range(1, 7) if n != a][row] for a in range(1, 7)}
        exacta += "<tr>" + "".join(cell(a, b, f"{a}{b}.0") for a, b in others.items()) + "</tr>"
        quinella += "<tr>" + "".join(cell(a, row + 2, f"{a}.{row + 2}") if a < row + 2 else blank
                                     for a in range(1, 7)) + "</tr>"
    block = '<div class="table1"><table><tbody>{}</tbody></table></div>'
    return block.format("<tr><td>x</td></tr>") + block.format(exacta) + block.format(quinella)


def before_page():
    boats = ""
    for n in range(1, 7):
        boats += (f"<tbody><tr><td>{n}</td><td>図</td><td><a>選手{n}</a></td><td>52.{n}kg</td>"
                  f"<td>6.7{n}</td><td>-0.5</td><td>新</td><td><ul><li>リング</li></ul></td><td>前</td></tr>"
                  f"<tr><td>c</td></tr><tr><td>0.0</td><td>-</td><td>.1{n}</td></tr></tbody>")
    starts = "".join(f"<tr><td><div><span>{n}</span><span>x</span><span>.1{n}</span></div></td></tr>"
                     for n in range(1, 7))
    weather = ('<div class="weather1"><p class="weather1_title">水面気象情報　11R時点</p>'
               '<div class="weather1_body">'
               '<div class="weather1_bodyUnit"><p class="weather1_bodyUnitImage is-direction3"></p>'
               '<div><span class="weather1_bodyUnitLabelTitle">気温</span>'
               '<span class="weather1_bodyUnitLabelData">12.0℃</span></div></div>'
               '<div class="weather1_bodyUnit"><div><span class="weather1_bodyUnitLabelTitle">曇り</span></div></div>'
               '<div class="weather1_bodyUnit"><div><span class="weather1_bodyUnitLabelTitle">風速</span>'
               '<span class="weather1_bodyUnitLabelData">3m</span></div></div>'
               '<div class="weather1_bodyUnit"><p class="weather1_bodyUnitImage is-wind7"></p></div>'
               '<div class="weather1_bodyUnit"><div><span class="weather1_bodyUnitLabelTitle">波高</span>'
               '<span class="weather1_bodyUnitLabelData">2cm</span></div></div>'
               '</div></div>')
    return (f'<div class="grid_unit"><div class="table1"><table>{boats}</table></div></div>'
            f'<div class="grid_unit"><div class="table1"><table><tbody>{starts}</tbody></table></div>{weather}</div>')


def test_parse_trio_win_place_and_beforeinfo():
    trio = parsers.parse_trio(parsers.soup_of(trio_page()))
    assert len(trio) == 20 and trio["1=2=3"] == "5.5" and trio["4=5=6"] == "5.5"
    tf = parsers.parse_win_place(parsers.soup_of(win_place_page()))
    assert tf["win"]["3"] == "3.5" and tf["place"]["6"] == ["1.6", "2.6"]
    info = parsers.parse_beforeinfo(parsers.soup_of(before_page()))
    assert info["boats"]["2"] == {"weight": "52.2", "exhibition_time": "6.72", "tilt": "-0.5",
                                  "propeller": "新", "parts_exchange": ["リング"], "weight_adjustment": "0.0"}
    assert info["start_exhibition"][0] == {"lane": "1", "st": ".11"}
    assert info["weather"] == {"as_of": "11R時点", "気温": "12.0℃", "水面の向きコード": "is-direction3",
                               "天候": "曇り", "風速": "3m", "風向コード": "is-wind7", "波高": "2cm"}
    assert parsers.tables_text(parsers.soup_of(win_place_page()))[0][0] == ["1", "選手1", "1.5"]
    assert parsers.parse_trio(parsers.soup_of("<p></p>")) == {}
    assert parsers.cancelled(parsers.soup_of("<p>※ 該当レースは中止になりました。</p>"))


def test_parse_wide():
    wide = parsers.parse_wide(parsers.soup_of(wide_page()))
    assert len(wide) == 15 and wide["1=2"] == ["1.2", "2.1"] and wide["3=5"] == ["3.5", "5.3"]
    # 欠場した艇を含むマスだけが抜ける
    absent = parsers.parse_wide(parsers.soup_of(wide_page(lambda a, b: "欠場" if 4 in (a, b) else "1.0-1.5")))
    assert len(absent) == 10 and not any("4" in key for key in absent)
    # ほかの券種のページを読んでも、拡連複として保存しない
    assert parsers.parse_wide(parsers.soup_of(trio_page())) == {}
    assert parsers.parse_wide(parsers.soup_of(win_place_page())) == {}


def test_parse_exacta_quinella():
    data = parsers.parse_exacta_quinella(parsers.soup_of(exacta_quinella_page()))
    assert len(data["exacta"]) == 30 and data["exacta"]["1-2"] == "12.0" and data["exacta"]["6-5"] == "65.0"
    assert len(data["quinella"]) == 15 and data["quinella"]["1=2"] == "1.2" and data["quinella"]["5=6"] == "5.6"
    absent = parsers.parse_exacta_quinella(parsers.soup_of(exacta_quinella_page(absent=3)))
    assert len(absent["exacta"]) == 20 and len(absent["quinella"]) == 10
    for other in (wide_page(), trio_page(), win_place_page()):
        assert parsers.parse_exacta_quinella(parsers.soup_of(other)) == {}


def official(url, cancelled_race=None):
    if "index?" in url:
        return INDEX
    if cancelled_race and f"rno={cancelled_race}&" in url:
        return "<p>※ 該当レースは中止になりました。</p>"
    if "odds3t" in url:
        return odds_page(closed=True)
    if "odds3f" in url:
        return trio_page()
    if "oddstf" in url:
        return win_place_page()
    return before_page()


class Clock:
    def __init__(self):
        self.t = datetime(2026, 12, 25, 22, 0, tzinfo=JST)

    def now(self):
        return self.t

    def sleep(self, seconds):
        self.t += timedelta(seconds=seconds)

    def mono(self):
        return self.t.timestamp()


def job(tmp_path, clock, stop_at=None, **kwargs):
    seen = []

    def download(url):
        seen.append(url)
        return official(url).encode()
    fetcher = pages.Fetcher(download=download, sleep=clock.sleep, clock=clock.mono)
    b = backfill.Backfill(storage.LocalStore(tmp_path), fetcher, stop_at or clock.t + timedelta(hours=5),
                          now=clock.now, **kwargs)
    return b, seen


def test_one_race_saves_all_four_pages_without_html(tmp_path):
    clock = Clock()
    b, seen = job(tmp_path, clock, venues=["12"], max_races=1)
    assert b.run([DAY]) == "試しの件数に達した"
    record = json.loads((tmp_path / "races/2026/12/25/12/01.json").read_text())
    assert record["status"] == "ok" and set(record["pages"]) == set(backfill.KINDS)
    assert len(record["pages"]["odds3t"]["data"]) == 120
    assert record["pages"]["odds3t"]["closed_label"] is True
    assert record["pages"]["odds3t"]["deadline_on_page"] == "10:00"
    assert len(record["pages"]["odds3f"]["data"]) == 20
    assert record["pages"]["beforeinfo"]["data"]["weather"]["as_of"] == "11R時点"
    assert "<td" not in json.dumps(record, ensure_ascii=False)        # ページそのものは残さない
    assert [u.split("/race/")[1].split("?")[0] for u in seen] == ["index", *backfill.KINDS]
    assert not (tmp_path / "days").exists()                             # 試しでは日の完了にしない
    assert all(n == 1 for n in b.quality.values()), b.quality
    text = backfill.log_quality(b.quality, 1)
    assert "3連単120通り 1" in text and "12.3" not in text


def test_resume_skips_saved_races_and_marks_day_done(tmp_path):
    clock = Clock()
    b, _ = job(tmp_path, clock, venues=["12"], max_races=2)
    b.run([DAY])
    b2, seen = job(tmp_path, clock)
    assert b2.run([DAY]) is None
    assert b2.counts["races_skipped"] == 2 and b2.counts["races_saved"] == 22   # 2場×12R − 2
    assert json.loads((tmp_path / "days/2026/12/25.json").read_text())["venues"] == ["01", "12"]
    b3, seen3 = job(tmp_path, clock)
    b3.run([DAY])
    assert b3.counts["days_skipped"] == 1 and seen3 == []                 # 完了した日は1ページも読まない


def test_cancelled_is_not_saved_and_many_in_a_row_stop(tmp_path):
    clock = Clock()
    fetcher = pages.Fetcher(download=lambda url: official(url, cancelled_race=2).encode(),
                            sleep=clock.sleep, clock=clock.mono)
    b = backfill.Backfill(storage.LocalStore(tmp_path), fetcher, clock.t + timedelta(hours=5),
                          now=clock.now, venues=["01"])
    b.run([DAY])
    assert b.counts["cancelled"] == 1 and b.counts["races_saved"] == 11
    assert not (tmp_path / "races/2026/12/25/01/02.json").exists()    # 次回取り直す
    fetcher = pages.Fetcher(download=lambda url: (INDEX if "index?" in url else
                                                  "<p>※ 該当レースは中止になりました。</p>").encode(),
                            sleep=clock.sleep, clock=clock.mono)
    b = backfill.Backfill(storage.LocalStore(tmp_path / "x"), fetcher, clock.t + timedelta(hours=5), now=clock.now)
    with pytest.raises(pages.Stop):
        b.run([DAY])
    assert b.counts["cancelled"] == backfill.MAX_CANCELLED_IN_ROW


def test_stops_on_time(tmp_path):
    clock = Clock()
    b, _ = job(tmp_path, clock, stop_at=clock.t + timedelta(minutes=2), venues=["01"])
    assert b.run([DAY]) == "時間切れ"


def test_probe_stops_when_trifecta_cannot_be_read(tmp_path):
    clock = Clock()
    fetcher = pages.Fetcher(download=lambda url: (INDEX if "index?" in url else "<p></p>").encode(),
                            sleep=clock.sleep, clock=clock.mono)
    b = backfill.Backfill(storage.LocalStore(tmp_path), fetcher, clock.t + timedelta(hours=5), now=clock.now)
    with pytest.raises(pages.Stop):
        b.run([DAY])
    assert b.counts["races_saved"] == backfill.PROBE - 1


def test_window_only_late_night_to_morning():
    at = lambda h, m: datetime(2026, 12, 25, h, m, tzinfo=JST)  # noqa: E731
    assert backfill.window_end(at(23, 50)) == (datetime(2026, 12, 26, 3, 55, tzinfo=JST), 3.0)
    assert backfill.window_end(at(1, 0)) == (at(3, 55), 3.0)
    assert backfill.window_end(at(4, 10)) is None                       # 公式の休止時間
    assert backfill.window_end(at(5, 0)) == (at(7, 40), 3.0)
    assert backfill.window_end(at(7, 45)) is None                       # 締切5分前の取得の時間
    assert backfill.window_end(at(13, 0)) is None
    assert backfill.window_end(at(22, 0)) is None


def test_date_range_skips_months():
    days = list(backfill.date_range(date(2026, 8, 30), date(2026, 10, 2), {"2026-09"}))
    assert days == [date(2026, 8, 30), date(2026, 8, 31), date(2026, 10, 1), date(2026, 10, 2)]


def test_log_has_only_counts():
    text = backfill.log_counts({k: 1 for k in ["days_done", "days_skipped", "races_saved", "races_skipped",
                                               "races_incomplete", "cancelled", "trifecta_empty", "pages_empty"]},
                               {"pages": 4, "errors": 0}, None)
    assert "http" not in text and "12.3" not in text
