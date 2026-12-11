1. Subscribe to Dhan's Data API on the client ID the dashboard uses
   (Dhan web → DhanHQ APIs → Data APIs; ₹499 + tax a month, renews every 30
   days from your Dhan balance).
2. Upload this folder's contents to the `equity-dashboard` GitHub repo
   (uploading never deletes old files — none need deleting this time).
3. Render already has the service, the 1 GB disk at /var/data and the env
   vars (DB_PATH, DHAN_CLIENT_ID, DHAN_PIN, DHAN_TOTP_SECRET, ADMIN_PASSWORD).
   No new variables. Deploy OUTSIDE market hours.
4. First boot: maps the symbols, starts the live feed, backfills ~330
   sessions of daily bars (several minutes), then the first freeze = go-live.
   Diagnostics → "Unmapped symbols" must be empty; prune the Universe page to
   the real NIFTY 100 membership.
5. Next session: fresh entries at 09:15, hourly checks all day. Diagnostics
   shows the feed, the hourly bars and the daily-freeze state.


## Kite (Zerodha) as the market-data provider

The dashboard can take its data — daily bars, the official 09:15 opens, the
live feed for Strategy 1's hourly bars, and LTP marks — from Kite instead of
Dhan. **Strategy rules, timings and the three books do not change with the
provider.** One env var picks it: `DATA_PROVIDER=dhan` (default) or `kite`.

Check whether this Render service was created as a Blueprint. If it was not,
Render does not apply `render.yaml`, so add the variables by hand under
Environment. `DATA_PROVIDER` is `sync: false` in `render.yaml` so a Blueprint
sync can never silently reset your choice; unset means `dhan`.

| Variable | Value |
|---|---|
| `KITE_API_KEY` | developers.kite.trade → your app |
| `KITE_API_SECRET` | same page |
| `KITE_USER_ID` | Zerodha client id |
| `KITE_PASSWORD` | Zerodha login password |
| `KITE_TOTP_SECRET` | Kite → Password & Security → External TOTP → "Can't scan? Copy key" |
| `DATA_PROVIDER` | leave `dhan` until the parity check passes, then `kite` |

Together the user id, password and TOTP seed are full account access, exactly
like the Dhan PIN + TOTP seed. They live only in Render's environment.

**Daily token.** Kite tokens die at 06:00 IST (SEBI). The dashboard logs in by
itself from 06:35 IST (`KITE_LOGIN_AFTER`), at most twice a day
(`KITE_MAX_AUTO_ATTEMPTS` — Zerodha locks an account after three failed 2FA
attempts; the count is saved in the database so restarts cannot reset it), and again after Kite rejects a token. The token is cached at
`/var/data/kite_token.json`, so a restart does not log in again. If the
automated login fails: Diagnostics → Kite card → "Kite login page", log in,
copy the `request_token` from the address bar it lands on, paste it in.

**Completed bars only.** Kite's day candle for today exists while the market
is open; the dashboard drops it, so day T's bar appears at 00:00 IST on T+1 —
the same T-1 behaviour Dhan's daily API has. The overnight freeze runs on the
settled bar with the token issued that morning.

**Ids.** Kite instrument tokens come from the day's instruments dump and are
held in memory. The stored Dhan security ids are never overwritten, so
switching back is the one env var.

### Cutover

1. Deploy with `DATA_PROVIDER=dhan` and the five `KITE_*` variables set.
2. Diagnostics → Kite card: session shows "valid" (or press "Run Kite login now").
3. Press "Run parity check" (~4 minutes, ~600 series at Kite's 3 requests/s).
   It compares Kite's daily bars with the stored ones for the last 120 sessions
   (wide enough to catch splits/bonuses, which answer the volume question),
   for every S1/S2/S3 stock, NIFTY 50 and the 9 S2/S3 indices. Full result:
   `/api/kite/parity`.
4. Flip only when prices match, and the volume ratio is understood (Dhan's daily
   volume is NOT split-adjusted and the app scales `volume_adj` itself on a
   corporate action; if Kite's volume is already adjusted, a split inside the
   window shows a ratio away from 1).
5. Set `DATA_PROVIDER=kite`, redeploy, confirm `/api/health` shows
   `"provider": "kite"` and the next freeze and 09:15 fills run clean.
6. Back out: `DATA_PROVIDER=dhan`, redeploy.
