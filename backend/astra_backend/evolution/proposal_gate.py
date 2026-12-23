"""Statistical promotion gate and append-only versioned proposal queue."""
from __future__ import annotations

from datetime import datetime, timezone
import json
import logging
import os
from pathlib import Path
import random
import tempfile
from typing import Any, Dict, List, Mapping, Optional, Sequence

from astra_backend.file_locks import file_lock
from astra_backend.trading_settings import config_path

_logger = logging.getLogger(__name__)
ROOT = Path(__file__).resolve().parents[2]


def proposal_queue_path(root: Optional[Path] = None) -> Path:
    return config_path(root or ROOT, use_data_dir=(root is None)).with_name("evolution_proposals_queue.json")


def evaluate_proposal_gate(
    r_samples: Sequence[float],
    *,
    min_samples: int = 15,
    max_drawdown_r: float = 4.0,
    bootstrap_rounds: int = 400,
    seed: int = 42,
) -> Dict[str, Any]:
    """Gate an evolution proposal by sample size, max drawdown in R, and 95% bootstrap CI."""
    clean = [float(x) for x in r_samples if isinstance(x, (int, float)) and not isinstance(x, bool) and x == x]
    n = len(clean)
    blockers: List[str] = []
    if n < max(1, int(min_samples)):
        blockers.append(f"insufficient_samples:{n}<{min_samples}")

    equity = 0.0
    peak = 0.0
    max_dd = 0.0
    for r in clean:
        equity += r
        peak = max(peak, equity)
        max_dd = max(max_dd, peak - equity)
    if max_dd > float(max_drawdown_r):
        blockers.append(f"max_drawdown_exceeded:{max_dd:.2f}R>{max_drawdown_r:.2f}R")

    mean_r = (sum(clean) / n) if n else 0.0
    ci_low = 0.0
    ci_high = 0.0
    if n >= 2:
        rng = random.Random(seed)
        rounds = max(50, int(bootstrap_rounds))
        means = sorted(sum(rng.choice(clean) for _ in range(n)) / n for _ in range(rounds))
        ci_low = means[int(0.025 * rounds)]
        ci_high = means[min(rounds - 1, int(0.975 * rounds))]
        if ci_low <= 0.0:
            blockers.append(f"bootstrap_ci_low_non_positive:{ci_low:.4f}R")
    else:
        blockers.append("bootstrap_ci_unavailable")

    return {
        "approved": len(blockers) == 0,
        "sample_count": n,
        "mean_r": round(mean_r, 4),
        "max_drawdown_r": round(max_dd, 4),
        "bootstrap_ci_95": [round(ci_low, 4), round(ci_high, 4)],
        "blockers": blockers,
    }


def _atomic_write_json_fsync(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".evo_queue_", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False, indent=2)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, str(path))
    finally:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)


def load_proposal_queue(
    *,
    queue_path: Optional[Path] = None,
    root: Optional[Path] = None,
) -> Dict[str, Any]:
    path = Path(queue_path) if queue_path is not None else proposal_queue_path(root)
    if not path.exists():
        return {"schema_version": 2, "proposals": []}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(raw, list):
            return {"schema_version": 2, "proposals": [x for x in raw if isinstance(x, dict)]}
        if isinstance(raw, dict):
            items = raw.get("proposals")
            return {
                "schema_version": int(raw.get("schema_version") or 2),
                "proposals": [x for x in items if isinstance(x, dict)] if isinstance(items, list) else [],
            }
    except Exception as exc:
        _logger.warning("Failed to read evolution proposal queue %s: %s", path, exc)
    return {"schema_version": 2, "proposals": []}


def append_versioned_proposal(
    proposal: Mapping[str, Any],
    *,
    r_samples: Optional[Sequence[float]] = None,
    min_samples: int = 15,
    max_drawdown_r: float = 4.0,
    queue_path: Optional[Path] = None,
    root: Optional[Path] = None,
) -> Dict[str, Any]:
    """Append an immutable versioned proposal entry (never overwrites prior versions)."""
    path = Path(queue_path) if queue_path is not None else proposal_queue_path(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    proposal_key = str(proposal.get("proposal_key") or proposal.get("id") or "default").strip()
    gate = (
        evaluate_proposal_gate(r_samples, min_samples=min_samples, max_drawdown_r=max_drawdown_r)
        if r_samples is not None
        else None
    )

    with file_lock(path):
        data = load_proposal_queue(queue_path=path)
        items = list(data["proposals"])
        prior_versions = [
            int(p.get("version") or 0)
            for p in items
            if str(p.get("proposal_key") or "") == proposal_key
        ]
        next_version = (max(prior_versions) + 1) if prior_versions else 1
        entry = {
            **dict(proposal),
            "proposal_key": proposal_key,
            "version": next_version,
            "status": (
                "ready_for_promotion"
                if (gate is not None and gate["approved"])
                else ("gated_blocked" if gate is not None else str(proposal.get("status") or "queued"))
            ),
            "gate": gate,
            "appended_at": datetime.now(timezone.utc).isoformat(),
        }
        items.append(entry)
        _atomic_write_json_fsync(path, {"schema_version": 2, "proposals": items[-500:]})
    return entry


def update_proposal_status(
    proposal_key: str,
    *,
    version: Optional[int] = None,
    status: str,
    draft_version_id: Optional[str] = None,
    shadow_arm_id: Optional[str] = None,
    actor: str = "admin",
    queue_path: Optional[Path] = None,
    root: Optional[Path] = None,
) -> Optional[Dict[str, Any]]:
    """Update operator workflow status on a queued proposal without mutating gate evidence."""
    path = Path(queue_path) if queue_path is not None else proposal_queue_path(root)
    if not path.exists():
        return None
    target_key = str(proposal_key or "").strip()
    if not target_key:
        return None

    with file_lock(path):
        data = load_proposal_queue(queue_path=path)
        items = list(data["proposals"])
        match_idx: Optional[int] = None
        for idx in range(len(items) - 1, -1, -1):
            item = items[idx]
            if str(item.get("proposal_key") or "") != target_key:
                continue
            if version is not None and int(item.get("version") or 0) != int(version):
                continue
            match_idx = idx
            break
        if match_idx is None:
            return None
        updated = dict(items[match_idx])
        updated["status"] = str(status).strip()[:48]
        updated["updated_by"] = str(actor or "admin")[:64]
        updated["updated_at"] = datetime.now(timezone.utc).isoformat()
        if draft_version_id:
            updated["draft_version_id"] = str(draft_version_id)
        if shadow_arm_id:
            updated["shadow_arm_id"] = str(shadow_arm_id)
        items[match_idx] = updated
        _atomic_write_json_fsync(path, {"schema_version": 2, "proposals": items[-500:]})
        return updated


def queue_shadow_comparison_proposal(
    shadow_res: Mapping[str, Any],
    *,
    timestamp_str: str,
    queue_path: Optional[Path] = None,
) -> Dict[str, Any]:
    """Queue a versioned v2 proposal from a positive shadow comparison result."""
    raw_samples = shadow_res.get("r_samples")
    if not isinstance(raw_samples, list):
        raw_samples = shadow_res.get("candidate_r_samples")
    clean_samples = (
        [float(x) for x in raw_samples if isinstance(x, (int, float)) and not isinstance(x, bool)]
        if isinstance(raw_samples, list)
        else None
    )
    delta_r = float(shadow_res.get("delta_expectancy_r") or 0.0)
    return append_versioned_proposal(
        {
            "proposal_key": "shadow_comparison",
            "source": "shadow_comparison",
            "generated_at": timestamp_str,
            "summary": f"Shadow ΔR={delta_r:+.4f}",
            "recommendation": dict(shadow_res),
            "draft_spec": {
                "name": f"Evo Shadow {timestamp_str[:10]}",
                "hypothesis": f"Auto-queued from shadow comparison (ΔR={delta_r:+.4f})",
            },
        },
        r_samples=clean_samples,
        queue_path=queue_path,
    )
