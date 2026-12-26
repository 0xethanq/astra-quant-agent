"""Manual, paid only after confirmation. Never route to trading tools or model fallback."""

import hashlib
import json
import math
import re
import time
import uuid
from decimal import Decimal
from urllib import request

from astra_backend.llm.transport import build_request_spec
from astra_backend.llm_manager import resolve_model_runtime
from astra_backend.net_security import safe_llm_urlopen
from .reports import now_ms

FIELDS = ("price", "rsi_15m", "rsi_1h", "adx_1h", "atr_4h", "composite_alpha_score")
RULE = "direction-v1"
PROMPT = "Classify each symbol using only these historical observations. Return only a JSON object mapping each symbol to LONG, SHORT or WAIT."
CAUTIOUS = (
    PROMPT + " Prefer WAIT whenever the indicators disagree or evidence is sparse."
)
MAX_OUTPUT = 512


def fingerprint(value):
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, allow_nan=False).encode()
    ).hexdigest()


def capture(records, store, cycle_id):
    trace = store.trace_by_cycle(cycle_id, account=records.scope, include_news=True)
    if not trace:
        raise ValueError("cycle_missing")
    c = trace["cycle"]
    snap = c.get("snapshot")
    features = {}
    if isinstance(snap, dict):
        instruments = snap.get("instruments") or snap.get("packages") or []
        for item in instruments[:20] if isinstance(instruments, list) else []:
            if (
                not isinstance(item, dict)
                or not isinstance(item.get("instId"), str)
                or not re.fullmatch("[A-Z0-9_-]{2,40}", str(item.get("instId", "")))
            ):
                continue
            values = {
                k: str(item[k])
                for k in FIELDS
                if type(item.get(k)) in (int, float) and math.isfinite(item[k])
            }
            if values:
                features[item["instId"]] = values
    items = [
        dict(
            symbol=i["inst_id"],
            decision=i["action"],
            state=i["status"],
            reason=i["reject_code"],
        )
        for i in trace["items"]
        if i["item_kind"] == "entry"
    ][:100]
    case = dict(
        id=cycle_id,
        at=c["as_of_ms"],
        version=c["strategy_version_id"],
        prompt=c["prompt_fingerprint"],
        features=features,
        items=items,
        rule=RULE,
        latency=c["latency_ms"],
        tokens=(c["tokens_in"] or 0) + (c["tokens_out"] or 0),
    )
    case["digest"] = fingerprint(case)
    with records.transaction() as db:
        existing = db.get("case", cycle_id)
        if existing:
            return existing
        if len(db.listing("case")) >= 100:
            raise ValueError("case_limit")
        db.put("case", cycle_id, now_ms(), case)
    return case


def compare(a, b):
    def labels(row):
        return {i["symbol"]: i["decision"] for i in row["items"]}

    left, right = labels(a), labels(b)
    return dict(
        comparable=bool(a["features"])
        and a["features"] == b["features"]
        and a["at"] == b["at"],
        rows=[
            dict(symbol=k, a=left.get(k), b=right.get(k))
            for k in sorted(left.keys() | right.keys())
        ],
    )


def runtime(model):
    spec = resolve_model_runtime(model)
    if (
        not spec
        or spec["api_format"] != "openai_chat"
        or not spec["base_url"].startswith("https://")
    ):
        raise ValueError("unsupported_model")
    return spec


def _target(spec):
    return fingerprint(
        [
            spec.get(k)
            for k in ("model", "base_url", "api_path", "provider_id", "api_format")
        ]
    )


def prepare(records, case_ids, models, repeats, rate, budget, prompt_test=False):
    if (models[0] == models[1]) != prompt_test or len(case_ids) != len(set(case_ids)):
        raise ValueError("invalid_comparison")
    rate, budget = Decimal(rate), Decimal(budget)
    if not (0 < rate <= 10000 and 0 < budget <= 100):
        raise ValueError("invalid_budget")
    targets = [_target(runtime(m)) for m in models]
    if not prompt_test and targets[0] == targets[1]:
        raise ValueError("invalid_comparison")
    candidate_prompt = CAUTIOUS if prompt_test else PROMPT
    with records.transaction() as db:
        cases = [db.get("case", k) for k in case_ids]
        if not all(c and c["features"] for c in cases):
            raise ValueError("missing_input")
        inputs = [json.dumps(c["features"], sort_keys=True) for c in cases]
        # Conservative estimate at the operator's higher of both input/output rates.
        tokens = (
            sum(
                len(x.encode()) + len(candidate_prompt) + 256 + MAX_OUTPUT
                for x in inputs
            )
            * 2
            * repeats
        )
        reserve = rate * tokens / Decimal(1000000)
        if reserve > budget:
            raise ValueError("over_budget")
        stamp = now_ms()
        job = dict(
            id=uuid.uuid4().hex,
            created=stamp,
            state="draft",
            rule=RULE,
            prompt=PROMPT,
            candidate_prompt=candidate_prompt,
            versions=sorted({c["version"] for c in cases if c["version"]}),
            models=models,
            case_ids=case_ids,
            digests=[c["digest"] for c in cases],
            targets=targets,
            repeats=repeats,
            calls=len(cases) * 2 * repeats,
            reserve=str(reserve),
            allowances=[
                str(
                    rate
                    * (len(x.encode()) + len(candidate_prompt) + 256 + MAX_OUTPUT)
                    / Decimal(1000000)
                )
                for x in inputs
                for _ in range(2 * repeats)
            ],
            budget=str(budget),
            rate=str(rate),
            results=[],
        )
        db.put("run", job["id"], stamp, job)
        for old in db.listing("run", 120)[50:]:
            if old["state"] != "running":
                db.remove("run", old["id"])
    return job


def invoke(spec, features, prompt=PROMPT):
    url, headers, payload = build_request_spec(
        model=spec["model"],
        base_url=spec["base_url"],
        api_key=spec["api_key"],
        api_format="openai_chat",
        api_path=spec.get("api_path", ""),
        temperature=0,
        max_tokens=MAX_OUTPUT,
        messages=[
            {"role": "system", "content": prompt},
            {"role": "user", "content": json.dumps(features, sort_keys=True)},
        ],
    )
    payload.pop("user", None)
    payload["max_tokens"] = MAX_OUTPUT
    req = request.Request(url, data=json.dumps(payload).encode(), headers=headers)
    with safe_llm_urlopen(req, timeout=12) as resp:
        data = json.loads(resp.read(65537))
    result = json.loads(data["choices"][0]["message"]["content"])
    if (
        not isinstance(result, dict)
        or result.keys() != features.keys()
        or any(v not in ("LONG", "SHORT", "WAIT") for v in result.values())
    ):
        raise ValueError("invalid_output")
    usage = data.get("usage") or {}
    return result, usage.get("total_tokens")


def step(records, job_id, index, stop=False):
    """Reserve one call atomically. An uncertain call is never reissued automatically."""
    with records.transaction() as db:
        job = db.get("run", job_id)
        if not job or job["state"] in ("stopped", "complete"):
            raise ValueError("inactive_run")
        if stop:
            job["state"] = "stopped"
            db.put("run", job_id, now_ms(), job)
            return job
        if (
            index != len(job["results"])
            or job["state"] not in ("ready", "draft")
            or job["created"] < now_ms() - 3600000
        ):
            raise ValueError("stale_run")
        case_index = index // (job["repeats"] * 2)
        case = db.get("case", job["case_ids"][case_index])
        if (
            not case
            or case["digest"] != job["digests"][case_index]
            or job["prompt"] != PROMPT
            or job.get("rule") != RULE
            or job.get("candidate_prompt") not in (PROMPT, CAUTIOUS)
        ):
            raise ValueError("stale_run")
        job.update(state="running", started=now_ms())
        db.put("run", job_id, now_ms(), job)
    model = job["models"][index % 2]
    result = dict(model=model, case=case["id"], index=index)
    start = time.monotonic()
    try:
        spec = runtime(model)
        if _target(spec) != job["targets"][index % 2]:
            raise ValueError("target_changed")
        if index % 2 and job["candidate_prompt"] != PROMPT:
            labels, tokens = invoke(spec, case["features"], job["candidate_prompt"])
        else:
            labels, tokens = invoke(spec, case["features"])
        conflicts = [
            i["symbol"]
            for i in case["items"]
            if i["state"] in ("blocked", "rejected")
            and labels.get(i["symbol"]) in ("LONG", "SHORT")
        ]
        cost = (
            str(Decimal(job["rate"]) * tokens / Decimal(1000000))
            if type(tokens) is int and tokens > 0
            else None
        )
        prior = [r for r in job["results"] if r["case"] == case["id"] and "labels" in r]
        result.update(
            status="ok",
            labels=labels,
            conflicts=conflicts,
            cost=cost,
            changed=[
                k
                for r in prior[-1:]
                if index % 2 and r["index"] == index - 1
                for k, v in labels.items()
                if v != r["labels"].get(k)
            ],
            unstable=any(
                r["index"] % 2 == index % 2 and labels != r["labels"] for r in prior
            ),
        )
    except TimeoutError:
        result["status"] = "timeout"
    except (ValueError, KeyError, TypeError, IndexError):
        result["status"] = "invalid"
    except (OSError, RuntimeError):
        result["status"] = "unavailable"
    result["latency"] = int((time.monotonic() - start) * 1000)
    with records.transaction() as db:
        job = db.get("run", job_id)
        if not job or job["state"] != "running":
            raise ValueError("inactive_run")
        job["results"].append(result)
        job["state"] = "complete" if index + 1 == job["calls"] else "ready"
        if (
            result["status"] != "ok"
            or not result.get("cost")
            or sum(Decimal(r["cost"]) for r in job["results"])
            > Decimal(job["budget"])
            - sum(Decimal(v) for v in job["allowances"][index + 1 :])
        ):
            job["state"] = "stopped"
        db.put("run", job_id, now_ms(), job)
    return job
