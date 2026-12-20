"""取数入口契约：迁移能力、遗留清单和静态检查。"""
from __future__ import annotations

import ast
import sys
from dataclasses import dataclass
from pathlib import Path

MIGRATED_CAPABILITIES: frozenset[tuple[str, str]] = frozenset({
    ("a-shares", "financial"),
    ("hk", "financial"),
    ("a-shares", "price"),
    ("hk", "price"),
    ("a-shares", "news"),
})


DEDICATED_CAPABILITIES: frozenset[tuple[str, str]] = frozenset({
    ("hk", "news"),
    ("a-shares", "valuation"),
    ("hk", "valuation"),
    ("us", "valuation"),
    ("a-shares", "industry"),
    ("hk", "industry"),
})
GOLD_CAPABILITIES: frozenset[tuple[str, str]] = frozenset({
    ("gold", key) for key in (
        "domestic", "international", "real_yield", "dollar", "fx",
        "china_reserves", "holdings", "global_reserves",
    )
})
CONTRACT_CAPABILITIES = MIGRATED_CAPABILITIES | DEDICATED_CAPABILITIES | GOLD_CAPABILITIES


@dataclass(frozen=True)
class FetchSite:
    path: str
    function: str
    data_types: tuple[str | None, ...]
    reason: str
    phase: str


LEGACY_FETCH_SITES: tuple[FetchSite, ...] = (
    FetchSite(
        "src/stock_robot/data/base.py", "DataSource.fetch_result", (None,),
        "遗留适配器兼容桥；五组能力必须显式覆盖", "随来源迁移逐步淘汰",
    ),
)

ALLOWED_FETCH_RESULT_CALLS: frozenset[tuple[str, str]] = frozenset({
    ("src/stock_robot/backtest/data.py", "HistoricalPriceProvider.fetch_stock_result"),
    ("src/stock_robot/data/providers/deep_facts.py", "_request"),
    ("src/stock_robot/core/resilient_collection.py", "ResilientCollector._collect"),
    ("src/stock_robot/core/pipeline.py", "Pipeline._collect.fetch_dimension"),
    ("src/stock_robot/core/pipeline.py", "Pipeline._collect_hk_news"),
    ("src/stock_robot/domains/gold/data.py", "GoldCollector._request"),
    ("src/stock_robot/domains/index/collector.py", "IndexDataCollector._fetch_result"),
    ("src/stock_robot/domains/index/request_cache.py", "IndexRequestCache.fetch_cached"),
    ("src/stock_robot/domains/index/collector.py", "IndexDataCollector.collect._fetch_price"),
    ("src/stock_robot/domains/index/collector.py", "IndexDataCollector.collect._fetch_valuation"),
    ("src/stock_robot/domains/index/collector.py", "IndexDataCollector.collect._fetch_capital_flow"),
    ("src/stock_robot/domains/index/collector.py", "IndexDataCollector.collect._fetch_macro"),
    ("src/stock_robot/domains/index/collector.py", "IndexDataCollector.collect._fetch_sentiment"),
})

# 按函数和客户端方法声明，新增直连不会被同一文件中的声明覆盖。
DIRECT_HTTP_BOUNDARIES: dict[tuple[str, str, str], str] = {
    ("src/stock_robot/data/collection_runtime.py", "get", "requests.get"): "公共 GET 的独立适配器兼容入口",
    ("src/stock_robot/data/collection_runtime.py", "post", "requests.post"): "公共 POST 的独立适配器兼容入口",
    ("src/stock_robot/data/collection_runtime.py", "CollectionRuntime._request", "requests.Session"): "公共连接池",
    ("src/stock_robot/data/providers/hk_hsics_industry.py", "refresh", "requests.Session"): "HSICS 公共执行器使用的同源会话",
    ("src/stock_robot/data/providers/hk_hsics_peers.py", "HKIndustryAdapter._fetch_impl", "requests.Session"): "HSICS 同行复用会话",
    ("src/stock_robot/data/providers/hk_stock_connect.py", "fetch_sse_snapshot", "requests.Session"): "上交所公共请求直连会话",
    ("src/stock_robot/domains/gold/sources.py", "_fetch", "requests.get"): "黄金适配器隔离进程内的资料下载",
    ("src/stock_robot/domains/gold/sources.py", "_fetch", "requests.post"): "黄金适配器隔离进程内的上金所行情查询",
    ("src/stock_robot/domains/radar/data.py", "TencentETFDataProvider._tencent_daily", "requests.get"): "腾讯 ETF 日线隔离进程",
    ("src/stock_robot/domains/radar/data.py", "OfficialExchangeETFDataProvider._download", "urllib.request.urlopen"): "交易所 ETF 日终文件隔离进程",
    ("src/stock_robot/domains/stock/financial/capital_history.py", "_post_once", "requests.post"): "资本历史隔离进程内流式读取",
    ("src/stock_robot/domains/stock/dividend/dividend_collect.py", "_request", "requests.get"): "分红核验隔离进程内流式读取",
    ("src/stock_robot/domains/stock/dividend/dividend_collect.py", "_request", "requests.post"): "分红核验隔离进程内流式读取",
    ("src/stock_robot/domains/stock/research/eastmoney_history.py", "_fetch", "requests.get"): "成交额核验隔离进程",
    ("src/stock_robot/domains/stock/governance/exchange_governance.py", "_download", "requests.get"): "交易所监管文件隔离进程内流式读取",
    ("src/stock_robot/domains/stock/research/index_discovery.py", "_download_once", "requests.get"): "指数成分文件隔离进程内流式读取",
    ("src/stock_robot/domains/stock/research/market_history.py", "_download_once", "requests.get"): "交易所日线文件隔离进程内流式读取",
    ("src/stock_robot/domains/stock/archive/official_roster.py", "_download_once", "requests.get"): "官方名录隔离进程内流式读取",
    ("src/stock_robot/domains/radar/stocks/reference_collect.py", "_http", "requests.get"): "名录参考字段隔离进程内流式读取",
    ("src/stock_robot/domains/stock/governance/risk_warning.py", "_download_page", "requests.get"): "风险警示隔离进程内流式读取",
    ("src/stock_robot/domains/stock/financial/structured_collect.py", "_http", "requests.get"): "结构化财务资料隔离进程内流式读取",
    ("src/stock_robot/domains/stock/archive/source_archive.py", "collect_documents", "requests.get"): "公告归档保留流式落盘和逐跳校验",
    ("src/stock_robot/data/providers/hk_financial_filings.py", "download_pdf", "requests.get"): "港交所财报流式读取，限制下载大小并校验原件地址",
    ("src/stock_robot/domains/index/source_probe.py", "_read_response_bytes", "requests.get"): "独立来源探测命令的子进程",
    ("src/stock_robot/interfaces/push/backends/wecom.py", "WeComBackend._get_token", "requests.get"): "推送凭据请求",
    ("src/stock_robot/interfaces/push/backends/wecom.py", "WeComBackend._post", "requests.post"): "推送报告",
    ("src/stock_robot/ai/llm/transport.py", "DeadlineTransport.handle_request.send", "httpx.AsyncClient"): "模型请求受独立生成预算约束",
    ("src/stock_robot/ai/llm/transport.py", "deadline_http_client", "httpx.Client"): "模型请求客户端",
}

_HTTP_CLIENTS = {"requests", "curl_cffi.requests", "httpx", "aiohttp"}
_HTTP_METHODS = {"get", "post", "request", "put", "patch", "delete", "head", "options", "stream"}
_HTTP_CONSTRUCTORS = {"Session", "Client", "AsyncClient", "ClientSession"}


@dataclass(frozen=True)
class _CallSite:
    path: str
    function: str
    line: int
    method: str
    data_type: str | None


class _CallVisitor(ast.NodeVisitor):
    def __init__(self, path: str) -> None:
        self._path = path
        self._stack: list[str] = []
        self.calls: list[_CallSite] = []
        self._gold_fetch_names: set[str] = {"fetch_source"}
        self._imports: dict[str, str] = {}
        self._transport_args: set[ast.expr] = set()

    def visit_Import(self, node: ast.Import) -> None:
        for alias in node.names:
            self._imports[alias.asname or alias.name.split(".")[0]] = alias.name if alias.asname else alias.name.split(".")[0]

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        if node.module and node.level == 0:
            for alias in node.names:
                self._imports[alias.asname or alias.name] = f"{node.module}.{alias.name}"
        if node.module == "stock_robot.domains.gold.sources":
            self._gold_fetch_names.update(alias.asname or alias.name for alias in node.names if alias.name == "fetch_source")
        self.generic_visit(node)

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        self._stack.append(node.name)
        self.generic_visit(node)
        self._stack.pop()

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        self._stack.append(node.name)
        self.generic_visit(node)
        self._stack.pop()

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        self._stack.append(node.name)
        self.generic_visit(node)
        self._stack.pop()

    def visit_Call(self, node: ast.Call) -> None:
        # 遍历调用表达式时记录网络调用与采集边界，按限定名称识别特定来源路径。
        self._visit_http(node.func, constructor=True)
        if self._qualified_name(node.func) in {"stock_robot.data.collection_runtime.get", "stock_robot.data.collection_runtime.post"}:
            self._transport_args.update(keyword.value for keyword in node.keywords if keyword.arg == "transport")
        in_gold = self._path.startswith("src/stock_robot/domains/gold/")
        gold_provider = (
            isinstance(node.func, ast.Attribute)
            and (node.func.attr == "fetch_source" or (in_gold and node.func.attr == "request_executor"))
            or isinstance(node.func, ast.Name)
            and (
                node.func.id in self._gold_fetch_names
                or (in_gold and node.func.id == "bounded_provider_call")
            )
        )
        if gold_provider:
            self.calls.append(_CallSite(
                path=self._path, function=".".join(self._stack) or "<module>",
                line=node.lineno, method="gold_provider", data_type=None,
            ))
        if isinstance(node.func, ast.Attribute) and node.func.attr in {"fetch", "fetch_result"}:
            data_type, has_data_type, has_kwargs = self._call_shape(node)
            if node.func.attr == "fetch_result" or has_data_type or has_kwargs:
                self.calls.append(_CallSite(
                    path=self._path,
                    function=".".join(self._stack) or "<module>",
                    line=node.lineno,
                    method=node.func.attr,
                    data_type=data_type if has_data_type else None,
                ))
        self.generic_visit(node)

    def visit_Name(self, node: ast.Name) -> None:
        if isinstance(node.ctx, ast.Load):
            self._visit_http(node)

    def visit_Attribute(self, node: ast.Attribute) -> None:
        if isinstance(node.ctx, ast.Load):
            self._visit_http(node)
        self.generic_visit(node)

    def _qualified_name(self, node: ast.expr) -> str:
        if isinstance(node, ast.Attribute):
            return f"{self._qualified_name(node.value)}.{node.attr}"
        if isinstance(node, ast.Name):
            return self._imports.get(node.id, "")
        return ""

    def _visit_http(self, node: ast.expr, *, constructor: bool = False) -> None:
        if node in self._transport_args:
            return
        name = self._qualified_name(node)
        client, _, method = name.rpartition(".")
        methods = _HTTP_CONSTRUCTORS if constructor else _HTTP_METHODS
        if (client in _HTTP_CLIENTS and method in methods
                or not constructor and name in {"urllib.request.urlopen", "urllib.request.urlretrieve"}):
            self.calls.append(_CallSite(self._path, ".".join(self._stack) or "<module>", node.lineno, "http", name))

    @staticmethod
    def _call_shape(node: ast.Call) -> tuple[str | None, bool, bool]:
        data_type: str | None = None
        has_data_type = False
        has_kwargs = any(keyword.arg is None for keyword in node.keywords)
        for keyword in node.keywords:
            if keyword.arg == "data_type":
                has_data_type = True
                if isinstance(keyword.value, ast.Constant) and isinstance(keyword.value.value, str):
                    data_type = keyword.value.value
        return data_type, has_data_type, has_kwargs


def _matches(site: FetchSite, call: _CallSite) -> bool:
    return (
        site.path == call.path
        and site.function == call.function
        and (None in site.data_types or call.data_type in site.data_types)
    )


def find_violations(
    root: Path, sites: tuple[FetchSite, ...] = LEGACY_FETCH_SITES, *, check_http_manifest: bool = False,
) -> list[str]:
    # 静态扫描源码的采集入口，并与已登记的采集位置核对，报告越界调用和陈旧登记。
    violations: list[str] = []
    used: set[FetchSite] = set()
    direct_http_used: set[tuple[str, str, str]] = set()
    source_root = root / "src"
    for path in sorted(source_root.rglob("*.py")):
        relative = path.relative_to(root).as_posix()
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=relative)
        except (OSError, SyntaxError) as error:
            violations.append(f"{relative}: 无法解析：{error}")
            continue
        visitor = _CallVisitor(relative)
        visitor.visit(tree)
        for call in visitor.calls:
            if call.method == "http":
                key = (call.path, call.function, call.data_type or "")
                if key in DIRECT_HTTP_BOUNDARIES:
                    direct_http_used.add(key)
                else:
                    violations.append(f"{call.path}:{call.line} {call.function} 绕过公共取数执行器：{call.data_type}")
                continue
            if call.method == "gold_provider":
                if (call.path, call.function) != ("src/stock_robot/domains/gold/adapter.py", "GoldSourceAdapter._collect"):
                    violations.append(f"{call.path}:{call.line} {call.function} 绕过黄金来源适配器")
                continue
            if call.method == "fetch_result":
                if (call.path, call.function) not in ALLOWED_FETCH_RESULT_CALLS:
                    violations.append(
                        f"{call.path}:{call.line} {call.function} 调用 fetch_result() 未声明"
                    )
                continue
            matches = [site for site in sites if _matches(site, call)]
            if not matches:
                data_type = call.data_type or "<动态>"
                violations.append(
                    f"{call.path}:{call.line} {call.function} 新增未声明的 fetch(data_type={data_type})"
                )
            else:
                used.update(matches)
    for site in sites:
        if site not in used:
            violations.append(
                f"{site.path} 清单条目 {site.function} 已不存在，请更新迁移台账"
            )
    if check_http_manifest:
        for path, function, method in sorted(DIRECT_HTTP_BOUNDARIES.keys() - direct_http_used):
            violations.append(f"{path} 的 {function} 已不使用 {method}，请核对直连清单")
    return violations


def main() -> int:
    root = Path(__file__).resolve().parents[3]
    violations = find_violations(root, check_http_manifest=True)
    if not violations:
        print("数据取数入口检查通过")
        return 0
    for violation in violations:
        print(violation, file=sys.stderr)
    return 1
