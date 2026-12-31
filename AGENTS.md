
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
