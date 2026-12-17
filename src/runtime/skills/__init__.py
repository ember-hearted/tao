"""技能: SKILL.md 发现, frontmatter 解析与目录.

入口是 `load_skills`, 返回 `SkillCatalog`; 工具与提示只消费目录.
"""

from .catalog import (
    GLOBAL_SKILLS_DIR,
    PROJECT_SKILLS_DIR,
    SKILL_FILENAME,
    Skill,
    SkillCatalog,
    SkillParseError,
    default_skill_roots,
    load_skills,
    parse_frontmatter,
)

__all__ = (
    "GLOBAL_SKILLS_DIR",
    "PROJECT_SKILLS_DIR",
    "SKILL_FILENAME",
    "Skill",
    "SkillCatalog",
    "SkillParseError",
    "default_skill_roots",
    "load_skills",
    "parse_frontmatter",
)
