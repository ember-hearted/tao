"""三个外壳共用的技能选项解析.

Options 里的 skills 有三种写法, 由本模块收成一个 Runtime 要的技能目录:
None 用默认根发现, 根目录序列按给定根加载, 已加载目录原样交付.
"""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path

from runtime.skills import SkillCatalog, load_skills


def resolve_skills(
    value: SkillCatalog | Sequence[str | Path] | None,
    *,
    cwd: str | Path,
) -> SkillCatalog:
    """把外壳的 skills 选项统一成技能目录.

    None 表示命令行没给 --skills, 用 ~/.agents/skills 与 cwd/.agents/skills 的默认根;
    序列按给定根加载, 空序列不发现任何技能; 已加载目录原样返回, 不重复加载.
    """
    if isinstance(value, SkillCatalog):
        return value
    return load_skills(value, cwd=cwd)


__all__ = ("resolve_skills",)
