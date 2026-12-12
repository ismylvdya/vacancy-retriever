"""Find Russian legal entities using Gemini's Google Search tool."""

from __future__ import annotations

import json
import re

import httpx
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


class GeminiInnSearch:
    def __init__(self, api_key: str, model: str, prompt: str):
        self._api_key = api_key
        self._model = model
        self._prompt = prompt

    async def find(self, batch: list[EmployerQuery]) -> dict[int, list[dict[str, str]]]:
        employers = [{"input_id": index, "employer": query.employer,
                      "vacancy": {key: value for key, value in query.hints.items() if key in {"title", "city"}}}
                     for index, query in enumerate(batch, 1)]
        try:
            async with httpx.AsyncClient(timeout=90) as client:
                response = await client.post(
                    "https://generativelanguage.googleapis.com/v1beta/interactions",
                    headers={"x-goog-api-key": self._api_key, "Api-Revision": "2026-05-20"},
                    json={
                        "model": self._model,
                        "input": f"{self._prompt}\n\n{json.dumps(employers, ensure_ascii=False)}",
                        "store": False,
                        "tools": [{"type": "google_search"}],
                        "response_format": {"type": "text", "mime_type": "application/json",
                                            "schema": SearchResults.model_json_schema()},
                    },
                )
                response.raise_for_status()
            steps = response.json()["steps"]
            if not any(step["type"] == "google_search_result" for step in steps):
                raise LlmError("Gemini INN search: Google Search did not run")
            outputs = [step["content"] for step in steps if step["type"] == "model_output"]
            text = "".join(part["text"] for part in outputs[-1] if part["type"] == "text")
            results = SearchResults.model_validate_json(text, strict=True).results
        except httpx.HTTPStatusError as exc:
            raise LlmError(f"Gemini INN search: HTTP {exc.response.status_code}") from exc
        except httpx.RequestError as exc:
            raise LlmError(f"Gemini INN search: {type(exc).__name__}") from exc
        except (ValueError, KeyError, IndexError, TypeError) as exc:
            raise LlmError("Gemini INN search: invalid response") from exc

        answers: dict[int, list[dict[str, str]]] = {}
        for result in results:
            if not 1 <= result.input_id <= len(batch) or result.input_id in answers:
                raise LlmError("Gemini INN search: invalid employer ID")
            by_inn = {entity.inn: entity.model_dump() for entity in result.legal_entities
                      if entity.name.strip() and re.fullmatch("[0-9]{10}", entity.inn) and valid_inn(entity.inn)}
            answers[result.input_id] = list(by_inn.values())
        return answers
