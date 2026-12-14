"""Find Russian legal entities using Gemini's Google Search tool."""

from __future__ import annotations

import httpx

from ..llm.base import LlmError
from .inn_search import SearchResults, search_input
from .resolver import EmployerQuery


class GeminiInnSearch:
    def __init__(self, api_key: str, model: str, prompt: str):
        self._api_key = api_key
        self._model = model
        self._prompt = prompt

    async def find(self, batch: list[EmployerQuery]) -> dict[int, list[dict[str, str]]]:
        try:
            async with httpx.AsyncClient(timeout=90) as client:
                response = await client.post(
                    "https://generativelanguage.googleapis.com/v1beta/interactions",
                    headers={"x-goog-api-key": self._api_key, "Api-Revision": "2026-05-20"},
                    json={
                        "model": self._model,
                        "input": f"{self._prompt}\n\n{search_input(batch)}",
                        "store": False,
                        "tools": [{"type": "google_search"}],
                        "response_format": {"type": "text", "mime_type": "application/json",
                                            "schema": SearchResults.model_json_schema()},
                    },
                )
                response.raise_for_status()
            steps = response.json()["steps"]
            if not any(step["type"] == "google_search_result" for step in steps):
                raise LlmError("Gemini ИНН search: Google Search did not run")
            outputs = [step["content"] for step in steps if step["type"] == "model_output"]
            text = "".join(part["text"] for part in outputs[-1] if part["type"] == "text")
            results = SearchResults.model_validate_json(text, strict=True)
        except httpx.HTTPStatusError as exc:
            raise LlmError(f"Gemini ИНН search: HTTP {exc.response.status_code}") from exc
        except httpx.RequestError as exc:
            raise LlmError(f"Gemini ИНН search: {type(exc).__name__}") from exc
        except (ValueError, KeyError, IndexError, TypeError) as exc:
            raise LlmError("Gemini ИНН search: invalid response") from exc

        return results.by_employer(len(batch))
