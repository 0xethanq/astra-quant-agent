"""重置基准（reset_time / initial_capital）读取。

data_dir 由门面注入（测试会把 DATA_DIR 指向沙箱）。
"""
from __future__ import annotations

import logging
import os

from astra_backend.config import env_float
from astra_backend.dashboard_payload.readers import read_json

__all__ = ["read_reset_initial_state"]
_logger = logging.getLogger(__name__)


def read_reset_initial_state(data_dir):
    # 3. Read Reset Initial State
    account_init_file = os.path.join(data_dir, "account_initial_state.json")
    reset_time_str = "1970-01-01 00:00:00"
    initial_capital_val = env_float("INITIAL_CAPITAL", 10000.0)
    acc_init = read_json(account_init_file, {})
    try:
        reset_time_str = acc_init.get("reset_time", "1970-01-01 00:00:00")
        initial_capital_val = float(acc_init.get("initial_capital", 10000.0) or 10000.0)
    except (AttributeError, TypeError, ValueError) as exc:
        _logger.debug("Using fallback reset_initial_state due to %s", exc)

    return reset_time_str, initial_capital_val
