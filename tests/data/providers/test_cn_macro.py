from datetime import date, datetime

import pandas as pd
import pytest

from stock_robot.data.collection_policies import index_policy_for
from stock_robot.data.providers import cn_macro
from stock_robot.data.providers.akshare import AkShareAdapter
from stock_robot.data.providers.hk_news import HK_TZ


def test_official_macros_extract_latest_valid_period(mocker):
    link = "/sj/zxfb/202611/t20261130_1965955.html"
    future = "/sj/zxfb/202612/t20261231_1966555.html"
    directory = (
        f'<a href="{future}">2026年12月中国采购经理指数运行情况</a>'
        f'<a href="{link}">2026年11月中国采购经理指数运行情况</a>'
    )
    article = "11月份，制造业采购经理指数（PMI）为49.4%，非制造业商务活动指数为51.2%。"
    quotes = {
        "records": [
            {"3M": "1.41", "showDateCN": "2026-12-11"},
            {"3M": "1.38", "showDateCN": "2026-12-10"},
            {"3M": "1.39", "showDateCN": "2026-12-09"},
        ],
    }
    request = mocker.patch("stock_robot.data.providers.cn_macro.get", side_effect=[
        mocker.Mock(content=directory.encode("utf-8")),
        mocker.Mock(content=article.encode("utf-8")),
        mocker.Mock(**{"json.return_value": quotes}),
    ])
    today = date(2026, 12, 10)
    assert cn_macro.pmi(today) == ("2026-11", 49.4)
    assert request.call_args.args[0] == f"https://www.stats.gov.cn{link}"
    assert cn_macro.shibor_3m(today) == ("2026-12-10", 1.38)


@pytest.mark.parametrize("missing", [None, "pmi", "shibor_3m", "both"])
def test_broad_index_macro_returns_other_indicator_when_source_fails(mocker, missing):
    mocker.patch("akshare.macro_china_pmi", side_effect=TimeoutError)
    mocker.patch("akshare.rate_interbank", return_value=pd.DataFrame())
    mocker.patch("stock_robot.data.providers.cn_macro.pmi", side_effect=TimeoutError if missing in {"both", "pmi"} else None,
                 return_value=("2026-11", 49.4))
    mocker.patch("stock_robot.data.providers.cn_macro.shibor_3m", side_effect=TimeoutError if missing in {"both", "shibor_3m"} else None,
                 return_value=("2026-12-10", 1.38))
    outcome = AkShareAdapter().fetch_result("000001", market="a-shares", data_type="index_macro", index_style="broad")
    assert outcome.record
    if missing == "both":
        assert outcome.record.result_state == "failed"
        assert not outcome.rows
        return
    row = outcome.rows[0]
    policy = index_policy_for("index_macro")
    assert policy is not None
    expected = "complete" if missing is None else "partial"
    assert outcome.record.result_state == expected
    assert policy.classify("000001", outcome.rows, outcome.record, None, datetime.now(HK_TZ)) == expected
    assert row.pmi == (None if missing == "pmi" else 49.4)
    assert row.shibor_3m == (None if missing == "shibor_3m" else 1.38)
    accepted = {item["indicator"]: item["source"] for item in outcome.record.sources if item["status"] == "ok"}
    assert accepted == {key: source for key, source in
                        (("pmi", "国家统计局"), ("shibor_3m", "中国货币网")) if key != missing}
