from __future__ import annotations

import re
from collections.abc import Callable
from threading import Event

from ..collectors.availability import VacancyAvailability
from ..collectors.base import RunCancelled
from ..collectors.http import PoliteHttpClient
from ..config import AppConfig
from ..storage import Storage

_URL_IN_TEXT = re.compile(r"""https://[^\s<>"']+""")


def check_feed_availability(
    config: AppConfig,
    storage: Storage,
    cancel: Event,
    update: Callable[[int, int], None],
    *,
    run_id: int | None = None,
    vacancy_ids: set[int] | None = None,
) -> int:
    candidates = storage.vacancies.availability_candidates(run_id)
    if vacancy_ids is not None:
        candidates = [vacancy for vacancy in candidates if vacancy.id in vacancy_ids]
    total = len(candidates)
    update(0, total)
    findings: list[tuple[int, str]] = []
    http = PoliteHttpClient(timeout=8, retries=0, follow_redirects=False,
                            source_proxies=config.sources.source_proxies, source_ca_files=config.source_ca_files)
    try:
        checker = VacancyAvailability(config.sources.availability, http)
        for checked, vacancy in enumerate(candidates, 1):
            if cancel.is_set():
                raise RunCancelled
            links = [source.url for source in vacancy.sources if source.url]
            if vacancy.facts and vacancy.facts.link and vacancy.facts.link not in links:
                raw = storage.items.get(vacancy.primary_raw_id)
                if raw:
                    mentions = _URL_IN_TEXT.findall(f"{raw.text}\n{raw.detail_text or ''}")
                    if any(link.rstrip(").,]") == vacancy.facts.link for link in mentions):
                        links.append(vacancy.facts.link)
            result = checker.check(links)
            if result:
                findings.append((vacancy.id, result))
            update(checked, total)
    finally:
        http.close()
    if cancel.is_set():
        raise RunCancelled
    return storage.vacancies.mark_unavailable(findings, run_id=run_id) if findings else 0
