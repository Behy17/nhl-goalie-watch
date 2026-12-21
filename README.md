# nhl-goalie-watch

Hlídá https://www.dailyfaceoff.com/starting-goalies/YYYY-MM-DD a posílá Telegram zprávu,
když brankář přejde do stavu **Confirmed** (a **ZMĚNA**, když se potvrzený brankář vymění).

- Data: `<script id="__NEXT_DATA__">` → `props.pageProps.data[]` (klíče `homeNewsStrengthName` /
  `awayNewsStrengthName` = `"Confirmed"`, `null` = Unconfirmed). Fallback: SSR HTML `<article>`.
- Kontrola počtu zápasů: oficiální `https://api-web.nhle.com/v1/score/YYYY-MM-DD`.
- Stav: `state.json`, commitovaný workflowem. Uchovává 7 dní.

Lokálně:

    pip install -r requirements.txt
    python goalie_watch.py --dry-run --force -v
    python goalie_watch.py --dry-run --force --date 2026-12-20
    python -m unittest -v

Env: `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID`, volitelně `GOALIE_WATCH_UA` (User-Agent).

## Blokace (403 / Cloudflare challenge)
Skript pošle jedno varování za den a dál potichu běží. Řešení v pořadí: snížit frekvenci,
požádat DailyFaceoff o povolení/API, self-hosted runner na domácí IP (stejný workflow,
`runs-on: self-hosted`), nebo levný VPS s cronem.
