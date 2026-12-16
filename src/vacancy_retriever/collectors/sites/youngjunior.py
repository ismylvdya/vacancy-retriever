from __future__ import annotations

import re
from datetime import datetime
from typing import Any
from urllib.parse import urlsplit

from ..base import CollectContext, Collector, CollectResult, CollectStatus, PAGE_META, RawItem, SourceError, page_meta_lines
from ..registry import register
from ._common import fragment_text, stop_date

BASE_URL = "https://youngjunior.ru"
API_URL = f"{BASE_URL}/api/vacancies/"
DEFAULT_SPECIALITIES = ("ml_engineer", "data_scientist", "analyst_data")
DEFAULT_PAGE_SIZE = 50
MAX_TEXT_CHARS = 8000
_WORK_FORMATS = {"remote": "удалённо", "hybrid": "гибрид", "office": "офис", "onsite": "офис"}
_SOURCE_LABELS = {"hh": "HH.ru", "telegram_channels": "Telegram-канал"}
_CHANNEL = re.compile(r"@([a-zA-Z0-9_]+)")


def vacancy_url(vacancy_id: int | str) -> str:
    return f"{BASE_URL}/data/jobs/{vacancy_id}"


def parse_vacancies(payload: dict[str, Any]) -> tuple[list[RawItem], bool]:
    """Items of one API page (newest first) and whether more pages exist."""
    items = [vacancy_item(vacancy) for vacancy in payload.get("items") or []]
    return items, bool(payload.get("has_more"))


def search_metadata(vacancy: dict[str, Any]) -> dict[str, str]:
    """The two parts of the search, using the fields that also form the public vacancy page."""
    title = (vacancy.get("title") or "").strip()
    company = ((vacancy.get("company") or {}).get("name") or "").strip()
    telegram_company = company.startswith("TG @")
    location = ("удалённо" if vacancy.get("work_format") == "remote" or vacancy.get("remote")
                else (vacancy.get("city") or "").strip())
    source = (vacancy.get("source") or "").strip()
    label = _SOURCE_LABELS.get(source, source)
    if source == "telegram_channels":
        channel = _CHANNEL.search(company) if telegram_company else None
        post = vacancy.get("contact_source_post_url") or vacancy.get("source_url") or ""
        try:
            parts = urlsplit(post)
        except ValueError:
            parts = urlsplit("")
        path = parts.path.strip("/").removeprefix("s/").split("/")
        if channel:
            label = f"{label} @{channel[1]}"
        elif (parts.hostname in {"t.me", "telegram.me"} and len(path) == 2 and path[1].isdigit()
              and re.fullmatch(r"[a-zA-Z0-9_]+", path[0]) and path[0] != "c"):
            label = f"{label} @{path[0]}"
    if not title or not label:
        return {}
    employer = f"в {company}" if company and not telegram_company else ""
    return {"title": " ".join(part for part in (title, employer, location) if part), "source": label}


def vacancy_item(vacancy: dict[str, Any]) -> RawItem:
    title = (vacancy.get("title") or "").strip()
    company = ((vacancy.get("company") or {}).get("name") or "").strip() or None
    location = ", ".join(part for part in (vacancy.get("city"), vacancy.get("country")) if part) or None
    work_format = _WORK_FORMATS.get(vacancy.get("work_format") or "", vacancy.get("work_format"))
    tags = ", ".join(tag["name"] for tag in vacancy.get("tags") or [] if tag.get("name"))
    header = [
        title,
        f"Компания: {company}" if company else "",
        f"Локация: {location}" if location else "",
        f"Формат: {work_format}" if work_format else "",
        "Стажировка" if vacancy.get("internship") else "",
        f"Грейд: {vacancy['grade']}" if vacancy.get("grade") else "",
        f"Зарплата: {vacancy['salary']}" if vacancy.get("salary") else "",
        f"Теги: {tags}" if tags else "",
    ]
    description = fragment_text(vacancy.get("description") or vacancy.get("summary"))
    text = "\n".join(line for line in header if line)
    if description:
        text = f"{text}\n\n{description}"
    return RawItem(
        source_id="",
        external_id=str(vacancy["id"]),
        url=vacancy_url(vacancy["id"]),
        title=title,
        text=text[:MAX_TEXT_CHARS],
        published_at=_parse_date(vacancy.get("date_publication")),
        detail_url=None,
        meta={
            "company": company,
            "location": location,
            "grade": vacancy.get("grade"),
            PAGE_META: page_meta_lines(f"Грейд: {vacancy['grade']}" if vacancy.get("grade") else None),
            "remote": bool(vacancy.get("remote")),
            "original_url": vacancy.get("source_url") or vacancy.get("url"),
            "youngjunior_search": search_metadata(vacancy),
        },
    )


def _parse_date(value: str | None) -> datetime | None:
    return datetime.fromisoformat(value) if value else None


@register
class YoungJuniorCollector(Collector):
    """youngjunior.ru via the JSON API its own /<section>/jobs pages use (newest first, full descriptions)."""

    type_name = "youngjunior"

    def query(self, skip: int, limit: int) -> dict[str, object]:
        params = self.source.params
        query: dict[str, object] = {
            "speciality": ",".join(params.get("specialities") or DEFAULT_SPECIALITIES),
            "skip": skip,
            "limit": limit,
            "sort_by": "date_publication",
            "order": "desc",
        }
        if params.get("remote", True):
            query["remote"] = "true"
        return query

    def collect(self, ctx: CollectContext) -> CollectResult:
        page_size = int(self.source.params.get("page_size") or DEFAULT_PAGE_SIZE)
        stop_before = stop_date(ctx)
        found: dict[str, RawItem] = {}
        for page in range(1, ctx.max_pages + 1):
            ctx.check_cancel()
            ctx.on_page(page)
            # The API can stall on a reused connection even with a small response.
            payload = self.http.get_json(API_URL, headers={"Connection": "close"},
                                         **self.query((page - 1) * page_size, page_size))
            if not isinstance(payload, dict):
                raise SourceError("youngjunior: unexpected API payload")
            items, has_more = parse_vacancies(payload)
            if not items or all(ctx.is_known(item.external_id) for item in items):
                return self._result(found, ctx, "ok")
            for item in items:
                if item.published_at and item.published_at < stop_before:
                    return self._result(found, ctx, "ok")
                item.source_id = self.source.id
                found.setdefault(item.external_id, item)
                if ctx.limit and len(found) >= ctx.limit:
                    return self._result(found, ctx, "ok")
            if not has_more:
                return self._result(found, ctx, "ok")
        return self._result(found, ctx, "truncated")

    @staticmethod
    def _result(found: dict[str, RawItem], ctx: CollectContext, status: CollectStatus) -> CollectResult:
        items = list(found.values())
        return CollectResult(items=items[: ctx.limit] if ctx.limit else items, status=status)

    def icon_url(self) -> str | None:
        return f"{BASE_URL}/favicon.ico"
