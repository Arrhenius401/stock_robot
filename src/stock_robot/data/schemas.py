from datetime import date, datetime
from datetime import date as DateType
from enum import StrEnum
from typing import Any, Literal

from pydantic import BaseModel, Field, PrivateAttr, ValidationInfo, field_validator


class SufficiencyLevel(StrEnum):
    SUFFICIENT = "sufficient"
    PARTIAL = "partial"
    INSUFFICIENT = "insufficient"


class DimensionSufficiency(BaseModel):
    """单个维度的数据充足状态"""
    level: SufficiencyLevel
    reason: str = ""
    sample_count: int = 0
    score_weight: float = 1.0  # sufficient=1.0, partial=0.5, insufficient=0.0


def _insufficient_dimension(reason: str) -> DimensionSufficiency:
    """未采集维度的默认充足状态"""
    return DimensionSufficiency(
        level=SufficiencyLevel.INSUFFICIENT, reason=reason,
        sample_count=0, score_weight=0.0,
    )


class DataSufficiency(BaseModel):
    """五个维度的充足状态汇总 — 各维度默认"未采集"，由充实器逐步填充"""
    price: DimensionSufficiency = Field(default_factory=lambda: _insufficient_dimension("行情未采集"))
    financial: DimensionSufficiency = Field(default_factory=lambda: _insufficient_dimension("财务未采集"))
    valuation: DimensionSufficiency = Field(default_factory=lambda: _insufficient_dimension("估值未采集"))
    industry: DimensionSufficiency = Field(default_factory=lambda: _insufficient_dimension("行业未采集"))
    sentiment: DimensionSufficiency = Field(default_factory=lambda: _insufficient_dimension("舆情未采集"))


class DailyValuationPoint(BaseModel):
    """日频估值单点"""
    trade_date: date
    close: float | None = None
    pe: float | None = None
    pb: float | None = None
    ps: float | None = None


class ValuationHistorySummary(BaseModel):
    """单个估值指标的同源历史统计，不以其他来源快照作为分位参照。"""
    source: str = ""
    sample_count: int = 0
    start: date | None = None
    as_of: date | None = None
    reference: float | None = None
    median: float | None = None
    high: float | None = None
    low: float | None = None
    reason: str = ""


class EnrichedValuation(BaseModel):
    """充实后的估值数据 — 日频 PE/PB/PS 序列"""
    daily_points: list[DailyValuationPoint] = Field(default_factory=list)
    pe_percentile: float | None = None
    pb_percentile: float | None = None
    pe_zone: str = ""           # "低估" / "中性" / "高估"
    pe_median: float | None = None
    pe_high: float | None = None
    pe_low: float | None = None
    validated: bool = False  # 是否经实测 PE 锚定校验
    pe_history_summary: ValuationHistorySummary = Field(default_factory=ValuationHistorySummary)
    pb_history_summary: ValuationHistorySummary = Field(default_factory=ValuationHistorySummary)


class PeerComparison(BaseModel):
    """同行对比单家公司"""
    symbol: str
    name: str = ""
    market_cap: float | None = None
    pe_ttm: float | None = None
    pb: float | None = None
    gross_margin: float | None = None
    net_margin: float | None = None
    roe: float | None = None


class EnrichedIndustry(BaseModel):
    """充实后的行业数据"""
    peer_count: int = 0
    top_peers: list[PeerComparison] = Field(default_factory=list)
    industry_median_pe: float | None = None
    industry_median_pb: float | None = None
    industry_median_gross_margin: float | None = None
    industry_median_net_margin: float | None = None
    target_pe_premium: float | None = None      # 正数=溢价，负数=折价
    target_market_cap_rank: int | None = None
    target_pe_percentile: float | None = None
    target_pb_percentile: float | None = None
    peer_pe_sample: int = 0
    peer_pb_sample: int = 0
    comparison: dict[str, Any] = Field(default_factory=dict)


class RawSentimentItem(BaseModel):
    """舆情原始条目"""
    title: str
    source: str  # "news" 或 "announcement"
    publish_date: date
    content: str = ""
    url: str = ""
    media: str = ""


class RawSentimentData(BaseModel):
    """采集层输出的舆情原始数据"""
    symbol: str
    fetch_date: date
    items: list[RawSentimentItem] = Field(default_factory=list)
    _from_stale_cache: bool = PrivateAttr(default=False)


class SentimentItem(BaseModel):
    """LLM 标注后的舆情条目"""
    title: str
    summary: str
    tendency: str  # "positive" / "neutral" / "negative"
    severity: str  # "minor" / "moderate" / "major"
    event_type: str = ""
    source: str = ""
    item_id: str = ""
    related: bool | None = None
    assessable: bool | None = None
    evidence: str = ""
    publish_date: "date | None" = None
    url: str = ""


class EnrichedSentiment(BaseModel):
    """充实后的舆情数据"""
    total_count: int = 0
    positive_count: int = 0
    neutral_count: int = 0
    negative_count: int = 0
    major_events: list[SentimentItem] = Field(default_factory=list)
    all_items: list[SentimentItem] = Field(default_factory=list)
    assessment_status: Literal["legacy", "complete", "failed", "unavailable"] = "legacy"
    assessment_reason: str = ""
    evaluated_count: int = 0
    window_start: "date | None" = None
    window_end: "date | None" = None
    risk_score: float | None = None


class FinancialData(BaseModel):
    """单期财务数据"""
    _data_source: str = PrivateAttr(default="")
    symbol: str
    fiscal_quarter: date
    revenue: float | None = None
    net_profit: float | None = None
    deducted_net_profit: float | None = None  # 扣非净利润
    net_margin: float | None = None  # 源披露净利率
    net_margin_basis: str = ""  # 空值表示旧缓存尚未核实此字段
    total_assets: float | None = None
    total_equity: float | None = None
    common_equity: float | None = None  # 普通股东权益（剔除永续债/优先股），PB 口径对齐市场惯例
    operating_cash_flow: float | None = None
    capital_expenditure: float | None = None
    free_cash_flow: float | None = None
    operating_cash_flow_per_share: float | None = None
    roe: float | None = None
    gross_margin: float | None = None
    gross_margin_basis: str = ""  # 派生毛利率的计算口径；旧缓存及直接披露值默认为空
    basic_eps: float | None = None  # 基本每股收益，用于总股本反推
    # 趋势专用口径；旧缓存缺失时保持未知，不凭市场或日期补造。
    period_start: "date | None" = None
    period_basis: Literal["unknown", "cumulative", "single"] = "unknown"
    reporting_basis: str = ""
    # 源币种按同期目录优先；旧缓存缺证据时仍保持未知。
    amount_currency_verified: bool = False
    amount_currency_reason: str = ""
    reported_revenue: float | None = None
    reported_revenue_ttm: float | None = None
    reported_revenue_basis: str = ""
    reported_revenue_source: str = ""
    reported_revenue_period: str = ""
    reported_annual_roe: float | None = None
    reported_annual_roe_period: "date | None" = None
    reported_annual_roe_source: str = ""
    report_currency: str = ""
    disclosure_currency: str = ""
    display_currency: str = ""  # 仅分析/展示副本填写，不改写源币种
    amount_unit: str = ""  # currency / million_currency / billion_currency；未知单位不能折算
    revenue_basis: str = ""
    cash_flow_basis: Literal["unknown", "reported", "estimated"] = "unknown"
    cash_flow_period_start: "date | None" = None
    # 显式持久化来源，不依赖不会进入 model_dump 的 _data_source。
    financial_source: str = ""
    disclosed_on: date | None = None
    version_on: date | None = None
    parent_equity: float | None = None
    field_sources: dict[str, str] = Field(default_factory=dict)
    field_positions: dict[str, dict[str, str]] = Field(default_factory=dict)
    # 精度与业务等效位置分离；旧缓存缺证据，不能升级为原生精度。
    field_precision: dict[str, Literal["source_native", "rounded", "estimated", "unknown"]] = Field(default_factory=dict)
    reported_metrics: dict[str, float] = Field(default_factory=dict)
    precision_version: int = 0
    financial_selection_status: Literal["unknown", "complete", "partial"] = "unknown"
    financial_selection_note: str = ""

    @field_validator("report_currency", "disclosure_currency", mode="before")
    @classmethod
    def normalize_report_currency(cls, value: Any) -> str:
        """只规范明确的币种标识，不将占位或市场信息当作币种。"""
        if not isinstance(value, str):
            return ""
        code = {"人民币": "CNY", "人民币元": "CNY", "港币": "HKD", "港元": "HKD", "美元": "USD"}.get(
            value.strip(), value.strip().upper())
        return code if len(code) == 3 and code.isascii() and code.isalpha() and code not in {"NAN", "XXX"} else ""

    @field_validator("report_currency")
    @classmethod
    def require_hk_amount_evidence(cls, value: str, info: ValidationInfo) -> str:
        """旧港股缓存的目录币种不能恢复为已核实的金额币种；A 股保持兼容。"""
        if str(info.data.get("symbol", "")).endswith(".HK") and not info.data.get("amount_currency_verified"):
            return ""
        return value

    @field_validator("gross_margin_basis")
    @classmethod
    def remove_legacy_hk_conversion_claim(cls, value: str, info: ValidationInfo) -> str:
        """旧缓存仍可能保存旧版毛利率说明，读取时移除无证据的断言。"""
        if str(info.data.get("symbol", "")).endswith(".HK") and value.endswith("；未换汇"):
            return value.removesuffix("；未换汇") + "；不推断上游换汇情况"
        return value


class PriceData(BaseModel):
    """日线行情数据"""
    _data_source: str = PrivateAttr(default="")
    symbol: str
    trade_date: date
    open: float = Field(ge=0)
    high: float = Field(ge=0)
    low: float = Field(ge=0)
    close: float = Field(ge=0)
    volume: int = Field(ge=0)
    change_pct: float | None = None  # 涨跌幅 %


class ValuationData(BaseModel):
    """估值指标"""
    _data_source: str = PrivateAttr(default="")
    symbol: str
    date: date
    pe_ttm: float | None = None
    pb: float | None = None
    ps_ttm: float | None = None
    pe_as_of: "date | None" = None
    pb_as_of: "date | None" = None
    ps_as_of: "date | None" = None
    pe_source: str = ""
    pb_source: str = ""
    history_metric_sources: dict[str, str] = Field(default_factory=dict)
    ps_source: str = ""
    dividend_yield: float | None = None
    dividend_yield_as_of: "date | None" = None
    dividend_yield_source: str = ""
    dividend_yield_basis: str = ""
    dividend_yield_missing_reason: str = ""
    total_shares: float | None = None
    total_shares_as_of: "date | None" = None
    total_shares_source: str = ""
    market_cap: float | None = None
    market_cap_as_of: "date | None" = None
    market_cap_source: str = ""
    market_cap_currency: str = ""
    pe_history: dict[DateType, float] = Field(default_factory=dict)
    pb_history: dict[DateType, float] = Field(default_factory=dict)
    history_source: str = ""
    listing_date: "date | None" = None
    observed_valuation_dates: list[DateType] = Field(default_factory=list)
    history_window_days: int = 365
    history_window_label: str = "近一年"
    extended_pe_history: dict[DateType, float] = Field(default_factory=dict)
    extended_pb_history: dict[DateType, float] = Field(default_factory=dict)
    valuation_notes: list[str] = Field(default_factory=list)
    cache_degraded: bool = False  # 请求失败导致的残缺结果，仅短 TTL 缓存
    failed_components: list[Literal["snapshot", "comparison", "pe_history", "pb_history"]] = Field(
        default_factory=list)  # 区分接口故障和来源明确无值，避免错误复活旧指标


class PeerBasicInfo(BaseModel):
    """同行公司基础信息"""
    symbol: str
    name: str = ""
    market_cap: float | None = None
    pe_ttm: float | None = None
    pb: float | None = None


class IndustryData(BaseModel):
    """行业分类与同行业公司"""
    _data_source: str = PrivateAttr(default="")
    symbol: str
    industry: str
    sector: str
    peers: list[str] = Field(default_factory=list)
    # 与 peers 一一对应的公司名称；旧快照缺失时允许前端仅展示代码。
    peer_names: dict[str, str] = Field(default_factory=dict)
    peer_scope: str = ""  # "申万二级" / "申万一级"；空值表示仅有展示级行业信息
    peer_industry: str = ""
    resolved_sw_level1: str = ""
    resolved_sw_level2: str = ""
    # 新增：头部同行详细数据
    top_peers: list[PeerBasicInfo] = Field(default_factory=list)
    comparison_ready: bool = False
    comparison_snapshot: dict[str, Any] = Field(default_factory=dict)
    # 采集层扩展字段（不参与序列化）
    _target_mcap: float | None = PrivateAttr(default=None)
    _target_rank: int | None = PrivateAttr(default=None)
    _peer_valuations: dict[str, PeerBasicInfo] = PrivateAttr(default_factory=dict)
    _target_pe: float | None = PrivateAttr(default=None)
    _target_pb: float | None = PrivateAttr(default=None)
    _data_date: str = PrivateAttr(default="")
    _comparison_deadline: float | None = PrivateAttr(default=None)


class HKNewsLink(BaseModel):
    """关键词候选新闻的可追溯来源。"""
    media: str
    url: str


class HKNewsItem(BaseModel):
    """不附带情绪标签的港股新闻候选。"""
    title: str
    source: str = "news"
    type: str = ""
    published_at: datetime
    links: list[HKNewsLink] = Field(default_factory=list)
    content: str = ""


class HKNewsSnapshot(BaseModel):
    """持久化关键词检索快照，空结果与查询失败分别表达。"""
    fetched_at: datetime
    queries: list[str] = Field(default_factory=list)
    query_errors: list[str] = Field(default_factory=list)
    candidate_count: int = 0
    limit_reached: bool = False
    items: list[HKNewsItem] = Field(default_factory=list)


class NewsData(BaseModel):
    """新闻舆情数据"""
    _data_source: str = PrivateAttr(default="")
    symbol: str
    date: date
    headlines: list[str] = Field(default_factory=list)
    index_items: list[dict[str, Any]] = Field(default_factory=list)
    announcement_items: list[dict[str, Any]] = Field(default_factory=list)
    hk_news: HKNewsSnapshot | None = None
    _raw_sentiment: RawSentimentData | None = PrivateAttr(default=None)
    _from_stale_cache: bool = PrivateAttr(default=False)


class AnalysisResult(BaseModel):
    """分析模块输出 — 统一结构"""
    dimension: Literal[
        "financial", "technical", "valuation", "industry", "sentiment",
        "index_technical", "index_valuation", "index_capital_flow",
        "index_macro", "index_sentiment", "index_strategy", "index_performance",
    ]
    status: Literal["ok", "partial", "unavailable"]
    summary: str
    metrics: dict[str, Any] = Field(default_factory=dict)
    charts: list[str] = Field(default_factory=list)

    # 新增：量化打分
    score: float | None = None
    score_detail: str = ""
    risk_flags: list[str] = Field(default_factory=list)

    # 新增 — 行业特定说明
    industry_note: str = ""


ResultState = Literal["complete", "partial", "empty", "not_applicable", "failed", "unknown"]


class DataCollectionRecord(BaseModel):
    """采集出处与时效，旧缓存未知值保持空缺。"""
    source: str = ""
    collected_at: datetime | None = None
    cache_status: Literal["live", "cache", "stale", "unknown"] = "unknown"
    error_kind: str = ""
    error_message: str = ""
    cache_state: Literal["complete", "degraded", "not_applicable", "unknown"] = "unknown"
    result_state: ResultState = "unknown"
    sources: list[dict[str, Any]] = Field(default_factory=list)


class DataReference(BaseModel):
    """独立历史参考，不回填当前事实，不进入充实器、评分或交易信号。"""
    data_type: Literal["financial", "price", "news"]
    record: DataCollectionRecord
    financial_data: list[FinancialData] = Field(default_factory=list)
    price_data: list[PriceData] = Field(default_factory=list)
    news_data: NewsData | None = None
    reason: str = ""


class AnalysisContext(BaseModel):
    """分析上下文 — 管道中传递的完整数据容器"""
    symbol: str
    name: str
    market: str = "a-shares"
    currency_conversion: dict[str, Any] = Field(default_factory=dict)
    identity_status: Literal["confirmed", "probable", "unconfirmed"] | None = None
    # 历史直接构造上下文保持旧语义；正式管道按配置显式覆盖。
    extra_analysis_enabled: bool = True
    financial_data: list[FinancialData] | None = None
    price_data: list[PriceData] | None = None
    valuation_data: ValuationData | None = None  # 只存当日单时点，日频序列走 enriched_valuation
    industry_data: IndustryData | None = None
    news_data: NewsData | None = None
    collected_at: datetime = Field(default_factory=lambda: datetime.now().astimezone())
    collection_records: dict[str, DataCollectionRecord] = Field(default_factory=dict)
    reference_data: dict[str, DataReference] = Field(default_factory=dict)
    # 停牌与业绩延期分别保留公告日、原文链接等证据，不能拿新闻发布时间代替。
    hk_disclosures: dict[str, dict[str, str]] = Field(default_factory=dict)

    # 采集层 — 舆情原始数据
    raw_sentiment: RawSentimentData | None = None

    # 充实层产出 — 各维度默认"未采集"，由充实器逐步填充
    sufficiency: DataSufficiency = Field(default_factory=DataSufficiency)
    enriched_valuation: EnrichedValuation | None = None
    enriched_industry: EnrichedIndustry | None = None
    enriched_sentiment: EnrichedSentiment | None = None
    stock_scoring_config: dict[str, Any] | None = None
    financial_scoring_facts: dict[str, Any] = Field(default_factory=dict)
    financial_special: dict[str, Any] = Field(default_factory=dict)
    # 新版由额外分析流程启用；历史上下文仍走旧解读契约。
    commentary_version: int = 1
    business_profile: dict[str, Any] = Field(default_factory=dict)
    # 报价只用于基础概况，不覆盖日线、财务分母或评分。
    current_quote: dict[str, Any] = Field(default_factory=dict)

    # 新增 — 行业分类信息
    sw_industry: str = ""
    sw_industry_level2: str = ""
    style_category: str = ""

    # 大盘环境快照（由 IndexContextEnricher 填充）
    market_environment: dict | None = None


# ============================================================
# 指数分析数据模型
# ============================================================

class AnalysisTarget(BaseModel):
    """描述"分析什么"的值对象，不含业务数据"""
    target_type: Literal["stock", "index"]
    symbol: str
    name: str
    market: str = "a-shares"
    index_style: Literal["broad", "sector", "overseas", "strategy"] | None = None
    requested_instrument: dict[str, Any] | None = None
    official_index_code: str | None = None
    return_type: str = "price"


class IndexDividendPoints(BaseModel):
    """指定区间内逐交易日核验的累计股息点数。"""
    start_date: date
    end_date: date
    trading_days: int = Field(gt=0)
    points: float = Field(ge=0, allow_inf_nan=False)


class IndexPriceData(PriceData):
    """指数日线行情（继承 PriceData 的 OHLCV 字段）"""
    turnover: float | None = None
    dividend_points_12m: IndexDividendPoints | None = None
    change_pct: float | None = None


class IndexClosePriceData(BaseModel):
    """只有收盘价的指数记录，不构造未披露的 OHLC。"""
    _data_source: str = PrivateAttr(default="")
    symbol: str
    trade_date: date
    close: float = Field(ge=0)
    dividend_points_12m: IndexDividendPoints | None = None
    change_pct: float | None = None


class IndexRangePriceData(IndexClosePriceData):
    """官方披露日高、日低与收盘点位，开盘点位未知。"""
    high: float = Field(gt=0)
    low: float = Field(gt=0)


class IndexValuationData(BaseModel):
    """指数估值快照"""
    symbol: str
    date: date
    pe_ttm: float | None = None
    pe_ntm: float | None = None
    pb: float | None = None
    pe_percentile: float | None = None
    pb_percentile: float | None = None
    dividend_yield: float | None = None
    percentile_lookback_years: int = 5
    percentile_sample_start: "date | None" = None
    percentile_sample_end: "date | None" = None
    valuation_valid: bool = True
    pe_snapshot: float | None = None  # 单张未声明 TTM 的 PE，不进入滚动 PE 历史
    pe_as_of: "date | None" = None
    pb_as_of: "date | None" = None
    pe_snapshot_as_of: "date | None" = None
    pe_snapshot_period: str = ""  # 月频来源仅披露年月时，不推断具体交易日
    pe_snapshot_basis: str = ""
    pe_snapshot_source_url: str = ""
    pe_basis: str = ""
    pb_basis: str = ""
    pe_source_url: str = ""
    pb_source_url: str = ""
    pe_sample_count: int = 0
    pb_sample_count: int = 0
    monthly_pe: "dict[date, float]" = Field(default_factory=dict)
    monthly_pb: "dict[date, float]" = Field(default_factory=dict)
    monthly_dividend_yield: "dict[date, float]" = Field(default_factory=dict)
    monthly_valuation_source: str = ""
    monthly_pe_source: str = ""
    valuation_notes: list[str] = Field(default_factory=list)
    external_evidence: dict[str, dict[str, str]] = Field(default_factory=dict)


class CapitalFlowData(BaseModel):
    """资金流向"""
    symbol: str
    date: date
    north_bound: float | None = None
    main_net_inflow: float | None = None
    margin_balance: float | None = None
    margin_date: str = ""
    margin_change: float | None = None
    southbound_sh_yi: float | None = None
    southbound_sz_yi: float | None = None
    notes: list[str] = Field(default_factory=list)


class MacroContext(BaseModel):
    """宏观经济指标上下文"""
    _data_source: str = PrivateAttr(default="")
    symbol: str
    fetch_date: date
    shibor_3m: float | None = None
    hibor_1m: float | None = None
    hk_base_rate: float | None = None
    hk_closing_balance_million: float | None = None
    us_cpi_yoy: float | None = None
    us_10y_yield: float | None = None
    cpi_yoy: float | None = None
    pmi: float | None = None
    usd_cny: float | None = None
    indicator_dates: dict[str, str] = Field(default_factory=dict)
    local_evidence: list[dict[str, str | float]] = Field(default_factory=list)
    notes: list[str] = Field(default_factory=list)
    shibor_percentile: float | None = None
    pmi_percentile: float | None = None


class AnnualFinancialSnapshot(BaseModel):
    """公告已知的年度数据，现金金额为元，市值和价格有独立采样日。"""
    report_date: date
    available_date: date
    operating_cash_flow: float | None = None
    capital_expenditure: float | None = None
    net_profit: float | None = None
    market_cap: float | None = None
    total_debt: float | None = None  # 参考企业价值口径采用报表总负债
    cash: float | None = None
    dividend_per_share: float | None = None
    close_price: float | None = None
    market_cap_date: "date | None" = None


class ConstituentSnapshot(BaseModel):
    """官方成分及百分数权重，不将缺失样本重新归一为完整指数。"""
    symbol: str
    name: str = ""
    weight: float
    industry: str | None = None
    annual_financials: list[AnnualFinancialSnapshot] = Field(default_factory=list)


class StrategySnapshot(BaseModel):
    """策略采样快照，缺失项与采样口径随报告保存。"""
    source: str
    as_of: date
    weight_as_of: "date | None" = None
    members: list[ConstituentSnapshot] = Field(default_factory=list)
    coverage: dict[str, float] = Field(default_factory=dict)
    errors: list[str] = Field(default_factory=list)
    strategy_kind: str = ""


class IndexAnalysisContext(BaseModel):
    """指数分析上下文 — 管道的核心数据容器"""
    target: AnalysisTarget
    extra_analysis_enabled: bool = True
    collection_records: dict[str, DataCollectionRecord] = Field(default_factory=dict)
    price_data: list[IndexPriceData | IndexRangePriceData | IndexClosePriceData] = Field(default_factory=list)
    valuation_data: IndexValuationData | None = None
    capital_flow: CapitalFlowData | None = None
    macro: MacroContext | None = None
    news_items: list[dict[str, Any]] = Field(default_factory=list)
    raw_sentiment: RawSentimentData | None = None
    sufficiency: DataSufficiency | None = None
    enriched_sentiment: EnrichedSentiment | None = None
    risk_flags: list[str] = Field(default_factory=list)
    strategy_data: StrategySnapshot | None = None
    benchmark_prices: list[IndexPriceData] = Field(default_factory=list)
    etf_prices: list[IndexPriceData] = Field(default_factory=list)
    requested_instrument: dict[str, Any] | None = None


class IndexReport(BaseModel):
    """指数分析报告"""
    objective_report: dict[str, Any] | None = None
    code: str
    analysis_mode: Literal["objective", "extra"] = "extra"
    name: str
    date: date
    overview: dict
    section_technical: dict
    section_valuation: dict
    section_capital: dict
    section_macro: dict | None
    section_sentiment: dict
    section_strategy: dict | None = None
    section_performance: dict | None = None
    requested_instrument: dict[str, Any] | None = None

    tag_technical: Literal["bull", "shake", "bear"] | None
    tag_valuation: Literal["undervalued", "neutral", "overvalued", "invalid"] | None
    tag_capital: Literal["positive", "neutral", "negative"] | None
    tag_macro: Literal["positive", "neutral", "negative", "na"] | None
    tag_sentiment: Literal["positive", "neutral", "negative"] | None

    composite_comment: str
    position_coeff: float | None

    risk_list: list[str]
    visible_sections: set[str]
    market: str | None = None
    index_style: str | None = None
    index_profile: dict[str, Any] | None = None
    index_research: dict[str, Any] | None = None
    report_version: int = 1  # 新报告使用版本2，历史结构继续兼容
    generated_at: str = ""
    data_quality: dict[str, Any] = Field(default_factory=dict)
    commentary: str = ""
    commentary_status: str = "disabled"
    commentary_retry_id: str | None = None
    disclaimer: list[str] = Field(default_factory=list)
