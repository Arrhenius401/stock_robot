"""在独立进程中使用 BaoStock 的匿名行情会话。"""
import json
import sys
from contextlib import redirect_stdout


def fetch(code: str, start: str, end: str) -> list[list[str]]:
    # 调用 BaoStock 读取 A 股行情，将 SDK 输出导向错误流，避免干扰调用方的标准输出。
    import baostock

    # SDK 直接向标准输出打印状态，留出标准输出传递结果。
    with redirect_stdout(sys.stderr):
        login = baostock.login()
        if login.error_code != "0":
            raise ConnectionError(f"BaoStock 登录失败（{login.error_code}）")
        try:
            result = baostock.query_history_k_data_plus(
                code, "date,code,close,tradeStatus,peTTM,pbMRQ,psTTM",
                start_date=start, end_date=end, frequency="d", adjustflag="3",
            )
            if result is None:
                raise ValueError("BaoStock 拒绝了日频行情查询")
            rows = []
            while result.next():
                rows.append(result.get_row_data())
            if result.error_code != "0":
                raise ConnectionError(f"BaoStock 查询失败（{result.error_code}）")
            return rows
        finally:
            baostock.logout()


if __name__ == "__main__":
    print(json.dumps(fetch(*sys.argv[1:])))
