"""金价速查日线合约和原件处理。按 2026-12-20 的 CSV 字段构造合成样本。"""

import hashlib
import json
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from stock_robot.domains.gold import domestic_backup as backup
from stock_robot.domains.gold.models import GoldBar
from stock_robot.domains.gold.sources import SourceParseError

_CSV = (
    "日期,开盘,最高,最低,收盘,单位\n"
    "2026-12-16,700,713,699,711,元/克\n"
    "2026-12-17,712,718,701,715,元/克\n"
    "2026-12-18,716,740,714,718,元/克\n"
)
_DAY = date(2026, 12, 17)


def _response(body: str = _CSV) -> SimpleNamespace:
    return SimpleNamespace(
        url=backup.URL, status_code=200, content=body.encode("utf-8-sig"),
        headers={"Content-Disposition": 'attachment; filename="au9999-klines.csv"'},
    )


def test_backup_publishes_selected_bars_with_original_receipt(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    response = _response()
    request = Mock(return_value=response)
    monkeypatch.setattr(backup, "get", request)
    bars = backup.fetch_domestic(_DAY, _DAY, history_dir=str(tmp_path), timeout=2)
    request.assert_called_once_with(backup.URL, timeout=2, allow_redirects=False)
    assert bars == [GoldBar(trade_date=_DAY, open=712, high=718, low=701, close=715)]
    payload = json.loads((tmp_path / "jinjia-au9999.json").read_bytes())
    assert payload["rows"] == 3 and payload["count"] == 1
    assert payload["sha256"] == hashlib.sha256(response.content).hexdigest()
    assert payload["size"] == len(response.content) and payload["url"] == backup.URL
    assert payload["bars"] == [bars[0].model_dump(mode="json")]


@pytest.mark.parametrize(("old", "new"), [
    ("元/克", "美元/盎司"), ("收盘", "结算"), ("2026-12-16", "2026-12-17"),
    ("2026-12-17", "2026-02-29"), ("718,701", "710,701"), ("701", "nan"),
])
def test_invalid_backup_retains_previous_and_one_sample(
    old: str, new: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
):
    folder = tmp_path / "gold" / "history"
    folder.mkdir(parents=True)
    previous = folder / "jinjia-au9999.json"
    previous.write_bytes(b"{}")
    invalid = _response(_CSV.replace(old, new))
    monkeypatch.setattr(backup, "get", Mock(return_value=invalid))
    for _ in range(2):
        with pytest.raises(SourceParseError):
            backup.fetch_domestic(_DAY, _DAY, history_dir=str(folder))
    assert previous.read_bytes() == b"{}"
    assert [p.read_bytes() for p in (tmp_path / "source-diagnostics").glob("*.sample")] == [invalid.content]


@pytest.mark.parametrize("change", ["url", "attachment", "redirect"])
def test_backup_rejects_ambiguous_contract(change: str, monkeypatch: pytest.MonkeyPatch):
    response = _response()
    if change == "url":
        response.url = backup.URL.replace("au9999", "autd")
    elif change == "attachment":
        response.headers["Content-Disposition"] = 'attachment; filename="autd-klines.csv"'
    else:
        response.status_code = 302
    monkeypatch.setattr(backup, "get", Mock(return_value=response))
    with pytest.raises(SourceParseError, match="品种"):
        backup.fetch_domestic(_DAY, _DAY)


def test_expired_budget_skips_backup_request(monkeypatch: pytest.MonkeyPatch):
    request = Mock()
    monkeypatch.setattr(backup, "get", request)
    with pytest.raises(TimeoutError):
        backup.fetch_domestic(_DAY, _DAY, timeout=0)
    request.assert_not_called()
