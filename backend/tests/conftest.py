"""测试隔离夹具：防止模块级单周期预算、LLM 熔断状态与余额快照跨用例污染 xdist worker。"""
from __future__ import annotations

import sys

import pytest


@pytest.fixture(autouse=True)
def _offline_stable_releases(monkeypatch):
    from astra_backend import deployment_updates

    def offline(*_args, **_kwargs):
        raise OSError("Stable release network access is disabled in tests")

    monkeypatch.setattr(deployment_updates, "fetch_manifest", offline)


@pytest.fixture(autouse=True)
def _reset_module_runtime_state():
    def _clear():
        for name in ("scripts.factors.okx_quant_factors", "factors.okx_quant_factors", "okx_quant_factors"):
            factors = sys.modules.get(name)
            if factors is not None:
                factors._CACHE.clear()
        try:
            from astra_backend.llm import model_health
            model_health.reset_runtime_circuits()
        except Exception:
            pass
        try:
            from scripts.trader import entry_execution
            entry_execution._reset_cycle_budget()
        except Exception:
            pass
        try:
            from scripts import okx_rest
            if isinstance(okx_rest._LAST_BALANCE_EQUITY, dict):
                okx_rest._LAST_BALANCE_EQUITY.clear()
        except Exception:
            pass

    _clear()
    yield
    _clear()
