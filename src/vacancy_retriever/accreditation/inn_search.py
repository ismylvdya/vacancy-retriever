"""The shared request and response format for searching for employers' INNs."""

import json
import re

from pydantic import BaseModel, ConfigDict

from ..llm.base import LlmError
from .names import valid_inn
from .resolver import EmployerQuery


class LegalEntity(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    name: str
    inn: str


class EmployerResult(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    input_id: int
    legal_entities: list[LegalEntity]


class SearchResults(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    results: list[EmployerResult]

    def by_employer(self, batch_size: int) -> dict[int, list[dict[str, str]]]:
        answers: dict[int, list[dict[str, str]]] = {}
        for result in self.results:
            if not 1 <= result.input_id <= batch_size or result.input_id in answers:
                raise LlmError("INN search: invalid employer ID")
            by_inn = {entity.inn: entity.model_dump() for entity in result.legal_entities
                      if entity.name.strip() and re.fullmatch("[0-9]{10}", entity.inn) and valid_inn(entity.inn)}
            answers[result.input_id] = list(by_inn.values())
        return answers


def search_input(batch: list[EmployerQuery]) -> str:
    employers = [{"input_id": index, "employer": query.employer,
                  "vacancy": {key: value for key, value in query.hints.items() if key in {"title", "city"}}}
                 for index, query in enumerate(batch, 1)]
    return json.dumps(employers, ensure_ascii=False)
