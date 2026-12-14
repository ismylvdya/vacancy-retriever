"""Locally curated employer groups and their accreditation decisions."""

import re
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict, TypeAdapter

from .names import compact


class EmployerGroup(BaseModel):
    model_config = ConfigDict(extra='forbid')

    aliases: list[str]
    inns: list[str]
    status: Literal['yes', 'no', 'unknown']
    keep_legal_form: bool = False

    def note(self, name: str) -> str:
        if self.status == 'unknown':
            if self.inns:
                return f'{name} (ИНН {", ".join(self.inns)}) — аккредитация не подтверждена'
            return f'{name} — ИНН российского юрлица не подтверждён'
        inns = f' (ИНН {", ".join(self.inns) or "—"})'
        return f'{name}{inns} — локальная база аккредитации'


def _legal_name_key(name: str) -> str:
    return re.sub(r'[\W_]+', '', name.casefold().replace('ё', 'е'))


def find_group(index: dict[str, EmployerGroup], name: str) -> EmployerGroup | None:
    return index.get(f'legal:{_legal_name_key(name)}') or index.get(compact(name))


def load_knowledge(path: Path) -> dict[str, EmployerGroup]:
    if not path.exists():
        return {}
    groups = TypeAdapter(dict[str, EmployerGroup]).validate_python(
        yaml.safe_load(path.read_text(encoding='utf-8')) or {}
    )
    index: dict[str, EmployerGroup] = {}
    for name, group in groups.items():
        for alias in (name, *group.aliases):
            key = _legal_name_key(alias) if group.keep_legal_form else compact(alias)
            if key and group.keep_legal_form:
                key = f'legal:{key}'
            if not key or (key in index and index[key] is not group):
                raise ValueError(f'{path.name}: empty or ambiguous employer alias {alias!r}')
            index[key] = group
    return index
