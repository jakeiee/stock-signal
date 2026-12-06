"""仓位配置文件的读写。

从 market_monitor/analysis/position_manager.py 拆出。
"""
from typing import Dict
import json
import os


def load_config_from_json(filepath: str) -> Dict:
    """
    从JSON文件加载配置

    Args:
        filepath: 配置文件路径

    Returns:
        配置字典
    """
    if not os.path.exists(filepath):
        return {}

    with open(filepath, "r", encoding="utf-8") as f:
        return json.load(f)

def save_config_to_json(config: Dict, filepath: str) -> bool:
    """
    保存配置到JSON文件

    Args:
        config: 配置字典
        filepath: 配置文件路径

    Returns:
        是否成功
    """
    try:
        os.makedirs(os.path.dirname(filepath) or ".", exist_ok=True)
        with open(filepath, "w", encoding="utf-8") as f:
            json.dump(config, f, ensure_ascii=False, indent=2)
        return True
    except Exception as e:
        print(f"保存配置失败: {e}")
        return False
