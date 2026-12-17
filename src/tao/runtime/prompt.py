import re
from dataclasses import dataclass

ORDERS = {
    "preamble": -1000,
    "tools": 1000,
    "rules": 1100,
    "docs": 1200,
    "addendum": 1300,
    "project_context": 1400,
    "skills": 1500,
    "cwd": 1600,
}


@dataclass(frozen=True)
class Section:
    text: str
    order: int
    complete: bool = False


def section(name, text, order=None, complete=False):
    if not re.fullmatch("[a-zA-Z][a-zA-Z0-9_-]*", name):
        raise ValueError(name)
    return Section(text, ORDERS.get(name, 1350) if order is None else order, complete)


def render(values, extra, force):
    if force is not None:
        return force
    sections = {k: section(k, v) for k, v in values.items()} | extra
    for s in sections.values():
        if s.complete:
            return s.text
    return "\n\n".join(
        f"<{k}>\n{s.text}\n</{k}>"
        for k, s in sorted(sections.items(), key=lambda item: item[1].order)
        if s.text
    )
