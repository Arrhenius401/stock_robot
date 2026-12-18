"""股票代码工具 — 标准化、校验、名称解析"""
import logging
import re
from datetime import datetime
from typing import Any

from stock_robot.core.retry import retry_on_network_error
from stock_robot.data.collection_state import ValueResult, make_record

logger = logging.getLogger(__name__)

# 美股代码：字母开头，允许 1–2 位字母数字类别后缀（BRK.B / BRK-B）。
_US_SYMBOL_PATTERN = re.compile(r"^[A-Z][A-Z0-9]{0,9}(?:[.-][A-Z0-9]{1,2})?$")
_US_SUFFIX = ".US"


@retry_on_network_error()
def _ak_code_name():
    import akshare as ak
    return ak.stock_info_a_code_name()


def _extract_prefix_and_digits(raw: str) -> tuple[str, str]:
    """从原始输入中提取市场前缀和数字代码"""
    m = re.match(r"^(sh|sz|SH|SZ)?(\d+)$", raw.strip())
    if m is None:
        return "", ""
    return (m.group(1) or "").lower(), m.group(2)


def _hk_digits(raw: str) -> str:
    matched = re.fullmatch(r"(?i)(?:hk)?(\d{5})(?:\.hk)?", raw.strip())
    return matched.group(1) if matched else ""


def _strip_us_suffix(raw: str) -> str:
    return raw.strip().upper().removesuffix(_US_SUFFIX)


def _is_us_symbol_value(value: str) -> bool:
    """已大写、已去 .US 的代码是否为美股代码；纯数字永不识别为美股。"""
    if not value or len(value) > 12 or value.isdigit():
        return False
    return bool(_US_SYMBOL_PATTERN.fullmatch(value))


def is_us_symbol(raw: str) -> bool:
    """是否为可直接分析的美股代码；A 股、港股与纯数字代码返回 False。"""
    value = _strip_us_suffix(raw)
    if _hk_digits(value):
        return False
    _prefix, digits = _extract_prefix_and_digits(value)
    if digits:
        return False
    return _is_us_symbol_value(value)


def normalize_us_symbol(raw: str) -> str:
    """美股代码统一大写并去 .US；单字母类别股用点号（BRK-B → BRK.B）。"""
    value = _strip_us_suffix(raw)
    if not _is_us_symbol_value(value):
        raise ValueError(f"无效的美股代码: {raw}")
    # 仅单字母类别后缀归一为点号，避免误改普通连字符代码。
    if re.fullmatch(r"[A-Z][A-Z0-9]{0,9}-[A-Z]", value):
        value = value.replace("-", ".", 1)
    return value


def symbol_market(symbol: str) -> str:
    """返回已校验个股代码的市场标识。"""
    if _hk_digits(symbol):
        return "hk"
    if is_us_symbol(symbol):
        return "us"
    return "a-shares"


def _code_to_market(code: str) -> str:
    """根据代码首位判断所属交易所"""
    first = code[0]
    if first in ("6", "8"):
        return "sh"
    elif first in ("0", "3"):
        return "sz"
    return ""


def normalize_symbol(raw: str) -> str:
    """清理前缀并补零到 6 位；港股与美股保持各自市场格式。"""
    hk_code = _hk_digits(raw)
    if hk_code:
        return f"{hk_code}.HK"
    if is_us_symbol(raw):
        return normalize_us_symbol(raw)
    cleaned = re.sub(r"^(sh|sz|SH|SZ)", "", raw.strip())
    return cleaned.zfill(6)


def validate_symbol(symbol: str) -> bool:
    """校验 A 股/港股代码格式，前缀与代码交易所必须一致。"""
    if _hk_digits(symbol):
        return True
    prefix, digits = _extract_prefix_and_digits(symbol)
    if len(digits) < 5:
        return False
    code = digits.zfill(6)
    if not re.match(r"^\d{6}$", code):
        return False
    first = code[0]
    if first not in ("0", "3", "6", "8"):
        return False
    if prefix:
        expected = _code_to_market(code)
        if prefix != expected:
            return False
    return True


def validate_analyze_symbol(symbol: str) -> bool:
    """分析入口：A 股/港股沿用原校验，字母代码按美股校验。"""
    return validate_symbol(symbol) or is_us_symbol(symbol)


def resolve_name_result(symbol: str) -> ValueResult[str]:
    """解析名称并保留来源和安全诊断。"""
    market = symbol_market(symbol)
    if market == "us":
        from stock_robot.data.providers.us_stock import us_name_result

        return us_name_result(normalize_us_symbol(symbol))
    if market == "hk":
        code = normalize_symbol(symbol).removesuffix(".HK")
        try:
            from stock_robot.data.providers.hk_alternatives import tencent_snapshot

            name = str(tencent_snapshot(code).get("name") or "").strip()
            if name:
                return ValueResult(name, make_record(
                    "腾讯港股快照", "complete", collected_at=datetime.now().astimezone()))
        except Exception as error:  # noqa: BLE001 — 第三方接口边界，继续尝试备用名称源
            logger.warning("腾讯港股名称解析失败 %s: %s", symbol, type(error).__name__)
        try:
            from stock_robot.data.providers.hk_eastmoney import stock_snapshot

            name = str(stock_snapshot(code).get("f58") or "").strip()
            if name:
                return ValueResult(name, make_record(
                    "东财港股快照", "complete", collected_at=datetime.now().astimezone()))
        except Exception as error:  # noqa: BLE001 — 第三方接口边界，返回安全诊断
            logger.warning("东财港股名称解析失败 %s: %s", symbol, type(error).__name__)
        return ValueResult(None, make_record(
            "港股名称", "failed", error_kind="fetch_failed", error_message="港股名称解析失败"))

    source = "AkShare A股代码名称"
    try:
        df: Any = _ak_code_name()
        row = df[df["code"] == normalize_symbol(symbol)]
        name = str(row["name"].iloc[0]) if not row.empty else ""
        if name:
            return ValueResult(name, make_record(source, "complete", collected_at=datetime.now().astimezone()))
    except Exception as e:  # noqa: BLE001 — 第三方接口边界，返回安全诊断
        logger.warning("股票名称解析失败 %s: %s", symbol, type(e).__name__)
    return ValueResult(None, make_record(source, "failed", error_kind="fetch_failed",
                                         error_message="股票名称解析失败"))


def resolve_name(symbol: str) -> str:
    """兼容旧调用方，未取得名称时返回空字符串。"""
    return resolve_name_result(symbol).value or ""


def validate_index_symbol(symbol: str) -> bool:
    """校验指数代码格式"""
    # 支持 sh000001 / sz399001 / 000001 / HSI / SPX 等格式
    cleaned = symbol.strip().upper()
    if re.fullmatch(r"HSI:\d{5}\.\d{2}", cleaned):
        return True
    # 中证策略指数允许 H 加五位数字，避免放宽任意混合代码。
    if re.fullmatch(r"H\d{5}", cleaned):
        return True
    # 海外指数：大写字母组合
    if re.match(r"^[A-Z]{2,10}$", cleaned):
        return True
    # A 股指数：可选前缀 + 数字
    _, digits = _extract_prefix_and_digits(cleaned.lower())
    if not digits or len(digits) < 5:
        return False
    code = digits.zfill(6)
    return bool(re.match(r"^\d{6}$", code))


def normalize_index_symbol(symbol: str) -> str:
    """清理前缀，A 股指数补零到 6 位；海外指数保留大写"""
    cleaned = symbol.strip().upper()
    if re.fullmatch(r"HSI:\d{5}\.\d{2}", cleaned):
        return cleaned
    # 中证字母数字代码保留大写。
    if re.fullmatch(r"H\d{5}", cleaned):
        return cleaned
    # 海外指数直接返回大写
    if re.match(r"^[A-Z]{2,10}$", cleaned):
        return cleaned
    # A 股指数去前缀、补零
    cleaned_lower = re.sub(r"^(sh|sz|SH|SZ)", "", symbol.strip())
    return cleaned_lower.zfill(6)


def normalize_index_query(raw: str) -> str:
    """指数匹配格式归一；不创建任何标的别名。"""
    import unicodedata

    value = unicodedata.normalize("NFKC", raw).strip().upper().replace("—", "-")
    value = re.sub(r"\s+", " ", value)
    value = re.sub(r"\.(?:HK|SH|SZ|US|INDEX)$", "", value)
    match = re.fullmatch(r"HSI:(\d{1,5})(\.\d{2})?", value)
    if match:
        return "HSI:" + match[1].zfill(5) + (match[2] or ".00")
    match = re.fullmatch(r"(?:SH|SZ)(\d{1,6})", value)
    if match:
        return match[1].zfill(6)
    if value.isdigit() and len(value) < 5:
        return value.zfill(6)
    return value


def index_match_key(raw: str) -> str:
    """匹配时忽略空白、连字符和下划线。"""
    return re.sub(r"[\s_-]+", "", normalize_index_query(raw))
