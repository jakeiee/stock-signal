"""
预定义数据采集步骤

封装常见的数据获取逻辑。
"""

from typing import Any, Callable, Dict, Optional
import sys
import traceback

from ..step import Step, StepConfig, StepStatus
from ..context import ExecutionContext


class FetchDataStep(Step):
    """
    通用数据采集步骤

    从指定数据源获取数据并存储到上下文。
    """

    name = "fetch_data"

    def __init__(
        self,
        data_key: str,
        fetch_func: Callable[[], Any],
        config: Optional[StepConfig] = None,
    ):
        """
        Args:
            data_key: 存储到上下文的数据键名
            fetch_func: 数据获取函数
        """
        super().__init__(config)
        self.data_key = data_key
        self.fetch_func = fetch_func

    def validate(self) -> bool:
        return self.fetch_func is not None

    def execute(self, context: ExecutionContext) -> Any:
        """执行数据获取"""
        data = self.fetch_func()
        context.set(self.data_key, data)
        return data


class FetchXalphaDataStep(Step):
    """
    指数数据采集步骤

    取数下沉到 data_access.market.ohlcv（内部可能使用 xalpha），
    Harness 只负责编排与写入上下文，不再直接调用三方行情客户端。
    """

    name = "fetch_xalpha_data"

    def __init__(
        self,
        index_code: str,
        data_key: str = "xalpha_data",
        start_date: Optional[str] = None,
        end_date: Optional[str] = None,
        config: Optional[StepConfig] = None,
    ):
        """
        Args:
            index_code: 指数代码（如 "HKHSTECH", "ZZ930601"）
            data_key: 存储到上下文的数据键名
            start_date: 开始日期（YYYY-MM-DD）
            end_date: 结束日期（YYYY-MM-DD）
        """
        super().__init__(config)
        self.index_code = index_code
        self.data_key = data_key
        self.start_date = start_date
        self.end_date = end_date

    def validate(self) -> bool:
        return bool(self.index_code)

    def execute(self, context: ExecutionContext) -> Any:
        """执行指数数据获取（经 data_access）"""
        from data_access.market.ohlcv import fetch_index_ohlcv

        try:
            res = fetch_index_ohlcv(
                self.index_code,
                start_date=self.start_date,
                end_date=self.end_date,
            )
            frame = res.get("df")
            if frame is None or frame.empty:
                raise RuntimeError(
                    f"no index data for {self.index_code}: {res.get('error')}"
                )

            missing = res.get("missing_fields") or []
            if missing:
                context.warning(
                    f"{self.index_code} 缺失字段 {missing}（来源 {res.get('source')}）"
                )

            data = {
                "code": self.index_code,
                "name": self.index_code,
                "price": frame,
                "start": str(frame["date"].iloc[0]),
                "end": str(frame["date"].iloc[-1]),
                "source": res.get("source"),
                "data_date": res.get("data_date"),
                "is_stale": res.get("is_stale"),
                "missing_fields": missing,
            }

            context.set(self.data_key, data)
            return data

        except Exception as e:
            context.error(f"Failed to fetch index data: {str(e)}")
            raise


class FetchCSVDataStep(Step):
    """
    CSV 文件数据采集步骤

    从本地 CSV 文件读取数据。
    """

    name = "fetch_csv_data"

    def __init__(
        self,
        file_path: str,
        data_key: str,
        parse_dates: Optional[list] = None,
        index_col: Optional[str] = None,
        config: Optional[StepConfig] = None,
    ):
        """
        Args:
            file_path: CSV 文件路径
            data_key: 存储到上下文的数据键名
            parse_dates: 需要解析为日期的列
            index_col: 索引列名
        """
        super().__init__(config)
        self.file_path = file_path
        self.data_key = data_key
        self.parse_dates = parse_dates
        self.index_col = index_col

    def validate(self) -> bool:
        return bool(self.file_path)

    def execute(self, context: ExecutionContext) -> Any:
        """执行 CSV 数据读取"""
        import pandas as pd

        try:
            df = pd.read_csv(
                self.file_path,
                parse_dates=self.parse_dates,
                index_col=self.index_col,
            )

            context.set(self.data_key, df)
            return df

        except FileNotFoundError:
            raise RuntimeError(f"CSV file not found: {self.file_path}")
        except Exception as e:
            context.error(f"Failed to read CSV: {str(e)}")
            raise
