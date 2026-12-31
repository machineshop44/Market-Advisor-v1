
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
