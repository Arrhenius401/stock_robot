"""IMF 国际流动性月表。只取官方 World 黄金数量汇总，不自行拼接国家样本。"""
from __future__ import annotations

import calendar
import csv
import math
import re
from datetime import date, datetime
from io import StringIO
from itertools import pairwise

from stock_robot.data.collection_runtime import get as collection_get
from stock_robot.data.storage.source_files import SourceFileReceipt
from stock_robot.domains.gold.models import GoldObservation, GoldSeries

SOURCE = "IMF 国际流动性（IL）"
URL = "https://api.imf.org/external/sdmx/2.1/data/IMF.STA,IL/G001.RGV_REVS.FTO.M"
_PARSER = "imf-il-gold-volume-v1"
_IDENTITY = {
    "COUNTRY": "G001", "INDICATOR": "RGV_REVS", "UNIT": "FTO", "FREQUENCY": "M",
    "SCALE": "6", "IFS_FLAG": "true", "DERIVATION_TYPE": "O", "PUBLISHER": "IMF",
}


def _timestamp(raw: str, now: datetime) -> datetime:
    stamp = datetime.fromisoformat(raw)
    if stamp.utcoffset() is None or stamp > now:
        raise ValueError("IMF 数据集发布时间或更新时间无效")
    return stamp


def _parse(content: bytes, now: datetime, request_url: str) -> GoldSeries:
    reader = csv.DictReader(StringIO(content.decode("utf-8-sig")), strict=True)
    fields = reader.fieldnames or []
    required = {*_IDENTITY, "DATAFLOW", "TIME_PERIOD", "OBS_VALUE", "PUBLICATION_DATE", "UPDATE_DATE"}
    if len(set(fields)) != len(fields) or not required.issubset(fields):
        raise ValueError("IMF 黄金数量月表缺少必要字段或列名重复")

    by_month: dict[date, float] = {}
    versions: set[tuple[str, str, str]] = set()
    for row in reader:
        if None in row or None in row.values() or any(row[key] != value for key, value in _IDENTITY.items()):
            raise ValueError("IMF 黄金汇总地区、数量口径、单位或来源不符")
        if not re.fullmatch(r"IMF\.STA:IL\(\d+(?:\.\d+)*\)", row["DATAFLOW"]):
            raise ValueError("IMF 国际流动性数据集身份不符")
        versions.add((row["DATAFLOW"], row["PUBLICATION_DATE"], row["UPDATE_DATE"]))
        period = re.fullmatch(r"(\d{4})-M(0[1-9]|1[0-2])", row["TIME_PERIOD"])
        if not period:
            raise ValueError("IMF 黄金观察月份无效")
        year, month = map(int, period.groups())
        day = date(year, month, calendar.monthrange(year, month)[1])
        if year < now.year - 2 or day > now.date() or day in by_month:
            raise ValueError("IMF 黄金观察月份超出请求区间或重复")
        # 中国同月 IL 与 IRFCL 均直接返回 78300000 金衡盎司（2026-10），
        # SCALE=6 是展示尺度。OBS_VALUE 不能再乘一百万，也不接受估值换算。
        ounces = float(row["OBS_VALUE"])
        if not math.isfinite(ounces) or ounces <= 0:
            raise ValueError("IMF 黄金数量缺失或无效")
        by_month[day] = ounces / 10000

    if len(versions) != 1:
        raise ValueError("IMF 黄金数量序列为空或混用了不同发布批次")
    (flow, published, updated), = versions
    published_at = _timestamp(published, now)
    _timestamp(updated, now)
    days = sorted(by_month)
    if days[0] != date(now.year - 2, 1, 31) or any(
        (b.year - a.year) * 12 + b.month - a.month != 1 for a, b in pairwise(days)
    ):
        raise ValueError("IMF 黄金数量月表起点缺失或中间断月")

    # 响应仅在内存解析，随黄金缓存一次保存可追溯的原件凭据和该批次全部月值。
    receipt = SourceFileReceipt.from_content(content)
    return GoldSeries(
        key="global_reserves", name="全球已披露官方黄金持有量", source=SOURCE, source_url=URL,
        frequency="monthly", unit="万盎司", fetched_at=now, published_at=published_at, parser=_PARSER,
        observations=[GoldObservation(observation_date=day, value=by_month[day]) for day in days],
        notes=[
            "IMF 世界汇总按已披露的月末金衡盎司数量统计，存量变化不等同于净购金。",
            "发布和更新时间为数据集批次时间，历史月值可能修订。",
        ],
        metadata={
            "request_url": request_url, "flow": flow, "dimensions": _IDENTITY.copy(),
            "publication_date": published, "update_date": updated,
            "coverage": {"area": "G001 (World)", "start": days[0].isoformat(),
                         "end": days[-1].isoformat(), "months": len(days)},
            "source_file": {"url": request_url, "sha256": receipt.sha256, "bytes": receipt.size,
                            "parser": _PARSER, "rows": len(days), "fetched_at": now.isoformat()},
        },
    )


def verified_identity(series: GoldSeries) -> bool:
    """读取缓存时再次核对统计范围、原件凭据和发布批次。"""
    meta = series.metadata
    receipt = meta.get("source_file")
    if (series.source_url != URL or series.parser != _PARSER or meta.get("dimensions") != _IDENTITY
            or series.published_at is None or not isinstance(receipt, dict)
            or receipt.get("rows") != len(series.observations)
            or not re.fullmatch("[a-f0-9]{64}", str(receipt.get("sha256")))):
        return False
    try:
        _timestamp(meta["update_date"], series.fetched_at)
        return _timestamp(meta["publication_date"], series.fetched_at) == series.published_at
    except (ValueError, TypeError, KeyError):
        return False


def fetch_reserves(now: datetime, history_dir: str | None = None) -> GoldSeries:
    """返回自前年一月至最新披露月份的全球储备数量，保留上层统一的缓存和失败策略。"""
    if now.utcoffset() is None:
        raise ValueError("IMF 黄金数量采集需要带时区的时间")
    # 2.1 响应比同键的 3.0 表额外包含数据集发布及修订时间。每次全窗重取以接收修订。
    request_url = f"{URL}?startPeriod={now.year - 2}-01"
    response = collection_get(request_url, headers={"Accept": "application/vnd.sdmx.data+csv;version=2.0.0"},
                              timeout=(4, 12))
    response.raise_for_status()
    try:
        return _parse(response.content, now, request_url)
    except csv.Error as exc:
        raise ValueError("IMF 黄金数量月表格式无效") from exc
