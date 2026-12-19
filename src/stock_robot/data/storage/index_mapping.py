"""指数目录、名称解析与人工核验的 ETF 跟踪关系。"""
import csv
import logging
from copy import copy
from dataclasses import dataclass, replace
from pathlib import Path
from threading import Lock
from typing import Literal, cast

from stock_robot.core.paths import dataset_dir, runtime_path
from stock_robot.data.processing.global_index import GLOBAL_INDEX_MARKETS

IndexStyle = Literal["broad", "sector", "overseas", "strategy"]
INDEX_MARKETS = frozenset({"a-shares", "hk", "us", *GLOBAL_INDEX_MARKETS})
_DATA = dataset_dir()
_SOURCES = ("hsi", "cni", "csi1", "csi2", "sw", "nasdaq")
_DEFAULT_CATALOG_LOCK = Lock()


@dataclass
class IndexMappingEntry:
    symbol: str
    name: str
    index_style: IndexStyle
    market: str = "a-shares"
    provider: str = ""
    strategy_kind: str = ""
    aliases: tuple[str, ...] = ()
    source_url: str = ""
    price_symbol: str = ""
    base_index: str = "000300"
    identity: str = ""
    return_type: str = "price"
    series_code: str = ""
    capability: str = "unknown"
    verified_at: str | None = None

    @property
    def supported(self) -> bool:
        if self.market in GLOBAL_INDEX_MARKETS:
            return self.provider == "sina_global" and self.index_style == "overseas" and bool(self.price_symbol)
        return self.market in INDEX_MARKETS


_FileVersion = tuple[int, int, int, int] | None
_CatalogVersion = tuple[tuple[Path, _FileVersion], ...]
_default_catalog: tuple[
    _CatalogVersion, dict[str, IndexMappingEntry], dict[str, bool | float | None]
] | None = None


def _catalog_version(paths: tuple[Path, ...]) -> _CatalogVersion:
    versions = []
    for path in paths:
        try:
            stat = path.stat()
            version = (stat.st_mtime_ns, stat.st_ctime_ns, stat.st_size, stat.st_ino)
        except (FileNotFoundError, NotADirectoryError):
            version = None
        versions.append((path, version))
    return tuple(versions)


class IndexMapping:
    """从 CSV 加载目录；旧四列格式仍可读取。"""

    @staticmethod
    def bundled_path() -> Path:
        return _DATA / "index_mapping.csv"

    def __init__(self, csv_path: str | Path | None = None, *, snapshot_path: str | Path | None = None):
        self._csv_path = Path(csv_path) if csv_path is not None else self.bundled_path()
        self._mapping: dict[str, IndexMappingEntry] = {}
        self.catalog_status: dict[str, bool | float | None] = {
            'hsi_loaded': False, 'hsi_aliases_loaded': False, 'hsi_updated_at': None,
        }
        if snapshot_path is None and csv_path is None:
            self._load_default()
        else:
            self._load()
            if snapshot_path is not None:
                self._try_load_snapshot(Path(snapshot_path))

    def _load_default(self) -> None:
        # 按基础目录与多个市场快照的当前状态构建默认映射，并在来源变更时刷新。
        global _default_catalog
        base = Path.cwd() / ".stock_robot"
        snapshots = tuple(runtime_path(base, f"index-catalog-{source}.json") for source in _SOURCES)
        hsi = snapshots[0]
        aliases = hsi.with_suffix(".aliases.json")
        paths = (self._csv_path, *snapshots, aliases, hsi.with_suffix(".aliases.pending"))
        initial_status = self.catalog_status.copy()
        with _DEFAULT_CATALOG_LOCK:
            version = _catalog_version(paths)
            if _default_catalog is not None and _default_catalog[0] == version:
                _, mapping, status = _default_catalog
                self._mapping = {symbol: copy(entry) for symbol, entry in mapping.items()}
                self.catalog_status = status.copy()
                return

            # 发布可能跨主快照、别名和提交标记三个文件，读取前后都检查版本。
            for _ in range(2):
                self._mapping.clear()
                self.catalog_status = initial_status.copy()
                self._load()
                loaded = True
                for path in snapshots:
                    if path.exists() and not self._try_load_snapshot(path):
                        loaded = False
                if aliases.exists() and not self.catalog_status["hsi_aliases_loaded"]:
                    loaded = False
                current = _catalog_version(paths)
                if current == version:
                    if loaded:
                        _default_catalog = (
                            version,
                            {symbol: copy(entry) for symbol, entry in self._mapping.items()},
                            self.catalog_status.copy(),
                        )
                    return
                version = current

    def _try_load_snapshot(self, path: Path) -> bool:
        try:
            self._load_snapshot(path)
        except (OSError, ValueError, TypeError, KeyError) as error:
            logging.getLogger(__name__).warning("指数目录快照不可用：%s", error)
            return False
        return True

    def _load_snapshot(self, path: Path) -> None:
        # 将已验证的目录快照叠加到现有映射，并同步安装该批次的别名与市场标识。
        from stock_robot.data.providers.index_catalog_sources import (
            load_catalog_aliases,
            load_catalog_snapshot,
        )

        additions: dict[str, IndexMappingEntry] = {}
        items = load_catalog_snapshot(path)
        hsi = all(item.provider == 'hsi' and item.market == 'hk' for item in items)
        aliases = load_catalog_aliases(path, items) if hsi else None
        for item in items:
            if item.provider == "nasdaq":
                existing = self.lookup(item.code)
                if (existing and existing.provider == "nasdaq" and existing.verified_at
                        and item.identity == f"nasdaq:{existing.symbol}" and item.market == "us"
                        and item.return_type == existing.return_type
                        and item.name in (existing.name, *existing.aliases)):
                    additions[existing.symbol] = replace(existing, identity=item.identity)
                continue
            if item.provider == "hsi" and item.market != "hk":
                continue
            if item.provider not in ("hsi", "cni", "csi", "sw"):
                continue
            symbol = item.identity.upper()
            if symbol in self._mapping:
                existing = self._mapping[symbol]
                if existing.name == item.name and existing.provider == item.provider:
                    continue
                raise ValueError(f"指数身份重复：{symbol}")
            if symbol in additions:
                raise ValueError(f"指数身份重复：{symbol}")
            existing = self._mapping.get(item.code.upper())
            if (item.market == "unknown" and existing is not None
                    and existing.market == "a-shares" and existing.provider == item.provider
                    and item.name.casefold() in {value.casefold() for value in (existing.name, *existing.aliases)}):
                # 仅在现有已核验标的与编制方、代码、名称均一致时复用原路由。
                additions[symbol] = replace(existing, identity=item.identity)
                continue
            additions[symbol] = IndexMappingEntry(
                symbol=symbol, name=item.name, index_style="overseas" if item.market == "hk" else "broad",
                market=item.market, provider=item.provider, price_symbol=item.code, identity=item.identity,
                return_type=item.return_type, series_code=item.series_code,
                aliases=aliases.get(item.identity, ()) if aliases is not None else (),
            )
        self._mapping.update(additions)
        if hsi:
            self.catalog_status.update(hsi_loaded=True, hsi_aliases_loaded=aliases is not None,
                                       hsi_updated_at=path.stat().st_mtime)

    def _load(self):
        # 解析基础指数目录并建立代码映射，供快照补充和名称解析使用。
        with self._csv_path.open(encoding="utf-8-sig", newline="") as file:
            for row in csv.DictReader(file):
                symbol = row["symbol"].upper()
                style = row["index_style"]
                if style not in ("broad", "sector", "overseas", "strategy"):
                    raise ValueError(f"指数类别无效：{symbol} {style}")
                if symbol in self._mapping:
                    raise ValueError(f"指数代码重复：{symbol}")
                self._mapping[symbol] = IndexMappingEntry(
                    symbol=symbol, name=row["name"], index_style=cast(IndexStyle, style),
                    market=row.get("market") or "a-shares",
                    provider=row.get("provider") or "",
                    strategy_kind=row.get("strategy_kind") or "",
                    aliases=tuple(a.strip() for a in (row.get("aliases") or "").split("|") if a.strip()),
                    source_url=row.get("source_url") or "",
                    price_symbol=row.get("price_symbol") or symbol,
                    base_index=row.get("base_index") or "000300",
                    identity=f"nasdaq:{symbol}" if row.get("provider") == "nasdaq" and row.get("verified_at") else "",
                    return_type=row.get("return_type") or "price",
                    capability=row.get("capability") or "unknown",
                    verified_at=row.get("verified_at") or None,
                )

    def lookup(self, symbol: str) -> IndexMappingEntry | None:
        return self._mapping.get(symbol.upper())

    def entries(self) -> tuple[IndexMappingEntry, ...]:
        return tuple(self._mapping.values())

    def search(self, query: str = "") -> tuple[IndexMappingEntry, ...]:
        key = query.strip().casefold()
        return tuple(entry for entry in self.entries() if not key or any(
            key in value.casefold() for value in (entry.symbol, entry.identity, entry.name, *entry.aliases)
        ))

    def split_query(self, query: str) -> list[str]:
        """分隔多指数输入，保留目录中确切匹配的含空格别名。"""
        from stock_robot.core.symbols import index_match_key

        segments = [segment.strip() for segment in query.replace("，", ",").split(",") if segment.strip()]
        if all(len(segment.split()) == 1 for segment in segments):
            return segments
        exact = {index_match_key(value) for entry in self.entries()
                 for value in (entry.symbol, entry.name, *entry.aliases)}
        return [part for segment in segments
                for part in ([segment] if index_match_key(segment) in exact else segment.split())]

    def resolve_candidates(self, query: str) -> tuple[IndexMappingEntry, ...]:
        # 将名称和代码规范化后匹配目录，使用市场和指数家族区分可能重名的候选。
        import re

        from stock_robot.core.symbols import index_match_key, normalize_index_query

        normalized = normalize_index_query(query)
        key = index_match_key(query)
        def base_key(value: str) -> str:
            normalized_name = normalize_index_query(value)
            cleaned = re.sub(r"(?:净股息|净收益|总股息|总收益|全收益|毛股息)(?:累计)?(?:指数)?|\b(?:NTRI|TRI|NET TOTAL RETURN|TOTAL RETURN)\b", "", normalized_name)
            cleaned = re.sub(r"[()]", "", cleaned).strip().removesuffix("指数")
            return index_match_key(cleaned)

        def family_key(entry: IndexMappingEntry) -> tuple[str, str]:
            # 其他编制方的 series_code 可能表示整个目录，不能推断收益版本系列。
            return (entry.provider, entry.series_code if entry.provider == "hsi" and entry.series_code
                    else entry.identity or entry.symbol)

        query_base = base_key(query)
        if not key:
            return ()
        values = lambda entry: (entry.symbol, entry.identity, entry.name, *entry.aliases)
        matches = tuple(entry for entry in self.entries() if any(
            key == index_match_key(value) for value in values(entry) if value
        ))
        if not matches:
            # 所有版本均参与基名匹配，避免仅有总收益条目的其他系列被价格系列遮蔽。
            families = {family_key(entry) for entry in self.entries()
                        if query_base == base_key(entry.name)}
            matches = tuple(entry for entry in self.entries() if family_key(entry) in families)
        if not matches:
            matches = tuple(entry for entry in self.entries() if any(
                key in index_match_key(value) for value in values(entry) if value
            ))
        # 仅在目录中存在官方条目时将旧价格身份折叠为官方身份。
        legacy_hk = {"HSI": "00001.00", "HSCEI": "00014.00", "HSTECH": "02083.00"}
        distinct: dict[str, IndexMappingEntry] = {}
        for entry in matches:
            code = legacy_hk.get(entry.symbol)
            official = self.lookup(f"HSI:{code}") if code else None
            chosen = official or entry
            distinct.setdefault(chosen.symbol, chosen)
        matches = tuple(distinct.values())
        families = {family_key(entry) for entry in matches}
        if len(families) == 1 and len(matches) > 1:
            version = ("net_total_return" if any(word in normalized for word in
                       ("净收益", "净股息", "NTRI", "NET")) else
                       "gross_total_return" if any(word in normalized for word in
                       ("总收益", "全收益", "TRI", "TOTAL RETURN")) else "price")
            preferred = tuple(entry for entry in matches if entry.return_type == version)
            if preferred:
                matches = preferred
        return matches

    def resolve(self, query: str) -> IndexMappingEntry | None:
        matches = self.resolve_candidates(query)
        if len(matches) > 1:
            choices = "、".join(f"{entry.name}（{entry.symbol}）" for entry in matches)
            raise ValueError(f"匹配到多个指数，请选择具体代码：{choices}")
        return matches[0] if matches else None

    def __len__(self) -> int:
        return len(self._mapping)


@dataclass
class ETFMappingEntry:
    symbol: str
    name: str
    index_symbol: str
    source_url: str = ""


class ETFIndexMapping:
    """人工核验的 ETF 跟踪目录，不把基金代码当作指数代码。"""

    def __init__(self, csv_path: str | Path | None = None):
        path = Path(csv_path) if csv_path is not None else _DATA / "etf_index_mapping.csv"
        with path.open(encoding="utf-8-sig", newline="") as file:
            self._mapping = {row["symbol"]: ETFMappingEntry(**row) for row in csv.DictReader(file)}

    def lookup(self, symbol: str) -> ETFMappingEntry | None:
        from stock_robot.core.symbols import normalize_symbol

        return self._mapping.get(normalize_symbol(symbol))

    def entries(self) -> tuple[ETFMappingEntry, ...]:
        return tuple(self._mapping.values())
