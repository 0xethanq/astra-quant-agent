# AstraQuant Agent Repository Guide

## Architecture & Directory Map
- `backend/astra_backend/`: Primary FastAPI control plane, routers, domain services, risk/execution modules, LLM & council logic (**place all new backend features here**).
- `backend/astra_gateway/`: Local supervisor, encrypted secret store (`secrets.py`), scheduler, and gateway SQLite store.
- `backend/scripts/`: Legacy multi-process trading/factor/collector scripts (**maintenance only — do not add new business modules here**).
- `backend/tests/`: Pytest suite (500+ test files across `core/`, `trading/`, `venues/`, `llm/`, `ops/`, `audit/`).
- `frontend/`: Vue/TypeScript dashboard (`npm run lint`, `typecheck`, `build`, `test`).
- `dist/astra-quant-binance/`, `dist/astra-quant-gate/`: Exported edition repositories (**generated — NEVER hand-edit unless explicitly requested via export tooling**).
- `.agents/skills/ci-test-and-merge/SKILL.md`: Standard PR, CI triage, and merge runbook (load when creating/merging PRs).

## Exact Commands
- **Single Backend Test:** `cd backend && ASTRA_TESTING=1 pytest tests/<path_or_file.py> -k "<case>" -q`
- **Full Backend Tests:** `cd backend && ASTRA_TESTING=1 pytest tests -n auto -q`
  - If the checkout contains runtime state, run the full suite with the current changes in an isolated copy under `~/.cache` with Git history, Node 26 and frontend dependencies. Tests can write the gateway PID, an existing encrypted store blocks sandbox writes, and path checks reject checkouts under `/tmp`.
- **Backend Lint:** `ruff check backend`
- **Backend Diff Ratchet Audit:** `python3 ~/.agents/skills/backend-standards/scripts/audit_backend_smells.py --repo . --diff HEAD --strict`
- **Frontend Checks:** `cd frontend && npm run lint && npm run typecheck && npm run build && npm test`

## Non-Negotiable Project Rules (Ratchet Policy)
1. **No New Debt in Changed Lines**: Never introduce new `except Exception: pass/continue`, bare `except:`, runtime `print()`, `SELECT *`, or scattered `os.getenv()` outside `astra_backend/config.py` in modified/new code.
2. **Respect Architecture & Audit Guardrails**:
   - `backend/tests/audit/test_backend_architecture_guardrails.py` enforces zero direct `sqlite3` in `routers/`, zero `SELECT *` / f-string `.execute()`, explicit `ConfigDict(extra="forbid")` on request models, zero broad silent `except: pass/continue`, and Stage 5 facade line ceilings.
   - Do not re-introduce duplicated `require_admin_token` in `app.py` (single source of truth is `astra_backend/dependencies.py`; memory routes live in `astra_backend/routers/memory.py` and are tested by `backend/tests/test_memory_routes_isolated.py`).
   - Any new/moved `.py` file under a documented subpackage must be registered in its `__init__.py`; any new `ASTRA_*` env key must be documented in `backend/env.example`; preserve `okx` / `gate` / `binance` edition isolation.
   - Note that `backend/tests/__init__.py` sets `ASTRA_DATA_DIR` globally; respect `use_data_dir=(root is None)` when testing custom root paths.
3. **Secrets & State Safety**:
   - Preserve atomic writes and `file_lock` around `astra_secrets.enc`; never weaken fail-closed decryption on write paths or remove legacy venue key allowlist entries without explicit operator approval.
   - Run container diagnostics that load application code as the service user (`docker exec --user 10001:10001` in Compose). Loading LLM settings can rewrite both `llm_models.json` and `astra_secrets.enc` with mode 0600.
   - Never commit files under `backend/data/` (except `.gitkeep` and tracked templates).
4. **Live Trading Safety**: Never swallow exceptions or omit timeouts/idempotency (`client_order_id` / `clOrdId`) on order submission, position management, or ledger reconciliation paths.
5. **Progressive Disclosure**: Load the global `backend-standards` skill (`~/.agents/skills/backend-standards/SKILL.md`) for backend design, refactoring, or security reviews.
