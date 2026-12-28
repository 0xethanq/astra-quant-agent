"""Offline V2 direction review, archived-plan A/G/E simulator, runtime guard, and Strategy P harness.

| 模块 | 职责 |
|---|---|
| `evidence.py` | Point-in-time H/B classification, evidence token, and direction pause transitions |
| `repository.py` | Read-only demo trace, ledger, cost records, and 1m/4h candle inputs |
| `report.py` | Replay archived plans and attribute observed closed legs |
| `sim_models.py` | Arm specifications, order/position/trade models, and smart-routing parity helpers |
| `simulator.py` | Point-in-time 1m archived-plan execution simulator for A vs G1/G2/E/G+E arms |
| `metrics.py` | Bootstrap CI, opportunity-cost attribution, trend retention, and robustness report |
| `guard.py` | Persistent SQLite direction pause store, E-switch parity, and runtime pre-trade checks |
| `prompt_experiment.py` | Reversible Strategy P prompt profile builder and offline paired A vs P comparator |
| `__main__.py` | Operator CLI (`review`, `simulate`, `prompt-compare`) for a single demo site |
"""