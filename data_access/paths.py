"""data_access 统一路径解析。

背景：`market_monitor/data_sources/` 迁到 `data_access/market/` 后，模块内基于
`__file__` 的相对路径深度不变但父目录改变，全部漂移到不存在的 `data_access/data`，
导致 10 个模块的 CSV 读空、写失败。

约定：数据层的所有落盘路径统一从这里解析，禁止在模块内自行拼接相对路径。
  - `data/`：必要输入与本地历史数据（纳入版本控制）
  - `data/history/`：信号回测历史缓存
  - `cache_data/`：可重新下载的短期缓存
  - `cache_data/content_articles/`：内容文章抓取与解析缓存
  - `var/`：运行时状态与本地产物目录
  - `outputs/`：脚本与分析输出目录
"""

from __future__ import annotations

import os
import re
import shutil
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
DATA_DIR = PROJECT_ROOT / "data"
HISTORY_DIR = DATA_DIR / "history"
CACHE_DIR = PROJECT_ROOT / "cache_data"
VAR_DIR = PROJECT_ROOT / "var"
CONTENT_CACHE_DIR = CACHE_DIR / "content_articles"
OUTPUTS_DIR = PROJECT_ROOT / "outputs"


def data_path(name: str) -> Path:
    """返回仓库 `data/` 下的文件路径。"""
    return DATA_DIR / name


def ensure_parent(path) -> Path:
    """确保目标文件的父目录存在，返回该路径。"""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    return target


def _nvm_version_sort_key(path: Path) -> tuple:
    """按版本号降序排序键（优先解析 vMajor.Minor.Patch，回退目录名）。"""
    match = re.match(r"^v?(\d+)(?:\.(\d+))?(?:\.(\d+))?", path.name)
    if match:
        nums = tuple(int(part) if part is not None else 0 for part in match.groups())
        return (1, nums, path.name)
    return (0, (0, 0, 0), path.name)


def discover_node_bin(binary_name: str, env_var: str | None = None) -> str | None:
    """按环境变量 -> shutil.which -> ~/.nvm/versions/node/*/bin/<binary> 降序查找可执行文件。"""
    if env_var:
        env_bin = os.getenv(env_var, "").strip()
        if env_bin:
            cand = Path(env_bin).expanduser()
            if cand.is_file():
                return str(cand)

    which_bin = shutil.which(binary_name)
    if which_bin:
        return which_bin

    nvm_root = Path.home() / ".nvm" / "versions" / "node"
    if nvm_root.is_dir():
        for node_dir in sorted(nvm_root.iterdir(), key=_nvm_version_sort_key, reverse=True):
            cand = node_dir / "bin" / binary_name
            if cand.is_file():
                return str(cand)

    return None


def discover_lark_cli_bin() -> str | None:
    """按 LARK_CLI_BIN -> shutil.which('lark-cli') -> ~/.nvm/versions/node/*/bin/lark-cli 降序查找。"""
    return discover_node_bin("lark-cli", env_var="LARK_CLI_BIN")
