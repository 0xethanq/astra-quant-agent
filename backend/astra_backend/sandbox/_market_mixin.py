"""Point-in-time sandbox quotes and instrument specifications."""
from __future__ import annotations

import math
from typing import Any, Dict, List, Optional
from astra_backend.exchanges.base import InstrumentSpec, canonical_base

class _SandboxMarketMixin:
    def fetch_ticker(self, symbol: str) -> Optional[Dict[str, Any]]:
        base = canonical_base(symbol)
        c = self._current_candles.get(base)
        if not c:
            return None
        cur_px = float(c.get("close", 0))
        return {
            "venue": "sandbox",
            "inst_id": f"{base}-USDT-SWAP",
            "last": cur_px,
            "mark_price": float(self._mark_candles.get(base, c).get("close") or cur_px),
            "bid": cur_px * 0.9998,
            "ask": cur_px * 1.0002,
            "open_24h": float(c.get("open", cur_px)),
            "high_24h": float(c.get("high", cur_px)),
            "low_24h": float(c.get("low", cur_px)),
            "chg_24h_pct": 0.0,
            "vol_24h_base": float(c.get("volume", 0)),
            "quote_vol_24h": float(c.get("volume", 0)) * cur_px,
            "ts_ms": self.sim_time_ms,
        }

    def fetch_candles(self, symbol: str, bar: str = "15m", limit: int = 100) -> Optional[List[List[Any]]]:
        """Strictly point-in-time: returns only candles where timestamp <= current simulation time."""
        base = canonical_base(symbol)
        key = f"{base}:{bar.lower()}"
        candles = self._candle_history.get(key)
        if not candles:
            c = self._current_candles.get(base)
            if c:
                return [[c.get("ts_ms", c.get("ts", self.sim_time_ms)), c.get("open"), c.get("high"), c.get("low"), c.get("close"), c.get("volume")]]
            return None

        # Filter strictly up to sim_time_ms to guarantee ZERO future data leak (Look-Ahead Barrier)
        slice_candles = [row for row in candles if int(row[0]) <= self.sim_time_ms]
        if not slice_candles:
            return None
        return slice_candles[-min(limit, len(slice_candles)) :]

    def fetch_orderbook(self, symbol: str, depth: int = 20) -> Optional[Dict[str, Any]]:
        t = self.fetch_ticker(symbol)
        if not t or not t.get("last"):
            return None
        mid = float(t["last"])
        step = mid * 0.0002
        bids = [[round(mid - (i + 1) * step, 4), round(10.0 + i * 2, 2)] for i in range(min(depth, 50))]
        asks = [[round(mid + (i + 1) * step, 4), round(10.0 + i * 2, 2)] for i in range(min(depth, 50))]
        return {"venue": "sandbox", "bids": bids, "asks": asks}

    def observed_funding_rate(self, symbol: str) -> Optional[float]:
        """Last observed fractional rate, without the sandbox ticker fallback."""
        return self._funding_rates.get(canonical_base(symbol))

    def fetch_funding_rate(self, symbol: str) -> Optional[float]:
        return self._funding_rates.get(canonical_base(symbol), 0.0001)

    def fetch_top_trader_ratio(self, symbol: str) -> Optional[float]:
        return 1.85

    def _load_spec(self, inst_id: str) -> Optional[InstrumentSpec]:
        base = canonical_base(inst_id)
        spec = self._instrument_specs.get(base) or {}
        tick_sz = float(spec.get("tickSz") or spec.get("tick_size") or 0.1)
        step_sz = float(spec.get("lotSz") or spec.get("stepSz") or spec.get("step_size") or 0.01)
        ct_val = float(spec.get("ctVal") or spec.get("ct_val") or 1.0)
        min_sz = float(spec.get("minSz") or spec.get("min_size") or 0.01)
        max_lev = float(spec.get("maxLever") or spec.get("max_leverage") or 20.0)
        return InstrumentSpec(
            venue="sandbox",
            inst_id=f"{base}-USDT-SWAP",
            base=base,
            tick_size=max(1e-12, tick_sz),
            step_size=max(1e-12, step_sz),
            ct_val=max(1e-12, ct_val),
            min_size=max(1e-12, min_sz),
            max_leverage=max(1.0, max_lev),
            status="trading",
            raw=dict(spec) if spec else {"simulated": True},
        )

    def quantize_contracts(self, symbol: str, contracts: float) -> float:
        """Quantize contract quantity down to spec step_size and enforce min_size."""
        val = float(contracts or 0.0)
        if val <= 0:
            return 0.0
        spec = self._load_spec(symbol)
        if spec is None:
            return val
        step = float(spec.step_size or 0.0)
        if step > 0:
            val = round(math.floor(val / step + 1e-9) * step, 8)
        if val < float(spec.min_size or 0.0):
            return 0.0
        return val

    def positions(self) -> List[Dict[str, Any]]:
        return list(self._positions.values())

    def open_orders(self, symbol: Optional[str] = None) -> List[Dict[str, Any]]:
        if not symbol:
            return list(self._open_orders.values())
        base = canonical_base(symbol)
        return [o for o in self._open_orders.values() if o.get("base") == base]
