"""披露易标题证据。真实字段结构，合成响应，不访问网络。"""

import json
from datetime import date, datetime

import pytest

from stock_robot.data.providers import hk_disclosure_status as disclosure

AS_OF = date(2026, 12, 19)
LATEST = date(2025, 6, 30)
EMPTY = {"suspension": None, "delay": None}


def _row(title, category, stamp="11/12/2026 20:55"):
    return {
        "STOCK_CODE": "01448", "STOCK_NAME": "福壽園", "TITLE": title, "DATE_TIME": stamp,
        "LONG_TEXT": f"公告及通告 - [{category}]",
        "FILE_LINK": "/listedco/listconews/sehk/2026/1211/2026121101530_c.pdf",
    }


def _suspended():
    return _row("復牌進度季度更新；及\n繼續暫停買賣", "內幕消息 &#x2f; 停牌")


def _delayed():
    row = _row("內幕消息&mdash; 延遲刊發二零二六年中期業績和二零二六年中期報告；及繼續暫停買賣",
               "延遲發表業績公告 &#x2f; 停牌", "14/08/2026 20:07")
    row["FILE_LINK"] = "/listedco/listconews/sehk/2026/0814/2026081401660_c.pdf"
    return row


def _collect(mocker, rows, latest=LATEST, **overrides):
    mocker.patch.object(disclosure, "datetime").now.return_value = datetime(2026, 12, 20, tzinfo=disclosure.HK_TZ)
    prefix = mocker.Mock(text='callback({"stockInfo":[{"stockId":1,"code":"14481","name":"其他"},'
                              '{"stockId":98167,"code":"01448","name":"福壽園"}]});')
    search = mocker.Mock()
    search.json.return_value = {
        "hasNextRow": False, "recordCnt": str(len(rows)), "result": json.dumps(rows), **overrides,
    }
    get = mocker.patch.object(disclosure, "collection_get", side_effect=[prefix, search])
    result = disclosure.collect_disclosure_status("01448.HK", AS_OF, latest)
    assert get.call_count == 2
    assert get.call_args.kwargs["params"]["stockId"] == "98167"
    assert get.call_args.kwargs["params"]["toDate"] == "20261219"
    return result


def test_hk_disclosure_selects_latest_verified_evidence_for_each_event(mocker):
    result = _collect(mocker, [_suspended(), _delayed(), _row("交易所通告 - 復牌", "復牌", "20/12/2026 08:00")])
    assert result["suspension"]["date"] == "2026-12-11"
    assert result["suspension"]["published_at"] == "2026-12-11T20:55:00+08:00"
    assert result["suspension"]["company"] == "福壽園"
    assert result["delay"]["date"] == "2026-08-14" and result["delay"]["period"] == "2026年中期"
    assert result["delay"]["url"] == disclosure.BASE + _delayed()["FILE_LINK"]


@pytest.mark.parametrize("title", ["交易所通告 - 復牌", "恢復股份買賣", "恢復交易", "繼續暫停買賣及復牌"])
@pytest.mark.parametrize("reverse", [False, True])
def test_hk_resumption_conflict_is_not_continuing_suspension(mocker, title, reverse):
    rows = [_suspended(), _row(title, "內幕消息")]
    assert _collect(mocker, rows[::-1] if reverse else rows) == EMPTY


@pytest.mark.parametrize("title", ["二零二六年中期業績公告", "2026年中期報告", "撤回先前公告"])
def test_hk_followup_removes_delay(mocker, title):
    result = _collect(mocker, [_delayed(), _row(title, "公告")])
    assert result["delay"] is None
    assert bool(result["suspension"]) == ("撤回" not in title)


@pytest.mark.parametrize("title", ["取消董事會會議", "補充二零二五年年報", "二零二五年中期業績", "2026年年度業績"])
def test_unrelated_notices_preserve_existing_evidence(mocker, title):
    result = _collect(mocker, [_delayed(), _row(title, "公告")])
    assert result["delay"]["period"] == "2026年中期"
    assert result["suspension"]["date"] == "2026-08-14"


def test_withdrawn_suspension_does_not_cancel_delay(mocker):
    result = _collect(mocker, [_delayed(), _row("撤回停牌公告", "停牌")])
    assert result["delay"]["period"] == "2026年中期"
    assert result["suspension"] is None


def test_hk_latest_fiscal_already_covers_the_delayed_period(mocker):
    assert _collect(mocker, [_delayed()], latest=date(2026, 6, 30))["delay"] is None


@pytest.mark.parametrize("title", ["可能延遲刊發二零二五年全年業績", "延期舉行股東週年大會",
                                   "可能暫停買賣", "復牌進度季度更新", "延遲寄發年報"])
def test_hk_uncertain_or_unrelated_titles_are_not_evidence(mocker, title):
    assert _collect(mocker, [_row(title, "延遲發表業績公告 &#x2f; 停牌")]) == EMPTY


@pytest.mark.parametrize("override", [{"STOCK_CODE": "01449"}, {"STOCK_NAME": "其他公司"},
                                       {"FILE_LINK": "https://example.com/x.pdf"}, {"DATE_TIME": "bad"}])
def test_hk_unverifiable_notices_cannot_establish_status(mocker, override):
    assert _collect(mocker, [_suspended(), {**_delayed(), **override}]) == EMPTY


def test_hk_incomplete_page_is_not_evidence(mocker):
    assert _collect(mocker, [_suspended()], hasNextRow=True) == EMPTY


def test_hk_timeout_or_invalid_code_is_not_evidence(mocker):
    get = mocker.patch.object(disclosure, "collection_get", side_effect=TimeoutError())
    assert disclosure.collect_disclosure_status("01448.US", AS_OF, None) == EMPTY
    assert disclosure.collect_disclosure_status("01448.HK", AS_OF, None) == EMPTY
    get.assert_called_once()
