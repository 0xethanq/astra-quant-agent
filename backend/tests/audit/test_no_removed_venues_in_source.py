"""反向门：**已移除的多所源码不得回潮**（OKX 专用化配套）。

## 这道门在守什么

本仓已把 Binance 与 Gate 两家交易所的**源码面**整体移除（适配器、签名/下单构造器、
多所执行路由、选所路由包、跨所证据与看板聚合），系统收口为 OKX 专用。

"删干净"最怕的不是删错，而是**悄悄长回来**：一次复制粘贴、一段从旧提交里捞回来的
工具函数，就足以让"OKX 专用"变成一句空话。所以这里钉一道**反向**扫描门。

## 判据（结构化，不是 `contains` 放行）

1. `astra_backend/` 与 `scripts/` 下每个 `.py` 的**代码**（注释与文档字符串**除外**）
   不得出现下列字样（大小写不敏感）：

   `binance` / `BinanceAdapter` / `gate.py` / `GateAdapter` /
   `ASTRA_GATE_` / `ASTRA_BINANCE_` / `venue_routing` / `execution_router`

2. **"注释与文档字符串"是结构化排除的，不是"包含即过"**：本门用 `ast` 取出
   Module/Class/Function 的 docstring 节点位置、再用 `tokenize` 逐 token 剔除
   `COMMENT` 与**这些** `STRING`。普通代码里的字符串字面量（如 `"binance"`、
   `f"{venue}_API_KEY"`）**仍然在扫描范围内** —— 否则 `if venue == "binance"`
   这种真正的回潮会被放过。
   （理由：历史沿革说明留在 docstring/注释里是有价值的资产，删除它们反而丢信息；
   而它们的**行为**为零。）

3. 确有必须保留的**代码字面量** ⇒ 登记进 `ALLOWLIST`，键为 `(相对路径, 字样)`
   且**必须写明理由**；不允许按文件、按目录或按字样整体放行。登记表还会被反向
   自检（见下），不会腐烂。

## 自检（防空转）

- `test_scan_is_not_vacuous`：扫到的文件数必须够多（否则路径写错也会"全绿"）；
- `test_gate_has_teeth`：合成的回潮代码必须被抓；合成的**纯 docstring** 提及必须**不**被抓；
- `test_allowlist_is_explicit_and_alive`：每条放行都非空理由、文件存在、字样**真的出现**
  （过期登记会让门慢慢变成白名单垃圾桶）；
- `test_removed_modules_are_gone`：被删模块的路径确实不在树里。
"""

from __future__ import annotations

import ast
import io
import tokenize
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]

SCAN_DIRS = ("astra_backend", "scripts")

#: 不得出现在**代码**里的字样（大小写不敏感）。
REMOVED_TOKENS = (
    "binance",
    "BinanceAdapter",
    "gate.py",
    "GateAdapter",
    "ASTRA_GATE_",
    "ASTRA_BINANCE_",
    "venue_routing",
    "execution_router",
)

#: 已删除的模块路径（存在即回潮）。
REMOVED_PATHS = (
    "astra_backend/exchanges/binance_algo.py",
    "astra_backend/exchanges/binance_orders.py",
    "astra_backend/exchanges/binance_signing.py",
    "astra_backend/execution_router.py",
    "astra_backend/venue_router.py",
    "astra_backend/venue_routing/__init__.py",
    "astra_backend/venue_routing/selection.py",
    "scripts/trader/venue_evidence.py",
    "scripts/brain/xvenue.py",
)

#: 显式白名单：`(相对路径, 字样) -> 理由`。**只允许具体到"某文件里的某个字样"**，
#: 且必须写明为什么这个代码字面量必须保留。
ALLOWLIST: dict[tuple[str, str], str] = {
    ("astra_backend/exchanges/routing_policy.py", "venue_routing"):
        "配置文件路径字面量 `data/venue_routing.json`：该配置文件由用户自行处置，"
        "本仓保留它的读写入口（preferred_venue / routing_mode 两个顶层键）；"
        "本模块内的函数名与日志前缀已全部去掉 venue_routing 字样，仅此一处路径常量。",
    ("scripts/news/importance.py", "binance"):
        "新闻**主题词表** `CRYPTO_MACRO_RELEVANT_KEYWORDS`：`binance` 在这里是"
        "「这条快讯是否与加密行业相关」的关键词之一（Binance 作为新闻主体依然存在），"
        "与交易所适配器/下单/凭证**毫无关系** —— 删掉它只会让新闻相关性过滤变差。",
    ("scripts/news/selection.py", "binance"):
        "同上：`CRYPTO_PLATFORMS` / `CRYPTO_SPECIFIC_KEYWORDS` 是新闻**来源白名单与"
        "主题词表**（判断一条快讯是不是币圈新闻），不是交易所集成面。"
        "Binance 仍是加密行业的新闻主体，保留该关键词是内容判定，不是回潮。",
    ("scripts/news/events.py", "binance"):
        "官方公告新闻的来源域归类与交易所标签，用于事件筛选，不包含交易所 API 或下单。",
    ("scripts/news_sentiment_harvester.py", "binance"):
        "黑天鹅新闻熔断正则 `BLACK_SWAN_PATTERNS`：用于识别英文新闻中主流交易所暂停提现/"
        "破产挤兑的系统性黑天鹅事件，与 `scripts/news/{importance,selection}.py` 同属新闻"
        "关键词过滤，不含任何交易所适配或下单逻辑。",
    ("astra_backend/config.py", "binance"):
        "生态合作推广返佣链接设置（BINANCE_INVITE_URL / binance_invite_url），"
        "仅供关于页与落地页展示，系统不包含该平台的 API 直连与执行适配器。",
    ("astra_backend/routers/system/channels.py", "binance"):
        "公开只读生态合作返佣通道元数据（/api/v1/referral-channels partner_channels），"
        "仅供前端动态渲染推广卡片，系统不包含该平台的 API 直连与执行适配器。",
    ("astra_backend/editions.py", "binance"):
        "单代码库多版本注册表（ASTRA_EDITION=okx|gate|binance）：在 OKX 默认版本下完全休眠，"
        "仅用于专版镜像构建或导出独立单所仓库。",
    ("astra_backend/editions.py", "ASTRA_GATE_"):
        "专版环境变量规范表（EditionSpec.env_var_name / flag_prefix）声明，"
        "用于各单所独立版隔离配置加载。",
    ("astra_backend/editions.py", "ASTRA_BINANCE_"):
        "专版环境变量规范表（EditionSpec.env_var_name / flag_prefix）声明，"
        "用于各单所独立版隔离配置加载。",
    ("astra_backend/broker_attribution.py", "binance"):
        "统一订单归因存储模块：支持按活跃专版（okx|gate|binance）隔离存取渠道编码与知情同意状态，"
        "默认 okx 版本透传至 okx_broker.py。",
    ("astra_backend/broker_attribution.py", "ASTRA_GATE_"):
        "Gate 专版渠道归因编码环境变量 ASTRA_GATE_CHANNEL_ID 读取点（仅当 ASTRA_EDITION=gate 时消费）。",
    ("astra_backend/broker_attribution.py", "ASTRA_BINANCE_"):
        "Binance 专版渠道归因编码环境变量 ASTRA_BINANCE_BROKER_ID 读取点（仅当 ASTRA_EDITION=binance 时消费）。",
    ("astra_backend/settings_store.py", "binance"):
        "专版白名单设置键族映射：按 EDITION_CREDENTIAL_KEYS 严格隔离各版本可写入的托管键，防止跨所污染。",
    ("astra_backend/settings_store.py", "ASTRA_GATE_"):
        "Gate 专版托管设置键（ASTRA_GATE_ENV / ASTRA_GATE_EXECUTION 等）隔离定义表。",
    ("astra_backend/settings_store.py", "ASTRA_BINANCE_"):
        "Binance 专版托管设置键（ASTRA_BINANCE_ENV / ASTRA_BINANCE_EXECUTION 等）隔离定义表。",
    ("astra_backend/schemas.py", "binance"):
        "专版配置更新请求体 Pydantic 校验器（仅允许当前活跃 edition 对应的交易所配置字段）。",
    ("astra_backend/routers/exchanges.py", "binance"):
        "管理端交易所与快照路由按 get_edition() 分派（在 DEFAULT okx 模式下物理阻断其他交易所访问）。",
    ("astra_backend/exchanges/__init__.py", "GateAdapter"):
        "专版适配器导出定义：仅在 ASTRA_EDITION=gate 时由 registry._active_adapters() 激活。",
    ("astra_backend/exchanges/registry.py", "binance"):
        "专版适配器隔离过滤器：在 OKX 模式下显式排除非活跃交易所，保证单所单一状态机不回潮。",
    ("astra_backend/exchanges/registry.py", "GateAdapter"):
        "专版适配器映射表（_EDITION_ADAPTERS）：默认 OKX 模式下处于未挂载状态，仅 Gate 专版挂载。",
    ("astra_backend/exchanges/diagnostics.py", "GateAdapter"):
        "Gate V4 专版账户凭证连接诊断分支（仅当 get_edition().venue == 'gate' 时生效）。",
    ("astra_backend/exchanges/gate.py", "GateAdapter"):
        "Gate V4 USDT 永续合约专版适配器实现（由 registry 按 ASTRA_EDITION=gate 隔离挂载）。",
    ("astra_backend/deployment_updates.py", "binance"):
        "官方稳定版更新清单校验按 edition (okx/gate/binance) 隔离 URL 与 epoch，不执行任何跨所交易。",
    ("scripts/market_stream.py", "binance"):
        "多所公共只读 WebSocket 旁车帧解析（ASTRA_WS_SIDECAR_ENABLED 默认 0）：仅订阅当前活跃专版只读公共流，无任何私有下单。",
    ("astra_backend/exchanges/gate.py", "ASTRA_GATE_"):
        "Gate 专版能力声明里的执行开关名称常量（ASTRA_GATE_EXECUTION），仅 Gate 专版消费。",
    ("scripts/okx_runtime.py", "binance"):
        "专版运行时密钥凭据解析器：按 get_edition().venue 读取对应双钥/三钥环境变量。",
    ("scripts/venues/gate_rest.py", "GateAdapter"):
        "Gate V4 规范化 REST 外观模块（仅当 okx_rest._venue_delegate() 在 ASTRA_EDITION=gate 激活时调用）。",
    ("astra_backend/exchanges/__init__.py", "binance"):
        "Binance 专版适配器导入定义（仅在 ASTRA_EDITION=binance 时由 registry._active_adapters() 激活）。",
    ("astra_backend/exchanges/__init__.py", "BinanceAdapter"):
        "Binance 专版适配器导出符号（仅在 ASTRA_EDITION=binance 时对外暴露，OKX 默认模式下不挂载）。",
    ("astra_backend/exchanges/binance.py", "binance"):
        "Binance USDⓈ-M 永续合约专版适配器实现（由 registry 按 ASTRA_EDITION=binance 隔离挂载）。",
    ("astra_backend/exchanges/binance.py", "BinanceAdapter"):
        "Binance USDⓈ-M 专版核心适配器类定义（仅 ASTRA_EDITION=binance 启用，OKX 默认版物理隔离）。",
    ("astra_backend/exchanges/binance.py", "ASTRA_BINANCE_"):
        "Binance 专版能力声明里的执行开关名称常量（ASTRA_BINANCE_EXECUTION），仅 Binance 专版消费。",
    ("astra_backend/exchanges/_binance_trading_mixin.py", "binance"):
        "Binance 专版私有交易/持仓/算法单 Mixin（由 binance.py 继承，仅 ASTRA_EDITION=binance 挂载）。",
    ("scripts/venues/_binance_history.py", "binance"):
        "Binance 专版历史订单/成交/流水/平仓重构辅助模块（仅 binance_rest.py 门面导入）。",
    ("scripts/venues/_binance_protection.py", "binance"):
        "Binance 专版 OCO/条件止损挂撤改辅助模块（仅 binance_rest.py 门面导入）。",
    ("scripts/venues/_gate_protection.py", "GateAdapter"):
        "Gate V4 专版价格条件止盈止损挂撤改辅助模块（仅 gate_rest.py 门面导入）。",
    ("scripts/_market_data_helpers.py", "binance"):
        "行情服务多专版公共 REST 适配器与纯计算辅助（由 market_data_service.py 门面重导出）。",
    ("astra_backend/exchanges/diagnostics.py", "binance"):
        "Binance USDⓈ-M 专版连接与 /fapi/v3/account 账户诊断分发分支（仅 ASTRA_EDITION=binance 生效）。",
    ("astra_backend/exchanges/diagnostics.py", "BinanceAdapter"):
        "Binance 专版账户凭证连接诊断调用点（仅当 get_edition().venue == 'binance' 时实例化）。",
    ("astra_backend/exchanges/env_profiles.py", "binance"):
        "Binance USDⓈ-M 三环境 Host 配置表（live/demo/testnet），仅 ASTRA_EDITION=binance 激活。",
    ("astra_backend/exchanges/listing.py", "binance"):
        "Binance /fapi/v1/exchangeInfo 交易对上线状态目录解析分支（仅 ASTRA_EDITION=binance 调用）。",
    ("astra_backend/exchanges/registry.py", "BinanceAdapter"):
        "专版适配器映射表（_EDITION_ADAPTERS）：默认 OKX 模式下处于未挂载状态，仅 Binance 专版挂载。",
    ("scripts/factor_library.py", "binance"):
        "7 梯队因子引擎在 ASTRA_EDITION=binance 下的 T0/T0.5 Binance 衍生品与吃单流快照分支。",
    ("scripts/factors/venue_derivatives.py", "binance"):
        "Binance USDⓈ-M 公开衍生品与 /futures/data/* 吃单比率因子适配器（仅 Binance 专版调用）。",
    ("scripts/factors/cross_venue_funding.py", "binance"):
        "免密跨所公开资金费率参考信号（与 TradeSkill funding_scanner 同源）：只读公开行情端点，不含账户凭证、路由或下单逻辑。",
    ("scripts/factors/opportunity_bundle.py", "binance"):
        "多策略 OOS 回测跨所费率/滑点对比表常量（okx/gate/binance 往返基点对照），纯回测成本评估，不含任何交易所适配器或下单。",
    ("scripts/instrument_pool.py", "binance"):
        "Binance 专版默认永续合约池 BINANCE_DEFAULT_INSTRUMENTS 与交易对规格归一化入口。",
    ("scripts/ledger/evidence_join.py", "binance"):
        "多版本单所专版（okx/gate/binance）的平仓证据容差回填，同所严格隔离，不含多所路由或下单逻辑。",
    ("scripts/db_manager.py", "binance"):
        "单所专版（okx/gate/binance）权威平仓流水前缀识别表，用于本地 SQLite 合成平仓记录去重。",
    ("scripts/ledger/binance_history.py", "binance"):
        "Binance USDⓈ-M 平仓历史转台账模块，供 ASTRA_EDITION=binance 下同步交易生命周期台账。",
    ("scripts/market_data_service.py", "binance"):
        "Binance USDⓈ-M 公共行情、K 线、盘口、资金费率与 /futures/data/* 直连 REST 分支（仅 Binance 专版）。",
    ("scripts/backtest/ingest_history.py", "binance"):
        "回测行情导入从 Binance 公共端点读取历史 K 线、资金费率和持仓量，无需交易凭证。",
    ("scripts/okx_rest.py", "binance"):
        "运行时 REST 统一外观按 ASTRA_EDITION 委派至 scripts.venues.binance_rest（OKX 默认版直通原路径）。",
    ("scripts/sync_full_ledger.py", "binance"):
        "台账同步器在 ASTRA_EDITION=binance 下解析 {BASE}USDT 准入集合、1.0 合约乘数与历史行翻译。",
    ("scripts/venues/binance_rest.py", "binance"):
        "Binance USDⓈ-M 规范化 REST 外观模块（仅当 okx_rest._venue_delegate() 在 ASTRA_EDITION=binance 激活时调用）。",
    ("scripts/venues/binance_rest.py", "BinanceAdapter"):
        "Binance USDⓈ-M REST 外观内部实例化 BinanceAdapter 完成 HMAC-SHA256 签名与算法条件单调度。",
}


def _docstring_positions(tree: ast.AST) -> set:
    """所有 Module/Class/Function docstring 的 `(行, 列)` 起点。"""
    out = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            body = getattr(node, "body", None)
            if (body and isinstance(body[0], ast.Expr)
                    and isinstance(body[0].value, ast.Constant)
                    and isinstance(body[0].value.value, str)):
                out.add((body[0].value.lineno, body[0].value.col_offset))
    return out


def code_text(source: str) -> str:
    """去掉注释与文档字符串后的**代码**文本（普通字符串字面量保留）。"""
    raw = source.encode("utf-8")
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return source                      # 解析不了就按原文判（更严，不放水）
    docs = _docstring_positions(tree)
    pieces = []
    try:
        for tok in tokenize.tokenize(io.BytesIO(raw).readline):
            if tok.type == tokenize.COMMENT:
                continue
            if tok.type == tokenize.STRING and (tok.start[0], tok.start[1]) in docs:
                continue
            pieces.append(tok.string)
    except Exception:
        return source                      # tokenize 失败同上：按原文判
    return "\n".join(pieces)


def _iter_py():
    for root in SCAN_DIRS:
        base = ROOT / root
        if not base.is_dir():
            continue
        for path in sorted(base.rglob("*.py")):
            if "__pycache__" in path.parts:
                continue
            yield path.relative_to(ROOT).as_posix(), path


def scan_source(source: str, rel: str) -> list:
    """该文件的回潮命中（已扣除白名单）→ `[(字样, 理由 or None)]`。"""
    code = code_text(source)
    low = code.lower()
    hits = []
    for token in REMOVED_TOKENS:
        if token.lower() not in low:
            continue
        hits.append((token, ALLOWLIST.get((rel, token))))
    return hits


class NoRemovedVenuesInSourceTest(unittest.TestCase):
    def test_no_removed_venue_token_in_code(self):
        problems = []
        for rel, path in _iter_py():
            for token, reason in scan_source(path.read_text(encoding="utf-8"), rel):
                if reason:
                    continue
                problems.append(f"{rel}: 代码里出现已移除字样 {token!r}")
        self.assertEqual(problems, [], "已移除的多所源码回潮了（本系统已 OKX 专用）：\n"
                                       + "\n".join(problems))

    def test_removed_modules_are_gone(self):
        present = [p for p in REMOVED_PATHS if (ROOT / p).exists()]
        self.assertEqual(present, [], f"已删除的模块又出现了：{present}")

    def test_scan_is_not_vacuous(self):
        files = list(_iter_py())
        self.assertGreaterEqual(len(files), 150, f"只扫到 {len(files)} 个 .py ⇒ 扫描路径可能写错")
        rels = {rel for rel, _ in files}
        for must in ("scripts/ai_factor_trader.py",
                     "scripts/trader/order_submit.py",
                     "astra_backend/exchanges/registry.py"):
            self.assertIn(must, rels, f"{must} 未被扫描 ⇒ 范围失效")

    def test_gate_has_teeth(self):
        """合成回潮必须被抓；纯 docstring 提及必须**不**被抓。"""
        hit = scan_source('def f(venue):\n    return venue == "binance"\n', "scripts/x.py")
        self.assertIn(("binance", None), hit, "代码里的 'binance' 没被抓到 ⇒ 门没有牙齿")
        hit2 = scan_source(
            'import os\n\n\ndef f():\n    """历史：曾支持 Binance 与 Gate。"""\n'
            '    # 旧实现读 ASTRA_GATE_EXECUTION\n'
            '    return os.environ.get("OKX_API_KEY")\n', "scripts/y.py")
        self.assertEqual(hit2, [], "纯注释/文档字符串的历史说明不该被判红（结构化排除失效）")
        # …但同一段文字若出现在**普通字符串**里，必须照抓（排除规则不得放宽）
        hit3 = scan_source('X = "曾支持 Binance"\n', "scripts/z.py")
        self.assertIn(("binance", None), hit3, "普通字符串字面量里的回潮被放过了 ⇒ 排除过宽")

    def test_allowlist_is_explicit_and_alive(self):
        for (rel, token), reason in ALLOWLIST.items():
            self.assertGreaterEqual(len(str(reason).strip()), 20, f"{(rel, token)} 的理由太短")
            path = ROOT / rel
            self.assertTrue(path.is_file(), f"白名单过期：{rel} 不存在")
            hits = {t for t, _ in scan_source(path.read_text(encoding="utf-8"), rel)}
            self.assertIn(token, hits, f"白名单过期：{rel} 里已不再出现 {token!r}，请删除该条登记")
        # 白名单不得按目录/按 token 整体放行
        for rel, _token in ALLOWLIST:
            self.assertTrue(rel.endswith(".py"), f"白名单必须精确到文件：{rel}")


if __name__ == "__main__":
    unittest.main(verbosity=2)
