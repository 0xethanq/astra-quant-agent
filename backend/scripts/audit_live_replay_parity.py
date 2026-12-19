#!/usr/bin/env python3
"""Daily Live-vs-Replay Parity Audit CLI (v9.4 E3)."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
for _p in (str(ROOT), str(ROOT / "scripts")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from astra_backend.parity_audit import default_parity_audit_path, run_parity_audit


def _notify_drift_if_needed(report: dict) -> bool:
    alerts = list(report.get("drift_alerts") or [])
    if not alerts:
        return False
    try:
        from astra_gateway.publisher import publish

        title = f"【实盘↔回测一致性漂移告警】触发 {len(alerts)} 项异常"
        lines = [
            f"核查周期数：{report.get('checked_cycles', 0)}（近 {report.get('lookback_hours', 24)}h）",
            f"意图一致率：{report.get('intent_match_rate_pct', 100.0)}%",
            f"价格几何偏差中位数：{report.get('geometry_drift_bps_median', 0.0)} bps",
            f"滑点偏差中位数：{report.get('slippage_drift_bps_median', 0.0)} bps",
            "告警明细：",
            *[f"- {msg}" for msg in alerts],
        ]
        publish(
            "parity.drift_alert",
            title,
            "\n".join(lines),
            payload={
                "checked_cycles": report.get("checked_cycles"),
                "intent_match_rate_pct": report.get("intent_match_rate_pct"),
                "geometry_drift_bps_median": report.get("geometry_drift_bps_median"),
                "slippage_drift_bps_median": report.get("slippage_drift_bps_median"),
                "drift_alerts": alerts,
            },
            priority=80,
        )
        return True
    except Exception:
        return False


def main() -> int:
    parser = argparse.ArgumentParser(description="Run AstraQuant live-vs-replay parity audit")
    parser.add_argument("--hours", type=float, default=24.0, help="Lookback window in hours (default 24)")
    parser.add_argument("--max-cycles", type=int, default=120, help="Max cycles to audit")
    parser.add_argument("--venue", default=None, help="Optional venue filter")
    parser.add_argument("--environment", default=None, help="Optional environment filter (live/demo)")
    parser.add_argument("--output", type=Path, default=None, help="Output JSON path")
    parser.add_argument("--no-notify", action="store_true", help="Disable gateway notification on drift alerts")
    args = parser.parse_args()

    out_path = args.output or default_parity_audit_path()
    report = run_parity_audit(
        lookback_hours=args.hours,
        max_cycles=args.max_cycles,
        venue=args.venue,
        environment=args.environment,
        output_path=out_path,
    )
    from astra_backend.logging_setup import get_stdout_logger

    if not args.no_notify:
        report["notified"] = _notify_drift_if_needed(report)
    get_stdout_logger(__name__).info("%s", json.dumps(report, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
