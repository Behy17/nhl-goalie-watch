"""Offline testy. Fixtury jsou syntetické, ale kopírují klíče a HTML strukturu
ověřenou na živé stránce DailyFaceoff (prosinec 2026). Spuštění: python -m unittest -v"""
import argparse
import json
import os
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import goalie_watch as gw  # noqa: E402


def game_json(away, home, ag, hg, a_status=None, h_status=None, gmt="2026-12-21T19:00:00.000Z"):
    def side(p, slug, abbr, goalie, st):
        return {
            f"{p}TeamSlug": slug, f"{p}TeamAbbreviation": abbr, f"{p}TeamName": slug.replace("-", " ").title(),
            f"{p}GoalieName": goalie, f"{p}GoalieId": 1, f"{p}GoalieWins": 9, f"{p}GoalieLosses": 7,
            f"{p}GoalieOvertimeLosses": 3, f"{p}GoalieShutouts": 0, f"{p}GoalieSavePercentage": "0.907",
            f"{p}GoalieGoalsAgainstAvg": "2.73",
            f"{p}NewsStrengthId": 2 if st == "Confirmed" else None, f"{p}NewsStrengthName": st,
            f"{p}NewsSourceName": "Beat Writer" if st else None,
        }
    g = {"date": "2026-12-21", "time": "14:00", "dateGmt": gmt}
    g.update(side("away", away[0], away[1], ag, a_status))
    g.update(side("home", home[0], home[1], hg, h_status))
    return g


def page(games, d="2026-12-21"):
    nd = {"props": {"pageProps": {"data": games, "date": d, "specificDate": True}},
          "page": "/starting-goalies/[[...date]]", "buildId": "x"}
    return f'<html><body><script id="__NEXT_DATA__" type="application/json">{json.dumps(nd)}</script></body></html>'


WSH = ("washington-capitals", "WSH")
TOR = ("toronto-maple-leafs", "TOR")
HTML_ONLY = """<html><body>
<article>
 <div><span>Ottawa Senators at Chicago Blackhawks</span><span>2026-12-20T13:00:00.000Z</span></div>
 <div><span>Linus Ullmark</span><div><span>Confirmed</span></div><span>2026-12-20T12:09:50.009Z</span>
  <table><tr><td>W-L-OTL:</td><td><span>18-4-1</span></td></tr><tr><td>GAA:</td><td>1.78</td></tr>
  <tr><td>SV%:</td><td>0.928</td></tr><tr><td>SO:</td><td>1</td></tr></table>
  <a href="/teams/ottawa-senators/line-combinations"><span>Line Combos</span></a></div>
 <div><span>Drew Commesso</span><span>Likely</span>
  <a href="/teams/chicago-blackhawks/line-combinations"><span>Line Combos</span></a></div>
</article></body></html>"""


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.state = Path(self.tmp.name) / "state.json"
        gw.STATE_FILE = self.state
        self.sent = []
        os.environ["TELEGRAM_BOT_TOKEN"] = "x"
        os.environ["TELEGRAM_CHAT_ID"] = "1"
        mock.patch.object(gw.Notifier, "send", lambda _s, t: self.sent.append(t)).start()
        self.addCleanup(mock.patch.stopall)

    def tearDown(self):
        self.tmp.cleanup()

    def run_with(self, html, nhl_games=1, date="2026-12-21"):
        src = Path(self.tmp.name) / "p.html"
        src.write_text(html, encoding="utf-8")
        nhl = Path(self.tmp.name) / "nhl.json"
        nhl.write_text(json.dumps({"games": [{"startTimeUTC": "2026-12-21T19:00:00Z"}] * nhl_games}))
        args = argparse.Namespace(dry_run=False, date=date, force=False, source_file=str(src),
                                  nhl_file=str(nhl), verbose=False)
        before = len(self.sent)
        self.assertEqual(gw.run(args), 0)
        return self.sent[before:]


class TestFlow(Base):
    def test_dedup_and_change(self):
        self.assertEqual(self.run_with(page([game_json(WSH, TOR, "Logan Thompson", "Anthony Stolarz")])), [])
        m = self.run_with(page([game_json(WSH, TOR, "Logan Thompson", "Anthony Stolarz", None, "Likely")]))
        self.assertEqual(m, [], "Likely se ignoruje")
        m = self.run_with(page([game_json(WSH, TOR, "Logan Thompson", "Anthony Stolarz", None, "Confirmed")]))
        self.assertEqual(len(m), 1)
        self.assertIn("CONFIRMED", m[0]); self.assertIn("TOR: <b>Anthony Stolarz</b>", m[0])
        self.assertIn("20:00 SEČ (21. 12.)", m[0]); self.assertIn("SV% .907", m[0])
        m = self.run_with(page([game_json(WSH, TOR, "Logan Thompson", "Anthony Stolarz", None, "Confirmed")]))
        self.assertEqual(m, [], "žádná duplicita")
        m = self.run_with(page([game_json(WSH, TOR, "Logan Thompson", "Joseph Woll", None, "Confirmed")]))
        self.assertEqual(len(m), 1); self.assertIn("ZMĚNA", m[0]); self.assertIn("místo: Anthony Stolarz", m[0])
        m = self.run_with(page([game_json(WSH, TOR, "Logan Thompson", "Joseph Woll", "Confirmed", "Confirmed")]))
        self.assertEqual(len(m), 1); self.assertIn("WSH: <b>Logan Thompson</b>", m[0])
        st = json.loads(self.state.read_text())
        self.assertEqual(st["days"]["2026-12-21"]["notified"]["washington-capitals@toronto-maple-leafs"]
                         ["toronto-maple-leafs"]["goalie"], "joseph-woll")

    def test_both_confirmed_one_message(self):
        m = self.run_with(page([game_json(WSH, TOR, "A B", "C D", "Confirmed", "Confirmed")]))
        self.assertEqual(len(m), 1); self.assertIn("WSH:", m[0]); self.assertIn("TOR:", m[0])

    def test_zero_games_warns_once(self):
        self.assertIn("0 zápasů", self.run_with(page([]), nhl_games=5)[0])
        self.assertEqual(self.run_with(page([]), nhl_games=5), [])

    def test_no_games_day_quiet(self):
        self.assertEqual(self.run_with(page([]), nhl_games=0), [])

    def test_structure_change_warns_once(self):
        bad = page([{"foo": 1}])
        self.assertIn("struktury", self.run_with(bad)[0])
        self.assertEqual(self.run_with(bad), [])

    def test_wrong_date_detected(self):
        self.assertIn("datum", self.run_with(page([], d="2026-12-20"))[0])

    def test_html_fallback(self):
        m = self.run_with(HTML_ONLY, date="2026-12-21")
        self.assertTrue(any("fallback" in x for x in m))
        conf = [x for x in m if "CONFIRMED" in x]
        self.assertEqual(len(conf), 1)
        self.assertIn("OTT @ CHI", conf[0]); self.assertIn("Linus Ullmark", conf[0])
        self.assertIn("18-4-1", conf[0]); self.assertNotIn("Commesso", conf[0])


class TestDates(unittest.TestCase):
    def d(self, s):
        return gw.et_game_date(datetime.fromisoformat(s).replace(tzinfo=timezone.utc)).isoformat()

    def test_et_day_boundaries(self):
        self.assertEqual(self.d("2026-12-22T03:59:00"), "2026-12-21")   # 22:59 ET
        self.assertEqual(self.d("2026-12-22T05:01:00"), "2026-12-22")   # 00:01 ET
        self.assertEqual(self.d("2027-03-15T03:30:00"), "2027-03-14")   # EDT: 23:30 ET
        self.assertEqual(self.d("2027-03-15T04:30:00"), "2027-03-15")   # EDT: 00:30 ET

    def test_prague_label(self):
        self.assertTrue(gw.prague_time_label(datetime(2026, 12, 22, 0, 0, tzinfo=timezone.utc)).startswith("01:00 SEČ"))
        self.assertTrue(gw.prague_time_label(datetime(2027, 4, 10, 23, 0, tzinfo=timezone.utc)).startswith("01:00 SELČ"))


class TestHttp(unittest.TestCase):
    def test_blocked(self):
        r = mock.Mock(status_code=403, text="<title>Just a moment...</title>", headers={})
        s = mock.Mock(get=mock.Mock(return_value=r))
        with self.assertRaises(gw.FetchError) as cm:
            gw.http_get(s, "u")
        self.assertEqual(cm.exception.kind, "blocked")
        self.assertEqual(s.get.call_count, 1, "na blokaci se neretryuje")


if __name__ == "__main__":
    unittest.main()
