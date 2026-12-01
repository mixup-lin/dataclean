"""数据源列名规范化：探测、清洗与执行共用的唯一实现。"""
from __future__ import annotations

import re
from typing import List, Sequence


def normalize_columns(columns: Sequence[str]) -> List[str]:
    """去空白、折叠连续空白、命名空列，并保证重名唯一。"""
    names = [re.sub(r"\s+", " ", str(col)).strip() for col in columns]
    names = [name or f"列_{idx + 1}" for idx, name in enumerate(names)]
    used = set(names)
    seen: dict[str, int] = {}
    result: List[str] = []
    for idx, name in enumerate(names):
        if name in seen:
            suffix = seen[name] + 1
            candidate = f"{name}_{suffix}"
            while candidate in used:
                suffix += 1
                candidate = f"{name}_{suffix}"
            seen[name] = suffix
            used.add(candidate)
            result.append(candidate)
        else:
            seen[name] = 0
            result.append(name)
    return result
