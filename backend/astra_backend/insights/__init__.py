"""Account-scoped operational evidence. No trading executor dependencies.

- repository.py — trace reads, persistent case sets, jobs and incident outbox
- fills.py — bounded, read-only execution evidence and decimal comparisons
- reports.py — activation windows, reconciliation and health
- evaluation.py — redacted case comparison and capped experiments
- checks.py — causal replay and isolated backup rehearsal
- recovery.py — scheduled fill checks, discrepancy review and verified recovery
- repairs.py — server-generated fill corrections and evidence revalidation
- repair_policy.py — single-operator limits and verification circuit breaker
- repair_repo.py — atomic local ledger corrections and approval history
- monitoring.py — incident transitions and scheduled delivery
"""
