"""data_access 统一路径解析。

背景：`market_monitor/data_sources/` 迁到 `data_access/market/` 后，模块内基于
`__file__` 的相对路径深度不变但父目录改变，全部漂移到不存在的 `data_access/data`，
导致 10 个模块的 CSV 读空、写失败。

约定：数据层的所有落盘路径统一从这里解析，禁止在模块内自行拼接相对路径。
  - `data/`：必要输入与本地历史数据（纳入版本控制）
  - `data/history/`：信号回测历史缓存
  - `cache_data/`：可重新下载的短期缓存
"""

from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
DATA_DIR = PROJECT_ROOT / "data"
HISTORY_DIR = DATA_DIR / "history"
CACHE_DIR = PROJECT_ROOT / "cache_data"


def data_path(name: str) -> Path:
    """返回仓库 `data/` 下的文件路径。"""
    return DATA_DIR / name


def ensure_parent(path) -> Path:
    """确保目标文件的父目录存在，返回该路径。"""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    return target
