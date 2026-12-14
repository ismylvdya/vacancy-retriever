"""After a run is committed: the IT accreditation of employers of the feed's Russian vacancies.

Runs after the commit (like the mail flags): the vacancies are already visible rows, their facts get
`it_accreditation` and their verdict is recalculated (pipeline/recalculate.reevaluate) — a vacancy whose employer
surely has no accreditation moves to rules.yaml → no_it_accreditation_group. A failure here costs nothing: the
vacancies keep «not checked» (shown as unknown) and are checked in the next run.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from ..collectors.http import PoliteHttpClient
from ..config import AppConfig
from ..llm.base import LlmError, LlmProvider
from ..llm.codex_cli import CodexCliProvider
from ..scoring.accreditation_text import accreditation_claim
from ..storage import Storage
from ..storage.items import StoredRawItem
from ..storage.vacancies import VacancyRecord
from .dadata import DaData
from .gemini import GeminiInnSearch
from .inn_search import SearchResults, search_input
from .knowledge import find_group, load_knowledge
from .names import inn_digits, valid_inn
from .registry import Registry, RegistryRecord, RegistryStore
from .resolver import UNKNOWN, YES, AccreditationResolver, EmployerQuery, known_employer, searched_entities

log = logging.getLogger(__name__)


@dataclass
class AccreditationSummary:
    checked: int = 0          # vacancies that got a status in this pass
    employers_asked: int = 0  # employers sent to the LLM
    moved: int = 0            # vacancies whose group / decision changed
    problem: str | None = None


def registry_store(config: AppConfig) -> RegistryStore:
    settings = config.accreditation
    return RegistryStore(config.paths.data / "it_registry", settings.listing_url, settings.refresh_days)


def candidates(config: AppConfig, storage: Storage) -> list[VacancyRecord]:
    """Feed vacancies in the checked groups and the no-accreditation group. All of them, not only the unchecked: a
    new register snapshot can change «yes» / «no» (re-decided from the cache, without the LLM)."""
    rules = config.rules
    groups = set(rules.it_accreditation_groups) | ({rules.no_it_accreditation_group} - {None})
    return [r for r in storage.vacancies.feed() if r.facts is not None and r.group_no in groups]


def _hints(record: VacancyRecord, raw: StoredRawItem | None) -> dict[str, str]:
    facts = record.facts
    text = (raw.full_text if raw else "")[:600]
    hints = {"title": record.title, "city": facts.city if facts else "", "link": facts.link if facts else "",
             "text": text}
    return {k: v for k, v in hints.items() if v and v != "unknown"}


def _employer_inn(raw: StoredRawItem | None) -> str:
    inn = inn_digits(str((raw.meta or {}).get("employer_inn") or "")) if raw else ""
    return inn if len(inn) == 10 and valid_inn(inn) else ""


def _register_hit(raw: StoredRawItem | None, registry: Registry) -> RegistryRecord | None:
    """The employer's own ИНН from the source (trudvsem gives it), when that entity is active in the register.
    Not active / absent → the usual check by name: an IT company of the same group may still be accredited."""
    inn = _employer_inn(raw)
    if not inn:
        return None
    hit = registry.find_inn(inn)
    return hit if hit is not None and hit.active else None


def run_accreditation(config: AppConfig, storage: Storage, provider_factory: Callable[[], LlmProvider] | None,
                      http: PoliteHttpClient, cancel_event: threading.Event, run_id: int | None = None,
                      records: list[VacancyRecord] | None = None,
                      on_progress: Callable[[str], None] = lambda text: None,
                      recheck_unknown: bool = False) -> AccreditationSummary:
    from ..pipeline.llm_stage import LlmCaller, run_jobs

    summary = AccreditationSummary()
    settings = config.accreditation
    if not settings.enabled or not config.rules.it_accreditation_groups:
        return summary
    records = candidates(config, storage) if records is None else records
    if not records:
        return summary
    knowledge = load_knowledge(config.paths.config / "accreditation_knowledge.yaml")
    changed: dict[int, VacancyRecord] = {}
    unresolved: list[tuple[VacancyRecord, StoredRawItem | None]] = []
    for record in records:
        facts = record.facts
        if facts is None:
            continue
        raw = storage.items.get(record.primary_raw_id)
        claim = accreditation_claim(raw.description) if raw is not None and not raw.multi else ""
        if claim != facts.accreditation_claim:
            facts.accreditation_claim = claim
            storage.vacancies.set_facts(record.id, facts)
            changed[record.id] = record
        if claim or facts.no_accreditation_sign:
            continue
        name = record.employer or facts.employer_name
        group = find_group(knowledge, name)
        if group is None:
            unresolved.append((record, raw))
        elif _set(record, group.status, group.note(name),
                  ("no_active_match" if group.inns else "missing") if group.status == UNKNOWN else ""):
            storage.vacancies.set_facts(record.id, record.facts)
            changed[record.id] = record

    if not unresolved:
        return _finish(config, storage, summary, changed)
    store = registry_store(config)
    summary.problem = store.refresh(http)
    registry = store.load()
    if registry is None:
        summary.problem = summary.problem or "IT register: no snapshot in data/it_registry/"
        return _finish(config, storage, summary, changed)
    on_progress("Checking IT accreditation of employers")

    by_key: dict[str, list[VacancyRecord]] = {}
    queries: dict[str, EmployerQuery] = {}
    no_name: list[VacancyRecord] = []
    source_inns: dict[int, str] = {}
    for record, raw in unresolved:
        hit = _register_hit(raw, registry)
        if hit is not None:  # the source gave the employer's ИНН (trudvsem) and it is active in the register
            if _set(record, YES, f"{hit.label()} (ИНН из вакансии)"):
                storage.vacancies.set_facts(record.id, record.facts)
                changed[record.id] = record
            continue
        if inn := _employer_inn(raw):
            source_inns[record.id] = inn
        name = record.employer or (record.facts.employer_name if record.facts else "")
        if not known_employer(name):
            no_name.append(record)
            continue
        query = EmployerQuery(name.strip(), _hints(record, raw))
        by_key.setdefault(query.key, []).append(record)
        queries.setdefault(query.key, query)

    caller = None
    provider: LlmProvider | None = None
    if provider_factory is not None:
        try:
            provider = provider_factory()
        except LlmError as exc:
            summary.problem = f"IT accreditation: {exc}"
    if provider is not None:
        caller = LlmCaller(provider, storage.llm_calls, run_id, config.llm.retries, config.paths.data / "llm_failures")
    models = config.llm.stage_models
    model = models.accreditation or models.dedup

    async def ask(system: str, user: str, n_items: int) -> dict[str, Any]:
        from .resolver import SCHEMA

        assert caller is not None
        response = await caller.call("accreditation", system, user, model, n_items, SCHEMA)
        return response.data

    search = None
    gemini_key = config.secrets.get("GEMINI_API_KEY") if provider_factory is not None else None
    if gemini_key:
        gemini = GeminiInnSearch(gemini_key, settings.gemini_model, config.prompt("accreditation_inn"))
        search = gemini.find
    elif isinstance(provider, CodexCliProvider):
        search_caller = LlmCaller(provider.with_web_search(), storage.llm_calls, run_id, config.llm.retries,
                                  config.paths.data / "llm_failures")
        search_prompt = config.prompt("accreditation_inn")
        search_schema = SearchResults.model_json_schema()

        async def search_with_codex(batch: list[EmployerQuery]) -> dict[int, list[dict[str, str]]]:
            response = await search_caller.call("accreditation", search_prompt, search_input(batch),
                                                model, len(batch), search_schema)
            return SearchResults.model_validate(response.data).by_employer(len(batch))

        search = search_with_codex

    key = config.secrets.get(settings.dadata_key_env)
    dadata = DaData(key) if key else None
    try:
        resolver = AccreditationResolver(config, storage.accreditation, registry, ask if caller else None, dadata)
        cached = resolver.cached(list(queries))
        limit = settings.max_employers_per_run
        asking = [q for k, q in queries.items() if resolver.needs_llm(cached.get(k), recheck_unknown)][:limit]
        asked: set[str] = set()
        if search is not None:
            due = {query.key: query for query in asking}
            for k, result in cached.items():
                if result.status != YES and searched_entities(result.details) is None:
                    due.setdefault(k, queries[k])
            search_batches = resolver.batches(list(due.values())[:limit])
            results = run_jobs([lambda b=b: search(b) for b in search_batches], config.llm.max_concurrency,
                               cancel_event)
            for batch, result in zip(search_batches, results):
                asked.update(query.key for query in batch)
                if isinstance(result, BaseException):
                    summary.problem = f"IT accreditation: {result}"
                    continue
                for index, entities in result.items():
                    query = batch[index - 1]
                    cached[query.key] = resolver.save_search(query, entities, cached.get(query.key))
            asking = [query for query in asking if query.key not in cached or cached[query.key].status != YES]
        if asking and caller is not None:
            batches = resolver.batches(asking)
            asked.update(query.key for query in asking)
            results = run_jobs([lambda b=b: resolver.resolve(b) for b in batches], config.llm.max_concurrency,
                               cancel_event)
            for result in results:
                if isinstance(result, BaseException):
                    summary.problem = f"IT accreditation: {result}"
                    continue
                for record in result:
                    cached[record.key] = record
        summary.employers_asked = len(asked)
    finally:
        if dadata is not None:
            dadata.close()

    for key_, vacancies in by_key.items():
        result = cached.get(key_)
        for vacancy in vacancies:
            inn = source_inns.get(vacancy.id)
            if result is None and not inn:
                continue
            status, note = (result.status, result.note) if result else (UNKNOWN, "")
            details = result.details if result else {}
            searched = searched_entities(details)
            evidence = ""
            if status == UNKNOWN:
                identifiers = [entity["inn"] for entity in searched or []]
                if inn:
                    identifiers.append(inn)
                if details.get("identified") == "high" and details.get("group_complete") is True:
                    identifiers.extend(inn_digits(entity["inn"]) for entity in details.get("entities", [])
                                       if valid_inn(entity.get("inn")))
                if identifiers:
                    evidence = "no_active_match"
                    if searched or inn or not note:
                        search_note = (f"ИНН {', '.join(dict.fromkeys(identifiers))}. Действующая запись не найдена "
                                       f"в срезе реестра от {registry.snapshot_date}.")
                        note = f"{search_note} {note}".strip()
                elif searched is not None:
                    evidence = "missing"
                    note = f"Веб-поиск не подтвердил ИНН российского юрлица. {note}".strip()
            if _set(vacancy, status, note, evidence):
                storage.vacancies.set_facts(vacancy.id, vacancy.facts)
                changed[vacancy.id] = vacancy
    for vacancy in no_name:
        inn = source_inns.get(vacancy.id)
        note = (f"ИНН из вакансии {inn}. Действующая запись не найдена в срезе реестра от {registry.snapshot_date}."
                if inn else "Работодатель в вакансии не назван, ИНН не указан.")
        if _set(vacancy, UNKNOWN, note, "no_active_match" if inn else "missing"):
            storage.vacancies.set_facts(vacancy.id, vacancy.facts)
            changed[vacancy.id] = vacancy

    return _finish(config, storage, summary, changed)


def _finish(config: AppConfig, storage: Storage, summary: AccreditationSummary,
            changed: dict[int, VacancyRecord]) -> AccreditationSummary:
    from ..pipeline.recalculate import reevaluate

    summary.checked = len(changed)
    summary.moved = reevaluate(config, storage, list(changed.values()), with_text=False) if changed else 0
    log.info("IT accreditation: %d vacancies updated, %d employers asked, %d moved", summary.checked,
             summary.employers_asked, summary.moved)
    return summary


def _set(vacancy: VacancyRecord, status: str, note: str, evidence: str = "") -> bool:
    facts = vacancy.facts
    assert facts is not None
    if (facts.it_accreditation, facts.it_accreditation_note, facts.it_inn_evidence) == (status, note, evidence):
        return False
    facts.it_accreditation = status  # type: ignore[assignment]
    facts.it_accreditation_note = note
    facts.it_inn_evidence = evidence  # type: ignore[assignment]
    return True
