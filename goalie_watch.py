#!/usr/bin/env python3
"""
NHL starting goalie watcher -> Telegram.

Zdroj:   https://www.dailyfaceoff.com/starting-goalies/YYYY-MM-DD (Next.js, data v <script id="__NEXT_DATA__">)
Kontrola: https://api-web.nhle.com/v1/score/YYYY-MM-DD (oficiální NHL API, jen pro ověření počtu zápasů)
Stav:    state.json (commitovaný workflowem zpět do repozitáře)

Použití:
  python goalie_watch.py                 # normální běh
  python goalie_watch.py --dry-run       # nic neposílá, stav neukládá, vypíše zprávy
  python goalie_watch.py --date 2026-12-20 --force --dry-run
  python goalie_watch.py --source-file tests/fixture.html --nhl-file tests/nhl.json --dry-run
"""
from __future__ import annotations

import argparse
import html
import json
import logging
import os
import re
import sys
import time
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import requests

ET = ZoneInfo("America/New_York")
PRAGUE = ZoneInfo("Europe/Prague")

DFO_URL = "https://www.dailyfaceoff.com/starting-goalies/{date}"
NHL_URL = "https://api-web.nhle.com/v1/score/{date}"

DEFAULT_UA = "nhl-goalie-watch/1.0 (personal Telegram notifier; 1 request per 15 min)"
USER_AGENT = os.environ.get("GOALIE_WATCH_UA", DEFAULT_UA)

STATE_FILE = Path(os.environ.get("GOALIE_WATCH_STATE", Path(__file__).with_name("state.json")))
STATE_KEEP_DAYS = 7
FAIL_THRESHOLD = 3            # kolik po sobě jdoucích selhání stažení, než pošlu varování
EARLY_SKIP_HOURS = 10         # dřív než X h před prvním zápasem DFO vůbec nestahuj
LATE_SKIP_MINUTES = 15        # X min po začátku posledního zápasu už nestahuj
HTTP_TIMEOUT = (10, 25)       # connect, read

STATUS_WORDS = {"confirmed", "likely", "unconfirmed", "expected", "projected"}

log = logging.getLogger("goalie_watch")


# --------------------------------------------------------------------------- model

@dataclass
class Side:
    team_slug: str
    team_abbr: str
    team_name: str
    goalie_name: str
    status: str               # "confirmed" / "likely" / "unconfirmed" / ...
    stats: dict[str, str] = field(default_factory=dict)
    source: str | None = None

    @property
    def goalie_key(self) -> str:
        return slugify(self.goalie_name)

    @property
    def confirmed(self) -> bool:
        return self.status == "confirmed"


@dataclass
class Game:
    away: Side
    home: Side
    start_utc: datetime | None

    @property
    def key(self) -> str:
        return f"{self.away.team_slug}@{self.home.team_slug}"

    @property
    def label(self) -> str:
        return f"{self.away.team_abbr} @ {self.home.team_abbr}"


class FetchError(Exception):
    def __init__(self, kind: str, msg: str):
        super().__init__(msg)
        self.kind = kind      # "blocked" | "network" | "http"


class ParseError(Exception):
    pass


# --------------------------------------------------------------------------- utils

def slugify(s: str) -> str:
    s = s.lower().strip()
    s = re.sub(r"[^a-z0-9]+", "-", s)
    return s.strip("-")


def parse_iso(s: str | None) -> datetime | None:
    if not s:
        return None
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00")).astimezone(timezone.utc)
    except ValueError:
        return None


def et_game_date(now_utc: datetime) -> date:
    """Herní den = kalendářní den v America/New_York (DST řeší zoneinfo)."""
    return now_utc.astimezone(ET).date()


def prague_time_label(dt_utc: datetime | None) -> str:
    if dt_utc is None:
        return "čas ?"
    local = dt_utc.astimezone(PRAGUE)
    zone = "SELČ" if local.dst() else "SEČ"
    return f"{local:%H:%M} {zone} ({local.day}. {local.month}.)"


# Fallback mapování slug -> zkratka (jen pro HTML fallback, JSON zkratky obsahuje)
TEAM_ABBR = {
    "anaheim-ducks": "ANA", "boston-bruins": "BOS", "buffalo-sabres": "BUF",
    "calgary-flames": "CGY", "carolina-hurricanes": "CAR", "chicago-blackhawks": "CHI",
    "colorado-avalanche": "COL", "columbus-blue-jackets": "CBJ", "dallas-stars": "DAL",
    "detroit-red-wings": "DET", "edmonton-oilers": "EDM", "florida-panthers": "FLA",
    "los-angeles-kings": "LAK", "minnesota-wild": "MIN", "montreal-canadiens": "MTL",
    "nashville-predators": "NSH", "new-jersey-devils": "NJD", "new-york-islanders": "NYI",
    "new-york-rangers": "NYR", "ottawa-senators": "OTT", "philadelphia-flyers": "PHI",
    "pittsburgh-penguins": "PIT", "san-jose-sharks": "SJS", "seattle-kraken": "SEA",
    "st-louis-blues": "STL", "tampa-bay-lightning": "TBL", "toronto-maple-leafs": "TOR",
    "utah-mammoth": "UTA", "utah-hockey-club": "UTA", "vancouver-canucks": "VAN",
    "vegas-golden-knights": "VGK", "washington-capitals": "WSH", "winnipeg-jets": "WPG",
}


# --------------------------------------------------------------------------- HTTP

def http_get(session: requests.Session, url: str, retries: int = 2) -> requests.Response:
    last: Exception | None = None
    for attempt in range(retries + 1):
        try:
            r = session.get(url, timeout=HTTP_TIMEOUT)
        except requests.RequestException as e:
            last = FetchError("network", f"{type(e).__name__}: {e}")
        else:
            body_head = r.text[:3000] if r.text else ""
            cf_challenge = (
                r.headers.get("cf-mitigated") == "challenge"
                or "Just a moment..." in body_head
                or "challenge-platform" in body_head
            )
            if r.status_code == 200 and not cf_challenge:
                return r
            if r.status_code in (401, 403, 429) or cf_challenge:
                # blokace se retry nezlepší a jen přitěžuje
                raise FetchError("blocked", f"HTTP {r.status_code}" + (" (Cloudflare challenge)" if cf_challenge else ""))
            last = FetchError("http", f"HTTP {r.status_code}")
            if r.status_code < 500:
                raise last
        if attempt < retries:
            time.sleep(5 * (attempt + 1))
    assert last is not None
    raise last


# --------------------------------------------------------------------------- DFO parsing

NEXT_DATA_RE = re.compile(r'<script[^>]+id="__NEXT_DATA__"[^>]*>(.*?)</script>', re.S)
REQUIRED_KEYS = ("homeTeamSlug", "awayTeamSlug", "homeGoalieName", "awayGoalieName",
                 "homeTeamAbbreviation", "awayTeamAbbreviation")


def _side_from_json(g: dict[str, Any], p: str) -> Side:
    def fmt(v: Any) -> str | None:
        return None if v is None or v == "" else str(v)

    stats: dict[str, str] = {}
    w, l, otl = g.get(f"{p}GoalieWins"), g.get(f"{p}GoalieLosses"), g.get(f"{p}GoalieOvertimeLosses")
    if None not in (w, l, otl):
        stats["W-L-OTL"] = f"{w}-{l}-{otl}"
    for label, k in (("SV%", "SavePercentage"), ("GAA", "GoalsAgainstAvg"), ("SO", "Shutouts")):
        v = fmt(g.get(f"{p}Goalie{k}"))
        if v is not None:
            stats[label] = v
    status = (g.get(f"{p}NewsStrengthName") or "Unconfirmed").strip().lower()
    return Side(
        team_slug=g[f"{p}TeamSlug"],
        team_abbr=g.get(f"{p}TeamAbbreviation") or TEAM_ABBR.get(g[f"{p}TeamSlug"], "?"),
        team_name=g.get(f"{p}TeamName") or g[f"{p}TeamSlug"],
        goalie_name=g[f"{p}GoalieName"],
        status=status,
        stats=stats,
        source=g.get(f"{p}NewsSourceName"),
    )


def parse_next_data(page_html: str, expected_date: str) -> list[Game] | None:
    """Vrací None, pokud __NEXT_DATA__ chybí (=> zkus HTML fallback). ParseError při změně struktury."""
    m = NEXT_DATA_RE.search(page_html)
    if not m:
        return None
    try:
        nd = json.loads(m.group(1))
        pp = nd["props"]["pageProps"]
        data = pp["data"]
    except (ValueError, KeyError, TypeError) as e:
        raise ParseError(f"__NEXT_DATA__ má jinou strukturu ({type(e).__name__}: {e})")
    if not isinstance(data, list):
        raise ParseError(f"pageProps.data není seznam ({type(data).__name__})")
    if pp.get("date") and pp["date"] != expected_date:
        raise ParseError(f"stránka vrátila datum {pp['date']}, čekal jsem {expected_date}")
    games: list[Game] = []
    for g in data:
        missing = [k for k in REQUIRED_KEYS if k not in g]
        if missing:
            raise ParseError(f"zápasu chybí klíče {missing}")
        games.append(Game(away=_side_from_json(g, "away"), home=_side_from_json(g, "home"),
                          start_utc=parse_iso(g.get("dateGmt"))))
    return games


ISO_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d+)?Z$")
TEAM_LINK_RE = re.compile(r"^/teams/([a-z0-9-]+)/")


def parse_html_fallback(page_html: str) -> list[Game]:
    """Záložní parser nad SSR HTML: <article> na zápas, uvnitř leaf <span> texty
    'Away at Home', ISO čas, [jméno brankáře, stav] x2. Ověřeno na struktuře z 12/2026."""
    from bs4 import BeautifulSoup

    soup = BeautifulSoup(page_html, "html.parser")
    games: list[Game] = []
    for art in soup.find_all("article"):
        leaves = [el.get_text(strip=True) for el in art.find_all(True)
                  if not el.find(True) and el.get_text(strip=True)]
        header = next((t for t in leaves if " at " in t), None)
        start = next((parse_iso(t) for t in leaves if ISO_RE.match(t)), None)
        status_idx = [i for i, t in enumerate(leaves) if t.lower() in STATUS_WORDS and i > 0]
        slugs: list[str] = []
        for a in art.find_all("a", href=True):
            mm = TEAM_LINK_RE.match(a["href"])
            if mm and mm.group(1) not in slugs:
                slugs.append(mm.group(1))
        if not header or len(status_idx) < 2:
            continue
        if len(slugs) < 2:
            away_name, home_name = header.split(" at ", 1)
            slugs = [slugify(away_name), slugify(home_name)]
        names = header.split(" at ", 1)
        sides = []
        for n, (si, slug) in enumerate(zip(status_idx[:2], slugs[:2])):
            nxt = status_idx[n + 1] if n + 1 < len(status_idx) else len(leaves)
            seg = leaves[si:nxt]
            stats = {}
            for lab in ("W-L-OTL", "GAA", "SV%", "SO"):
                if f"{lab}:" in seg:
                    j = seg.index(f"{lab}:")
                    if j + 1 < len(seg):
                        stats[lab] = seg[j + 1]
            sides.append(Side(team_slug=slug, team_abbr=TEAM_ABBR.get(slug, names[n].strip()),
                              team_name=names[n].strip(), goalie_name=leaves[si - 1],
                              status=leaves[si].lower(), stats=stats))
        games.append(Game(away=sides[0], home=sides[1], start_utc=start))
    return games


def load_dfo(session: requests.Session, game_date: str, source_file: str | None) -> tuple[list[Game], str]:
    """Vrací (zápasy, režim) kde režim je 'json' nebo 'html'."""
    if source_file:
        page = Path(source_file).read_text(encoding="utf-8")
    else:
        page = http_get(session, DFO_URL.format(date=game_date)).text
    games = parse_next_data(page, game_date)
    if games is not None:
        return games, "json"
    games = parse_html_fallback(page)
    return games, "html"


def load_nhl_schedule(session: requests.Session, game_date: str, nhl_file: str | None) -> list[datetime] | None:
    """Starty zápasů dne z oficiálního NHL API; None = nedostupné (nevadí)."""
    try:
        if nhl_file:
            j = json.loads(Path(nhl_file).read_text(encoding="utf-8"))
        else:
            j = http_get(session, NHL_URL.format(date=game_date), retries=1).json()
        return [d for d in (parse_iso(g.get("startTimeUTC")) for g in j.get("games", []))
                if d is not None] if isinstance(j.get("games"), list) else None
    except Exception as e:  # noqa: BLE001 - kontrolní zdroj nesmí shodit běh
        log.warning("NHL API nedostupné: %s", e)
        return None


# --------------------------------------------------------------------------- state

def load_state() -> dict[str, Any]:
    if STATE_FILE.exists():
        try:
            s = json.loads(STATE_FILE.read_text(encoding="utf-8"))
            if isinstance(s, dict) and isinstance(s.get("days"), dict):
                return s
        except ValueError:
            log.error("state.json je poškozený, začínám znovu (riziko duplicit pro dnešek)")
    return {"version": 1, "days": {}}


def day_state(state: dict[str, Any], d: str) -> dict[str, Any]:
    ds = state["days"].setdefault(d, {})
    ds.setdefault("notified", {})
    ds.setdefault("warnings", [])
    ds.setdefault("fail_streak", 0)
    return ds


def prune_state(state: dict[str, Any], today: date) -> None:
    cutoff = today - timedelta(days=STATE_KEEP_DAYS)
    for d in list(state["days"]):
        try:
            if date.fromisoformat(d) < cutoff:
                del state["days"][d]
        except ValueError:
            del state["days"][d]


def save_state(state: dict[str, Any]) -> None:
    tmp = STATE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=2, ensure_ascii=False, sort_keys=True) + "\n", encoding="utf-8")
    tmp.replace(STATE_FILE)


# --------------------------------------------------------------------------- Telegram

class Notifier:
    def __init__(self, session: requests.Session, dry_run: bool):
        self.session = session
        self.dry_run = dry_run
        self.token = os.environ.get("TELEGRAM_BOT_TOKEN", "")
        self.chat_id = os.environ.get("TELEGRAM_CHAT_ID", "")
        if not dry_run and (not self.token or not self.chat_id):
            raise SystemExit("Chybí TELEGRAM_BOT_TOKEN nebo TELEGRAM_CHAT_ID (env / GitHub Secrets).")

    def send(self, text: str) -> None:
        if self.dry_run:
            print("----- [DRY-RUN] Telegram -----\n" + text + "\n------------------------------")
            return
        url = f"https://api.telegram.org/bot{self.token}/sendMessage"
        payload = {"chat_id": self.chat_id, "text": text, "parse_mode": "HTML",
                   "disable_web_page_preview": True}
        for attempt in range(3):
            try:
                r = self.session.post(url, json=payload, timeout=HTTP_TIMEOUT)
            except requests.RequestException as e:
                err = f"{type(e).__name__}"
            else:
                if r.status_code == 200:
                    return
                if r.status_code == 429:
                    wait = int(r.json().get("parameters", {}).get("retry_after", 5))
                    time.sleep(min(wait, 30))
                    continue
                # token se do logu nedostane: logujeme jen popis chyby
                err = f"HTTP {r.status_code}: {r.json().get('description', '') if r.content else ''}"
                if 400 <= r.status_code < 500:
                    raise RuntimeError(f"Telegram odmítl zprávu: {err}")
            time.sleep(3 * (attempt + 1))
        raise RuntimeError(f"Telegram nedostupný: {err}")


def fmt_stats(s: Side) -> str:
    parts = []
    if "W-L-OTL" in s.stats:
        parts.append(s.stats["W-L-OTL"])
    if "SV%" in s.stats:
        sv = s.stats["SV%"]
        parts.append(f"SV% {sv[1:] if sv.startswith('0.') else sv}")
    if "GAA" in s.stats:
        parts.append(f"GAA {s.stats['GAA']}")
    if "SO" in s.stats:
        parts.append(f"SO {s.stats['SO']}")
    return f" ({', '.join(parts)})" if parts else ""


def build_message(kind: str, game: Game, lines: list[tuple[Side, str | None]], url: str) -> str:
    head = "🥅 <b>CONFIRMED</b>" if kind == "new" else "🔄 <b>ZMĚNA</b>"
    out = [f"{head} | {html.escape(game.label)} | {prague_time_label(game.start_utc)}"]
    for side, prev in lines:
        line = f"{html.escape(side.team_abbr)}: <b>{html.escape(side.goalie_name)}</b>{html.escape(fmt_stats(side))}"
        if prev:
            line += f"\n   místo: {html.escape(prev)}"
        if side.source:
            line += f"\n   zdroj: {html.escape(side.source)}"
        out.append(line)
    out.append(f'<a href="{html.escape(url)}">DailyFaceoff – starting goalies</a>')
    return "\n".join(out)


# --------------------------------------------------------------------------- main logic

def warn_once(ds: dict[str, Any], notifier: Notifier, kind: str, text: str) -> None:
    if kind in ds["warnings"]:
        log.warning("varování '%s' už dnes odešlo: %s", kind, text)
        return
    notifier.send(f"⚠️ <b>goalie-watch</b>: {html.escape(text)}")
    ds["warnings"].append(kind)


def run(args: argparse.Namespace) -> int:
    now = datetime.now(timezone.utc)
    game_date = args.date or et_game_date(now).isoformat()
    url = DFO_URL.format(date=game_date)
    log.info("herní den (ET): %s | teď UTC %s", game_date, now.strftime("%H:%M"))

    session = requests.Session()
    session.headers.update({"User-Agent": USER_AGENT, "Accept": "text/html,application/json"})
    notifier = Notifier(session, args.dry_run)

    state = load_state()
    prune_state(state, date.fromisoformat(game_date))
    ds = day_state(state, game_date)
    try:
        return _run_day(args, now, game_date, url, session, notifier, state, ds)
    finally:
        # ukládá se i při pádu Telegramu, aby už odeslané zprávy nešly znovu
        if args.dry_run:
            log.info("dry-run: stav neukládám")
        else:
            save_state(state)


def _run_day(args, now, game_date, url, session, notifier, state, ds) -> int:
    nhl_starts = load_nhl_schedule(session, game_date, args.nhl_file)
    if nhl_starts is not None:
        log.info("NHL API: %d zápasů", len(nhl_starts))
        if not nhl_starts and not args.force:
            log.info("dnes se nehraje, končím bez dotazu na DFO")
            return finish(state, args)
        if nhl_starts and not args.force and not args.source_file:
            first, last = min(nhl_starts), max(nhl_starts)
            if now < first - timedelta(hours=EARLY_SKIP_HOURS):
                log.info("moc brzy (první zápas %s UTC), přeskakuji", first.strftime("%H:%M"))
                return finish(state, args)
            if now > last + timedelta(minutes=LATE_SKIP_MINUTES):
                log.info("všechny zápasy už začaly, přeskakuji")
                return finish(state, args)

    try:
        games, mode = load_dfo(session, game_date, args.source_file)
    except FetchError as e:
        ds["fail_streak"] += 1
        log.error("stažení DFO selhalo (%s, %dx po sobě): %s", e.kind, ds["fail_streak"], e)
        if e.kind == "blocked":
            warn_once(ds, notifier, "blocked",
                      f"DailyFaceoff blokuje požadavky ({e}). Notifikace nefungují. Viz README → blokace.")
        elif ds["fail_streak"] >= FAIL_THRESHOLD:
            warn_once(ds, notifier, "fetch", f"DailyFaceoff {ds['fail_streak']}× po sobě nedostupný: {e}")
        return finish(state, args)
    except ParseError as e:
        log.error("parsování selhalo: %s", e)
        warn_once(ds, notifier, "structure", f"Změna struktury DailyFaceoff, nic nehlídám: {e}")
        return finish(state, args)

    ds["fail_streak"] = 0
    log.info("DFO (%s): %d zápasů", mode, len(games))

    if mode == "html":
        warn_once(ds, notifier, "fallback",
                  "__NEXT_DATA__ na DailyFaceoff zmizel, jedu na HTML fallback. Zkontroluj a uprav parser.")
    expected = len(nhl_starts) if nhl_starts is not None else None
    if not games:
        if expected:
            warn_once(ds, notifier, "structure",
                      f"DailyFaceoff vrací 0 zápasů, NHL API hlásí {expected}. Pravděpodobně změna struktury webu.")
        else:
            log.info("0 zápasů a NHL API nic nehlásí – nejspíš se nehraje")
        return finish(state, args)
    if expected is not None and len(games) < expected:
        warn_once(ds, notifier, "mismatch",
                  f"DailyFaceoff má {len(games)} zápasů, NHL API {expected}. Některé zápasy možná nehlídám.")

    for game in games:
        process_game(game, ds, notifier, url)

    return finish(state, args)


def process_game(game: Game, ds: dict[str, Any], notifier: Notifier, url: str) -> None:
    gstate = ds["notified"].setdefault(game.key, {})
    new_lines: list[tuple[Side, str | None]] = []
    change_lines: list[tuple[Side, str | None]] = []
    for side in (game.away, game.home):
        if not side.confirmed:
            continue
        prev = gstate.get(side.team_slug)
        if prev is None:
            new_lines.append((side, None))
        elif prev["goalie"] != side.goalie_key:
            change_lines.append((side, prev["name"]))
    for kind, lines in (("new", new_lines), ("change", change_lines)):
        if not lines:
            continue
        notifier.send(build_message(kind, game, lines, url))
        # stav zapisujeme až po úspěšném odeslání => radši duplicita než ztráta
        for side, _ in lines:
            gstate[side.team_slug] = {
                "goalie": side.goalie_key,
                "name": side.goalie_name,
                "at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            }
        log.info("odesláno: %s %s", kind, game.label)
    if not gstate:
        del ds["notified"][game.key]


def finish(state: dict[str, Any], args: argparse.Namespace) -> int:
    return 0


def main() -> int:
    p = argparse.ArgumentParser(description="DailyFaceoff starting goalies -> Telegram")
    p.add_argument("--dry-run", action="store_true", help="nic neposílat, neukládat stav")
    p.add_argument("--date", help="herní den YYYY-MM-DD (default: dnešek v America/New_York)")
    p.add_argument("--force", action="store_true", help="ignorovat časové okno a NHL kontrolu 0 zápasů")
    p.add_argument("--source-file", help="lokální HTML místo stahování (testy)")
    p.add_argument("--nhl-file", help="lokální JSON NHL API místo stahování (testy)")
    p.add_argument("-v", "--verbose", action="store_true")
    args = p.parse_args()
    if args.date:
        date.fromisoformat(args.date)  # validace
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s")
    try:
        return run(args)
    except RuntimeError as e:  # Telegram nefunguje => ať workflow spadne a GitHub pošle e-mail
        log.error("%s", e)
        return 1


if __name__ == "__main__":
    sys.exit(main())
