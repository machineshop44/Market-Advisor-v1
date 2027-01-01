
## Profit audit findings (juno, 2026-12-31) — read before tuning

Full report: Andrew has market-advisor-profit-audit-2026-12-31.md. Core findings from the app's own shadow data:
- Signal has ~zero predictive power: corr(score, 4h return) ≈ 0.03 over 883 ranked crypto picks. MACD/EMA20/RSI on delayed Yahoo bars = buying after the move.
- Crypto round-trip fees 1.8–1.9% exceed mean best-4h-high ~1.1%. Fast crypto cannot win after fees (app's own 2026 study agreed). Prefer stock venue (~0.2% RT) and slower daily-trend strategies.
- Exit geometry mismatched: +3.5–4% to arm trail vs −4% stop on ~1% ranges.
- Tiny tickets ($5) on small accounts make dollar profit near-impossible.
- Rules were tuned on <10-trade anecdotes; no out-of-sample validation of live entry selection. Require shadow/paper evidence (200+ scored proposals, net of fees, vs do-nothing) before promoting any advisor/rule change to live.
- ollama_shadow.py exists, default off: turn on, score vs cloud advisor; LLM advisor is veto/shadow only until it proves edge. An LLM filtering a zero-correlation signal creates no edge.
- Do not add features/tuning until edge is demonstrated in shadow data. Fix order: (1) venue+strategy shift (stocks, daily trend), (2) consolidate capital/ticket size, (3) exit geometry matched to actual ranges, (4) reauth discipline so it actually trades, (5) evidence-gated promotion for all changes.

## Note from Andrew (2026-12-30): portable exes not needed

Portable exe builds are not needed for this project — do not maintain or fix portable packaging. The portable zip that exported live broker tokens in plaintext to Google Drive should be removed entirely.

## Live-data findings (Grok, 2026-12-31, v1.46.19 instance Jul 27–Dec 31)

383 round-trips, $3,686 volume: 42.8% win, -$3.59 gross, -$41.07 fees, -$44.66 net, PF 0.47. Crypto +$14.71 gross / -$38.23 fees (1.92% RT, 93% of fees) / -$23.51 net. Stocks 50.9% win but -$21.15 net: avg loss -$0.54 (-4.38%) > 2x avg win +$0.26 (+2.82%). Capital ~$168 split E*TRADE $88.95 / RH $63.19 / Coinbase $15.77.
- Live runs "growth" posture (<$500 auto-scale): exit targets -20%, trail arms 25% earlier — causes stock win/loss imbalance. 16:00 ET hour: -$15.24 net (29 trades, 27.6% win). 1–4h holds -$23.65; >3d holds only positive bucket (+$1.30).
- Execution failures major: 9,396 journal rows, ~757 fills. 895 E*TRADE ghost sells (positions not held), 356 extended-hours disclosure unsigned, 1,520 RH no-quote AMP loops, 1,270 RH fractional rejections, 485 RH not-enough-shares, 677 Coinbase dust loops, 226 E*TRADE reauth events. Dec: 98.1% decisions SKIP (gates).
- Ollama shadow ON but broken since Dec 29: model set to qwen3:8b/gemma3:12b/qwen3:14b, none installed; 60/60 calls failed. Fix: pull models or revert llama3.1:8b. Archived llama3.1:8b (94 calls): 85% approve, approvals -0.24% avg 4h vs cloud -1.15%; skips -1.58% (n=6). Too small to conclude.
- Cloud advisor fails ~43%: Groq llama-3.3-70b-versatile 404 on free tier (32), empty non-JSON + Gemini 20/day cap (8).
- Security: monitor_allowed_cidrs empty, monitor_controls_enabled true, port 8791 — restrict to LAN/VPN or localhost.
Priority: pause live/paper until shadow shows positive net expectancy; short-term crypto off; consolidate to one stock broker; sign E*TRADE ext-hours disclosure or disable ext hours; block 16:00 entries; stop growth posture shrinking targets; reconcile holdings before closing orders; kill RH retry loops; fix Groq model; add approve-all/approve-nothing baselines; fix Ollama model; lock monitor port.

## Code audit + pen test findings (2026-12-30)

Scope/method: ground-up static review at HEAD (PyQt5 desktop + monitor web server + Android companion + packaging), pattern scans for secrets/injection/exec/TLS-off, and explicit re-verification of the 2026-12-02 audit (`~/workspace/audits/market-advisor-v1-audit.md`: 1 Critical / 7 Important / 6 Minor). No code was run against live brokers and no live service was attacked. No hardcoded secrets found in code. Counts now: **1 Critical / 9 Important / 6 Minor**. Headline: since Dec 2 the monitor auth compare was fixed (constant-time, `Src/monitor.py:445-453`), CSRF/cross-site guards and a safe unpickler were added — but the Critical token-export and both duplicate-order paths are still present essentially unchanged, and `Src/gui.py` has grown to ~27,600 lines / 1.27 MB.

### Critical
1. **[STILL OPEN — Dec 2 #1] Live broker session tokens are exported in plaintext into the portable zip published to Google Drive.** `publish-exe-to-drive.ps1:93-145` (`-IncludeSettings`): copies `settings.json`, journals, TLS material, the live Robinhood session pickle (`~/.tokens/robinhood.pickle`) into `Restore-Tokens\`, and exports E*TRADE OAuth access token + secret from the keyring to plaintext `etrade_keyring.json` (same code in `packaging/export_etrade_keyring.py:11-32`); `packaging/Restore-Sessions.ps1:6-44` restores them on the target PC; README documents the flow and artifacts landing in `G:\My Drive\exe\`. The script does warn "CONTAINS SECRETS," but a warning doesn't change the blast radius: one shared/mis-shared Drive link or lost signed-in laptop = full trading sessions for two brokers, no password/2FA. Fix: remove token/pickle/settings export from the publish flow entirely; sign in fresh on the Plex PC; if settings must travel, encrypt the bundle with a passphrase (age/7z) and never put it in the same Drive folder as the public-ish installer; rotate/revoke existing exported tokens and delete old zips from Drive.

### Important
2. **[STILL OPEN — Dec 2 #2] Robinhood crypto orders retry blindly on an empty response.** `Src/broker.py:1538-1549` (buy) and `:1872-1882` (sell): if `_rh_crypto_market_order` returns `None`, sleep 0.45s and place the same market order again, with a fresh `ref_id` each attempt (`broker.py:1023-1068`). `None` can mean "timed out after Robinhood accepted it" — the retry then doubles the trade. Fix: before any retry, check recent/open crypto orders for a match; if the check fails, return "order state unknown" instead of re-firing; reuse one `ref_id` across attempts.
3. **[STILL OPEN — Dec 2 #3] Extended-hours fractional-buy fallback can double-buy.** `Src/broker.py:1577-1640`: if the fractional attempt raises or returns no id during extended hours, code falls through to a whole-share limit order. If the fractional order was actually accepted before the error, both orders work. Regular hours correctly fail closed; extended hours must too (or check for a just-placed order first).
4. **[STILL OPEN — Dec 2 #4] Coinbase live-trading kill switch defaults ON.** `Src/broker.py:2361` (`live_trading_enabled = True`), `:2376` (`credentials.get("live_trading_enabled", True)`), and `Src/gui.py:14992,15052` (`settings.get("coinbase_live_trading", True)`) — while E*TRADE correctly defaults False (`Src/etrade_broker.py:370,429`). A missing/reset/corrupt settings key silently enables live Coinbase orders. Fix: every default False; explicit opt-in only; add a test.
5. **[STILL OPEN — Dec 2 #5] Dependencies unpinned.** `requirements.txt` (11 packages incl. `robin_stocks`, `coinbase-advanced-py`, `keyring`, `cryptography`) has no version pins; `requirements-mcp.txt` only `mcp>=1.2.0`. A fresh install can pull a breaking/compromised release into an app that holds broker credentials. Fix: pin exact versions from the known-good environment, add hashes if practical, and a scheduled `pip-audit`.
6. **[STILL OPEN — Dec 2 #6] `tzdata` still missing.** `ZoneInfo("America/New_York")` is constructed across `Src/pdt_guard.py`, `auto_cycle.py`, `scoring.py`, `gui.py`, etc., but `tzdata` is not in `requirements.txt`; on a clean Windows Python this raises `ZoneInfoNotFoundError` in market-session/PDT logic. Fix: add `tzdata; sys_platform == 'win32'` and make fallbacks loud, not silent-UTC.
7. **[STILL OPEN, WORSE — Dec 2 #7] `Src/gui.py` is ~27,600 lines / 1.27 MB** and holds auto-cycle execution, order routing, and settings; `Src/scoring.py` adds ~5,600 lines. The highest-risk logic remains the least reviewable/testable. Fix: continue extracting execution/routing into modules (pure moves, tests green), and set a size budget that fails CI when gui.py grows.
8. **[STILL OPEN — Dec 2 #8] Working-orders ledger can silently forget live orders.** `Src/working_orders.py:54-68` writes `working_orders.json` non-atomically over the live file; `:44-45` resets to empty on any parse error; `expire_stale` drops entries after 8h even if a GTC order still works at the broker. A crash mid-write weakens duplicate-buy/BP-reserve checks right after restart. Fix: temp-file + `os.replace`, quarantine corrupt files with a warning, reconcile against broker open orders on startup.
9. **[NEW] Android companion stores the monitor password in plaintext and allows cleartext.** `android/.../Prefs.kt` saves URL/username/password/fingerprint in plain `SharedPreferences`; `AndroidManifest.xml` sets `usesCleartextTraffic="true"` (backup is correctly disabled). A rooted/backup-extracted phone or a downgrade to an `http://` URL exposes credentials that can arm/disarm brokers and approve advisor trades. Fix: EncryptedSharedPreferences/Android Keystore, `usesCleartextTraffic="false"` with a narrow network-security config for the pinned self-signed cert, and refuse non-HTTPS base URLs in `Prefs.normalize`.
10. **[NEW] Public repo + port-forward guidance vs. "keep this repo private."** README's Safety section says keep the repo private, but the repo is public and the README walks through router port-forwarding the monitor (which can approve trades/arm brokers when Companion Controls are on) to a public IP/DDNS. Self-signed TLS + password + lockout help, but this is internet-facing remote control of a trading app. Fix: make the repo private or scrub operational detail, and change the away-from-home guidance to Tailscale/WireGuard only (the monitor already hints at this); if port-forwarding stays documented, require the IP allowlist by default.

### Minor
11. **[STILL OPEN — Dec 2 #9] Swallowed exceptions at scale:** ~105 `except Exception` in `broker.py`, ~57 in `scoring.py`, ~597 in `gui.py`, many bare `pass`. In order-confirm/balance paths this makes a dead session look like a slow fill. Fix: log at warning with ticker/order context in money paths; leave cleanup best-effort.
12. **[STILL OPEN — Dec 2 #11] Companion setup QR contains the monitor password** (`Src/companion_qr.py` payload `ma-companion://v1?...&pass=...`). Anyone photographing the screen owns the monitor login. Fix: warn + confirm before display, render on demand only, consider a one-time pairing code instead of the reusable password.
13. **[STILL OPEN — Dec 2 #12] Coinbase `client_order_id` is a millisecond timestamp** (`Src/broker.py:2913,3055,3229,3249`). Retries reuse it correctly, but desktop + portable installs can collide in the same millisecond. Fix: `uuid4().hex` like E*TRADE.
14. **[PARTIALLY FIXED — Dec 2 #13] Robinhood pickle at rest** (`~/.tokens/robinhood.pickle`) is still an unencrypted bearer session any process under the Windows account can copy — but credit where due: `load_session_pickle_safe`/`quarantine_unsafe_session_file` (`Src/broker.py:604-660`) now refuse non-plain-data pickles, closing the code-execution-on-load hole. Remaining fix is OS-level: restrictive ACL on `~/.tokens`, and treat the file like a password in docs/backups.
15. **[STILL OPEN — Dec 2 #14] Dead code in credentials** (`Src/credentials.py:208-210`: `api_key if ok else api_key`, `if ok: pass`). Harmless, but it undermines trust in surrounding secret-handling logic. Fix: simplify and add a test that the on-disk settings file never contains the key when keyring storage succeeds.
16. **[NEW] Release signing is optional/off by default.** `packaging/sign-authenticode.ps1` skips silently without `MA_SIGN_PFX_PATH`; SHA256 files are published alongside the artifacts in the same Drive folder, so they detect corruption, not tampering by whoever controls the folder. Fix: sign by default in the publish path (fail if cert missing), and publish hashes through a second channel (GitHub release) — especially while finding 1 keeps secrets in the same folder.

Fixed since Dec 2 (verified, keep): constant-time monitor credential compare (was #10); cross-site/CSRF guard on control POSTs (`Src/monitor.py:1167-1190`); safe unpickler (above); E*TRADE no-retry-on-unknown order placement remains the model the Robinhood paths should copy.

### UI review — grade C+ (code-only; not rendered — desktop PyQt + monitor HTML + Android layouts reviewed from source)
Strengths: HALT prominence, reauth/DD banners, risk-posture as the primary control, tooltips/accessible names are used (~165 in gui.py), companion mirrors desktop state. Problems are scale problems: (1) Settings is a sprawl (the example settings file alone has ~130 keys) — group into "must set / risk / advanced," search, and show effective values with provenance (default vs. set) so the Coinbase-default class of bug is visible; (2) 242 inline `setStyleSheet` calls + 93 `QMessageBox` in gui.py = inconsistent dialogs and modal fatigue — centralize theme, use non-modal toasts for routine events, reserve modals for money decisions; (3) Android layouts have zero `contentDescription`s — screen-reader and touch-target pass needed, especially arm/disarm/HALT; (4) monitor web UI is inline HTML/JS in `monitor.py` — extract it so it can be linted/tested and get proper empty/error/loading states; (5) every destructive/money action should show broker, symbol, size, and session in the confirm itself (not just in a log line after).

### Keep or abandon? — **Keep-but-narrow**
What it does: multi-broker (Robinhood + Coinbase + E*TRADE) quantitative auto-trading with AI advisor approval, risk rails, PDT/loss guards, web monitor, and Android companion. Alternatives are real but none is a drop-in: **Composer** (no-code strategies, but its own brokerage account), **QuantConnect** (~$60-84/mo live, no Robinhood), **Alpaca** (API broker — you'd still write/maintain the bot), **TradersPost** ($49+/mo webhook router, no advisor/risk logic), Robinhood's own agentic/MCP trading (dedicated walled account, human approval, Robinhood only). Migrating means abandoning two of three brokers, the advisor-approval flow, and years of encoded risk rails — a rewrite, not a switch. Verdict: keep, but narrow hard: freeze new features/brokers until Critical + Important 2-4 are fixed, consider retiring the least-used broker path, and treat gui.py extraction as the enabling work. If the goal ever becomes "just automate one strategy at one broker," Composer/Alpaca would then win on maintenance.

## Ollama shadow model fix (juno, 2026-12-31)

- DONE (code, not installed): shipped default `ollama_shadow_model` changed from `qwen3:8b, gemma3:12b, qwen3:14b` (not installed on Plex PC; 60/60 "model not found") to `llama3.1:8b, qwen3.5:4b` in `Src/gui.py`, `Src/ollama_shadow.py` DEFAULT_MODELS, and `Src/settings.example.json`. The 1.46.18 migration no longer rewrites to the bad list, and an untouched bad-list setting is migrated to the installed pair; user-chosen lists are left alone.
- DONE: shadow worker checks Ollama `/api/tags` once per batch (`installed_models()`); configured-but-not-installed models are skipped with an error row naming what Ollama actually has, instead of failing every call. Unreachable Ollama falls back to previous behavior. Multi-model keep_alive already 2m.
- STILL NEEDS WORK — Restart Market Advisor (no open trades) to pick up Andrew's local settings change; rebuild/reinstall to pick up this code fix. Shadow remains veto-only evidence gathering; 27b excluded for RAM (17 GB vs ~18 GB free with Plex).

## New build needed (2026-12-31)

- STILL NEEDS WORK — The 2026-12-31 safe-fix/second-pass changes are on the default branch only; nothing was installed or released. A new build/install (or update from the default branch, for non-packaged apps) is needed before these fixes take effect on Andrew's devices. Verify on-device after installing.

## Jan 1, 2027 (side projects)

### Done (code on `master`, commit `0b5a3f8`) — rebuild/reinstall needed to take effect
All four safe fixes below are committed on `master` only; nothing on the PC or installed app was touched or rebuilt. A new build/install is required before these take effect.

1. **Robinhood crypto double-order bug fixed (`Src/broker.py`, AGENTS.md Dec 30 #2):**
   - Added `_rh_find_crypto_order_by_ref_id` and `_rh_submit_crypto_market_order_safe` (modeling Freqtrade/Hummingbot idempotent order submission and E*TRADE's fail-closed pattern).
   - Both `place_buy_order` and `place_sell_order` now generate one client `ref_id` and reuse it across attempts.
   - If the first request returns `None` (e.g. HTTP timeout after Robinhood accepted the order), the app sleeps 0.45s and reconciles recent/open crypto orders by `ref_id` before any retry. If a match is found, it adopts that order ID without re-firing. If the lookup fails, or if the single retry also returns `None` with no match, it logs a loud `WARNING` and returns `"Fail: Order state unknown ..."` instead of blindly placing a duplicate order.
2. **Dependencies pinned (`requirements.txt`, `requirements-mcp.txt`, Dec 30 #5):**
   - No prior lockfile or PyInstaller build version list existed in the repo, so all 12 runtime packages in `requirements.txt` and `mcp` in `requirements-mcp.txt` (`mcp==1.30.0`, latest non-breaking 1.x release) were pinned to the latest non-breaking PyPI releases as of 2027-01-01.
   - Audited all 14 pinned versions against OSV.dev PyPI advisories: 13/14 have 0 known vulnerabilities; `Pillow==13.0.0` is the latest release (1 unpatched upstream advisory `GHSA-rr9w-vmjp-9cg9`, far safer than 12.x).
   - No GitHub Actions CI (`.github/workflows`) exists in this repo yet, so no CI `pip-audit` step was added; add `pip-audit -r requirements.txt -r requirements-mcp.txt` when CI is set up.
3. **Windows `tzdata` + loud timezone fallback logging (`requirements.txt`, `Src/pdt_guard.py`, `Src/profit_lock.py`, `Src/etrade_client.py`, `Src/etrade_broker.py`, `Src/market_calendar.py`, `Src/scoring.py`, `Src/auto_cycle.py`, Dec 30 #6):**
   - Added `tzdata==2026.6; sys_platform == 'win32'` to `requirements.txt`.
   - Replaced silent UTC / local-clock / silent-skip fallbacks when `ZoneInfo("America/New_York")` fails with loud `WARNING` logs naming the module and `(install tzdata)`.
4. **Money-path warning logging (`Src/broker.py`, Dec 30 #11):**
   - Replaced bare/silent `except Exception: pass` and silent error returns in Robinhood and Coinbase `confirm_order`, `dust_balance`, `_rh_equity_qty_pair`, `_live_sellable_qty`, `_order_filled_value`, `close_position` fallback, and holdings mark-price paths with `_log.warning(...)` including broker, ticker, and order ID context. Control flow and return values are unchanged.
5. **Tests (`tests/test_14620_safe_fixes.py`):**
   - Added 11 unit tests covering all four fixes. Verified `131 passed, 2 skipped, 0 failed` across broker, auto-cycle, scoring, audit, and pentest suites (3 PyQt5 GUI test files require PyQt5 in the test environment).

### Local installed-app note (Jan 1, 2027)
- The installed app's local `settings.json` now has `"ollama_shadow_model": "llama3.1:8b, qwen3.5:4b"`, confirmed after the 4:14 PM ET restart on Jan 1, 2027.

### Settings switch reference (verified from code — no code changes made)
| Setting | What it actually does in code | Effect on ALREADY-HELD positions |
|---|---|---|
| `coinbase_live_trading: false` | Blocks **all** Coinbase orders via `_orders_allowed()` (`Src/broker.py:2391`) — buys, sells, stops, and dust cleanup. | **STRANDS THEM.** App cannot sell or place/manage stops on open Coinbase coins while `false`. |
| `etrade_live_trading: false` | When `etrade_environment == "live"`, blocks **all** E*TRADE orders via `_orders_allowed()` (`Src/etrade_broker.py:713`) — buys, sells, stops, and dust cleanup. | **STRANDS THEM.** App cannot sell or manage stops on open E*TRADE stocks while `false`. |
| `paper_mode: true` | Switches the entire app to a virtual sandbox (`sandbox_cash` / `sandbox_holdings`, `Src/gui.py:2871-2960`). Live brokers are not traded at all. | **STRANDS THEM.** Live broker positions are ignored; close or manage them manually at the broker first. |
| Disarming a broker (Auto-Trade OFF) with `manage_exits_when_disarmed: true` | Stops all new buys on that broker while keeping the exit/stop loop active (`Src/gui.py:15319-15330`). | **SAFE — STILL MANAGED.** Existing positions keep their stops and exit rules. |
| `allocation_pct_crypto` | Sets target % of equity per crypto trade. **Gotcha:** the Settings UI spinbox enforces a `0.5%` minimum (`Src/gui.py:12775`), so saving Settings in the UI resets `0` back to `0.5`. | Does not affect exits/stops, but **not reliable** as a crypto kill switch. |
| Robinhood crypto toggle | **Does not exist** as a dedicated key. **Gotcha:** `max_crypto_cluster_positions: 0` means **UNLIMITED (cap OFF)** (`Src/scoring.py:3240`), NOT zero crypto! | Use `crypto_overnight_block` below instead to block new crypto entries cleanly on both Robinhood and Coinbase. |
| `crypto_overnight_block: true` + `crypto_overnight_block_hours: "0-24"` | Blocks **all new crypto buys** 24/7 on **both Robinhood and Coinbase** (`Src/scoring.py:1051-1065`). | **SAFE — STILL MANAGED.** Only gates new buys; existing crypto positions still get exits and stops. |
| Extended-hours toggle | **Does not exist** in `settings.json`. `supports_extended_hours = True` is hardcoded on Robinhood and E*TRADE (E*TRADE only auto-defers after error 30 unsigned disclosure). | Requires a future code change (or signing E*TRADE's extended-hours disclosure). |
| 16:00 ET entry block | **Does not exist** as a 16:00–17:00 ET block. Closest key is `et_no_entry_before_flatten_min` (default `60`), which only blocks E*TRADE entries in the last 60m before the 15:50 ET flatten (14:50–16:00 ET). | Blocking 16:00 ET after-hours entries requires a future code change. |
| `risk_posture: "balanced"` + `auto_scale_growth: false` | Stops the app from auto-forcing `"growth"` mode on accounts under $500 (`Src/scoring.py:471-509`). Restores normal profit targets (`exit_roi_scale: 1.0` instead of `0.80`) and trailing-stop arming (`ttp_arm_scale: 1.0` instead of `0.75`). | **SAFE — STILL MANAGED.** Applies cleanly to open positions and stops cutting stock winners short. |

### Ready-to-apply settings (needs Andrew's OK; apply only while the app is closed)

**(a) Turn short-term crypto OFF (keeps existing crypto exits/stops working — nothing stranded):**
In `settings.json` (while Market Advisor is fully closed):
- `"crypto_overnight_block": true`
- `"crypto_overnight_block_hours": "0-24"`
- *(Optional, recommended alongside this to fix stock win/loss asymmetry):* `"auto_scale_growth": false`, `"risk_posture": "balanced"`
- *(Only set `"coinbase_live_trading": false` AFTER Coinbase holds zero open positions.)*
- **How to undo:** Set `"crypto_overnight_block_hours": "0-6"` (and if changed, `"auto_scale_growth": true`).

**(b) Switch to Paper Mode / Pause Live Trading:**
- **If ANY live positions are currently open:** Do **not** set `paper_mode: true` yet (it would strand them). Instead keep `"paper_mode": false`, ensure `"manage_exits_when_disarmed": true`, and leave Auto-Trade **disarmed** on every broker so existing positions exit safely while zero new buys fire.
- **Once all live positions are flat (0 open holdings):** Set `"paper_mode": true` in `settings.json` while closed.
- **How to undo:** Set `"paper_mode": false` while closed (or re-arm Auto-Trade in the app).

### Stocks-first daily-trend strategy research plan (plan only — no code changes)
1. **What comparable bots do (Freqtrade, QuantConnect, Alpaca daily-trend templates):**
   - Trade **liquid US equities/ETFs only** on **daily bars** (where round-trip friction is ~0.05–0.20%, vs ~1.9% on fast crypto).
   - Use slow trend-following entries (e.g., price above 50/200-day SMA or 20-day Donchian breakout with volume/regime confirmation) rather than delayed intraday MACD/RSI chasing.
   - Size stops and trailing exits to actual daily volatility (e.g., 1.5–2.0× daily ATR stop, let winners run past 2–3R instead of shrinking targets on small accounts).
   - Trade regular market hours only (skip 16:00 ET / thin extended-hours whipsaws) and consolidate capital at **one stock broker** so ticket sizes clear minimums cleanly.
2. **Evidence-gated shadow validation before any live dollars:**
   - Implement as a **shadow-only** scorer/logger first (zero live order routing changes).
   - Collect **200+ scored proposals** out-of-sample (walk-forward / paper-shadow) across multiple market weeks.
   - Score every proposal **net of realistic fees and slippage** against two baselines: **do-nothing (0%)** and **approve-all** (plus Ollama shadow veto comparison).
   - **Promotion gate:** Only consider moving to live if shadow data shows positive net expectancy, profit factor > 1.2, and statistically meaningful lift over do-nothing across 200+ proposals.

### Still needs doing
- **Rebuild & reinstall** Market Advisor from `master` so the Dec 31 Ollama fix and Jan 1 safe fixes (`0b5a3f8`) take effect on the PC.
- **Andrew's call on local settings** above (short-term crypto off, stop growth auto-scale, pause live / paper mode).
- **Remaining code-audit items (not yet fixed):**
  - Dec 30 #3: Extended-hours fractional-buy fallback fail-closed (`Src/broker.py:1577-1640`).
  - Dec 30 #4: Coinbase `live_trading_enabled` default `False` instead of `True` (`Src/broker.py:2361,2376`, `Src/gui.py:14992,15052`).
  - Dec 30 #8: `Src/working_orders.py` atomic temp-file + `os.replace` + broker open-order reconciliation.
  - Dec 30 #9 & #12: Android companion Keystore/HTTPS hardening & companion QR password exposure.
  - Dec 31 live-data items: E*TRADE holdings reconciliation before sells (ghost sells), explicit extended-hours toggle + 16:00 ET entry block, Groq model fix, `monitor_allowed_cidrs` LAN/localhost restriction, and `gui.py` modular extraction.

## Jan 1, 2027 (entry-safety switches + 0b5a3f8 review) — rebuild/reinstall needed

Context unchanged: profit audit signal ~zero, fees > move, 16:00 ET hour -$15.24,
356 E*TRADE extended-hours disclosure-unsigned errors. Recommendation stands:
pause live until shadow proves edge. Nothing below changes strategy, scoring,
or any live default.

### Verified: commit `0b5a3f8` on `master`
Exists as claimed (RH crypto idempotent orders, exact dep pins + win32 tzdata,
loud tz-fallback warnings, money-path warning logging, 11 tests in
`tests/test_14620_safe_fixes.py`); `ded45eb` on top is AGENTS.md-only.
Review findings fixed in this pass (below): reconciliation only scanned the
first 50 orders, a ref_id match without an id fell through to retry, a raised
exception from the order call bypassed reconciliation entirely, a single
0.45s order-list check could miss a just-accepted order, and warning logs
printed raw exception text (broker SDK exceptions can echo auth material).

### Done (code on `master` only; PC/installed app untouched)
1. **Two OFF-by-default entry-safety switches** (`Src/entry_safety.py`, wired
   into `place_buy_order` on Robinhood, Coinbase, and E*TRADE -- entry path
   only; sells/exits/stops/dust cleanup never consult them, so held positions
   stay managed). Both off = behavior exactly as before (no clock read).
   - `"block_extended_hours_entries": true` -- no NEW equity entries in
     EXTENDED (07:00-09:30 / 16:00-20:00 ET) or OVERNIGHT (20:00-07:00 ET).
     Crypto exempt (no extended session; use `crypto_overnight_block`).
     This is the alternative to signing E*TRADE's extended-hours disclosure.
   - `"block_new_entries_after_1600_et": true` -- no NEW entries (equity or
     crypto) at/after 16:00 ET; pre-market unaffected by this switch alone.
   - How to enable: add either key to `settings.json` while the app is fully
     closed (GUI save preserves unknown keys; there is no Settings-UI toggle
     yet -- gui.py wiring is still needs-doing). Brokers read only these two
     booleans from `settings.json` (mtime-cached); missing/corrupt file = off.
     If a switch is ON but the ET clock/session cannot be determined, entries
     block loudly instead of trading through (install tzdata).
   - Known limits: paper mode does not consult the switches (paper buys never
     reach `place_buy_order`); dust top-up buys (`dust_order`) are not gated.
2. **RH crypto reconciliation hardening** (`Src/broker.py`): scan the whole
   returned order list (was first 50); ref_id match without id = order state
   unknown, no retry; exceptions from the order call reconcile by ref_id and
   never retry; poll the order list up to 3x before concluding "not placed"
   and using the single same-ref_id retry.
3. **Dec 30 audit #3 fixed**: extended-hours fractional buy now falls through
   to the whole-share limit only on a definitive rejection dict. `None` /
   non-dict / exception = "Fail: Order state unknown", no second order.
   Tradeoff: a pre-submit exception (quote/instrument lookup) also fails
   closed that cycle instead of trying the whole-share limit.
4. **Log redaction** (`_safe_exc` in `Src/broker.py`): money-path warning logs
   redact Authorization/Bearer/api-key/token/password-shaped substrings and
   cap length; ticker/order_id/ref_id stay visible for reconciliation.
5. **Tests** (`tests/test_14621_entry_safety.py`): switch defaults/semantics,
   settings loader (only the two keys extracted, contents never logged),
   buy-path-only wiring, reconciliation hardening, fractional fail-closed,
   redaction. NOT run in the Jan 1 pass that wrote them (static AST syntax
   check only) -- run `pytest tests/test_14621_entry_safety.py
   tests/test_14620_safe_fixes.py` on the PC / in CI before relying on them.

### Still needs doing
- **Rebuild & reinstall** from `master`, restart with no open trades, run the
  new tests, then Andrew's call: flip either/both switches on in
  `settings.json` (suggested with the pause-live recommendation:
  `block_extended_hours_entries` + `block_new_entries_after_1600_et`), sign
  or skip E*TRADE extended-hours disclosure accordingly.
- Settings-UI toggles for the two switches in `Src/gui.py` (defaults false),
  and paper-mode mirroring if shadow/paper evidence should reflect them.
- Remaining audit items unchanged: Dec 30 #4 Coinbase live default, #8
  working-orders atomicity, #9/#12 Android/QR, monitor CIDR restriction,
  E*TRADE ghost-sell reconciliation, Groq model, gui.py extraction.
