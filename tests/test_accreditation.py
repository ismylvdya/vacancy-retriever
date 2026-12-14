"""IT accreditation (decision of the user 20.11.2026): register lookup, the yes / no / unknown decision, group 8."""

from __future__ import annotations

import asyncio
import json
import threading
from contextlib import closing
from datetime import timedelta
from types import SimpleNamespace

import httpx
import pytest

from vacancy_retriever.accreditation.gemini import GeminiInnSearch
from vacancy_retriever.accreditation.names import compact, normalize, short_name, to_cyrillic, valid_inn
from vacancy_retriever.accreditation.registry import Registry, RegistryRecord, RegistryStore
from vacancy_retriever.accreditation.resolver import (
    AccreditationResolver,
    EmployerQuery,
    candidates_for,
    decide,
)
from vacancy_retriever.accreditation.stage import run_accreditation
from vacancy_retriever.collectors.http import PoliteHttpClient
from vacancy_retriever.config import AppConfig
from vacancy_retriever.llm.base import LlmError, LlmProvider, LlmResponse, LlmUsage
from vacancy_retriever.llm.codex_cli import CodexCliProvider
from vacancy_retriever.scoring.accreditation_text import accreditation_claim
from vacancy_retriever.scoring.engine import ScoringEngine
from vacancy_retriever.scoring.facts import VacancyFacts
from vacancy_retriever.storage import Storage
from vacancy_retriever.storage.vacancies import NewVacancy

from vacancy_retriever.timeutil import utcnow

from .conftest import NOW

SBERBANK = RegistryRecord("7707083893", "1", 'ПУБЛИЧНОЕ АКЦИОНЕРНОЕ ОБЩЕСТВО "СБЕРБАНК РОССИИ"', "Аннулирована",
                          "2022-07-31")
SBERTECH = RegistryRecord("7736632467", "2", 'ОБЩЕСТВО С ОГРАНИЧЕННОЙ ОТВЕТСТВЕННОСТЬЮ "СБЕРТЕХ"', "Действует")
YANDEX = RegistryRecord("7736207543", "3", 'ОБЩЕСТВО С ОГРАНИЧЕННОЙ ОТВЕТСТВЕННОСТЬЮ "ЯНДЕКС"', "Действует")
SBEREGA = RegistryRecord("5000000001", "4", 'ООО "СБЕРЕГАТЕЛЬНЫЕ ТЕХНОЛОГИИ РЕГИОНОВ"', "Действует")


def registry() -> Registry:
    return Registry([SBERBANK, SBERTECH, YANDEX, SBEREGA], "2026-11-03")


def test_names_inn_and_transliteration():
    assert normalize('ООО "СберТех"') == "сбертех" and compact("Сбер Тех") == compact("ООО «СберТех»")
    assert normalize("Публичное акционерное общество «Сбербанк России»") == "сбербанк россии"
    assert short_name('ОБЩЕСТВО С ОГРАНИЧЕННОЙ ОТВЕТСТВЕННОСТЬЮ "ЯНДЕКС"') == 'ООО "ЯНДЕКС"'
    assert to_cyrillic("yandex") == "яндекс" and to_cyrillic("ozon") == "озон"
    assert valid_inn("7707083893") and valid_inn("7736207543")
    assert not valid_inn("7707083894") and not valid_inn("123") and not valid_inn("")


def test_register_finds_a_brand_by_prefix_active_first():
    reg = registry()
    names = [r.name for r in reg.with_prefix("сбер")]
    assert names[0] == SBERTECH.name and SBERBANK.name in names
    assert reg.find_inn("7736207543") == YANDEX and reg.find_name("ООО Яндекс") == [YANDEX]
    found = candidates_for(reg, EmployerQuery("Yandex"), None)
    assert [c["inn"] for c in found] == [YANDEX.inn] and found[0]["register"] == "active"


def test_decision_yes_no_unknown():
    reg = registry()
    # Сбер: the bank is not accredited, its IT company is → yes (the user can be hired by СберТех)
    status, note = decide({"identified": "high", "russian": True, "entities": [
        {"name": "ПАО Сбербанк", "inn": SBERBANK.inn}, {"name": "ООО СберТех", "inn": SBERTECH.inn}]}, reg)
    assert status == "yes" and "СБЕРТЕХ" in note
    # only the annulled bank, the LLM says the group has no other IT entity → no
    bank = {"identified": "high", "russian": True, "group_complete": True, "entities": [{"inn": SBERBANK.inn}]}
    assert decide(bank, reg)[0] == "no"
    # …but a big group may have an unlisted IT subsidiary (VK: «Одноклассники» annulled, ООО «ВК» active) → unknown
    assert decide({**bank, "group_complete": False}, reg)[0] == "unknown"
    assert decide({k: v for k, v in bank.items() if k != "group_complete"}, reg)[0] == "unknown", "old cache rows"
    # The absence of a valid ИНН from a snapshot does not prove lack of accreditation.
    absent = {"identified": "high", "russian": True, "group_complete": True,
              "entities": [{"name": "ООО Ромашка", "inn": "7710140679"}]}
    assert decide(absent, reg)[0] == "unknown"
    # the same but the LLM is not sure which company it is → unknown
    assert decide({**absent, "identified": "medium"}, reg)[0] == "unknown"
    # an invented ИНН (bad check digit) is no proof of anything → unknown
    made_up = {"identified": "high", "russian": True, "group_complete": True,
               "entities": [{"name": "ООО Ромашка", "inn": "7710140678"}]}
    assert decide(made_up, reg)[0] == "unknown"
    # nothing known at all
    assert decide({}, reg)[0] == "unknown"
    # found by name only
    assert decide({"identified": "low", "entities": [{"name": "ООО «Яндекс»", "inn": ""}]}, reg)[0] == "yes"


def test_engine_moves_a_surely_unaccredited_russian_vacancy_to_group_8(config):
    engine = ScoringEngine(config.rules)
    base = dict(title_original="Junior Data Analyst", role_category="data_analyst", seniority="junior",
                stack_overlap="strong", country="Russia", city="Москва", work_format="office",
                employer_type="russian", confidence="high", ad_language="ru")
    assert engine.evaluate(VacancyFacts(**base), None, NOW).group == 7
    assert engine.evaluate(VacancyFacts(**base, it_accreditation="unknown"), None, NOW).group == 7
    assert engine.evaluate(VacancyFacts(**base, it_accreditation="yes"), None, NOW).group == 7
    verdict = engine.evaluate(VacancyFacts(**base, it_accreditation="no"), None, NOW)
    assert (verdict.group, verdict.decision) == (8, "show")
    remote = {**base, "work_format": "remote", "city": "unknown", "it_accreditation": "no"}
    assert engine.evaluate(VacancyFacts(**remote), None, NOW).group == 8
    serbia = {**base, "country": "Serbia", "city": "Belgrade", "it_accreditation": "no"}
    assert engine.evaluate(VacancyFacts(**serbia), None, NOW).group == 1, "only the Russian groups are checked"
    assert config.rules.groups[8].collapsed and config.rules.ordered_groups[-1] == 8


class AnswerProvider(LlmProvider):
    """Answers the accreditation prompt from a dict: employer → answer."""

    name = "fake"

    def __init__(self, answers: dict[str, dict]):
        self.answers = answers
        self.inputs: list[list[dict]] = []

    async def complete_json(self, system, user, model, schema=None) -> LlmResponse:
        payload = json.loads(user)
        self.inputs.append(payload)
        results = [{"input_id": e["input_id"], **self.answers.get(e["employer"], {"identified": "low"})}
                   for e in payload]
        data = {"results": results}
        return LlmResponse(data, LlmUsage(10, 5, 0, 0, model), json.dumps(data), "none")


@pytest.fixture
def env(tmp_paths):
    config = AppConfig(tmp_paths)
    storage = Storage.open(tmp_paths.default_db, tmp_paths.token_log)
    folder = tmp_paths.data / "it_registry"
    folder.mkdir()
    records = [{"inn": r.inn, "ogrn": r.ogrn, "name": r.name, "status": r.status} for r in registry().records]
    (folder / "2026-11-03.json").write_text(json.dumps({"snapshot_date": "2026-11-03", "records": records}))
    (folder / "state.json").write_text(json.dumps({"checked_at": utcnow().isoformat()}))  # no download in tests
    yield config, storage
    storage.db.close()


def add_vacancy(storage, employer: str, **extra) -> int:
    facts = VacancyFacts(title_original="Junior Data Analyst", role_category="data_analyst", seniority="junior",
                         stack_overlap="strong", country="Russia", city="Москва", work_format="office",
                         employer_type="russian", confidence="high", ad_language="ru", employer_name=employer, **extra)
    run_id = storage.runs.start({})
    raw = storage.db.execute(
        "INSERT INTO raw_items(run_id, staged, source_id, external_id, text, collected_at, status)"
        " VALUES (?,0,'s',?,?,?,'scored')", (run_id, f"x{employer}", f"Вакансия {employer}", NOW.isoformat())).lastrowid
    vacancy = NewVacancy(raw, "llm", "Junior Data Analyst", employer, "data_analyst", "junior", "show", None, None,
                         facts, ScoringEngine(AppConfig().rules).evaluate(facts, None, NOW))
    vacancy_id = storage.vacancies.insert(run_id, vacancy)
    storage.runs.commit(run_id, {}, 3650, now=NOW)
    return vacancy_id


def test_stage_marks_the_feed_and_keeps_unconfirmed_employers_visible(env, monkeypatch):
    monkeypatch.setattr("vacancy_retriever.accreditation.stage.load_knowledge", lambda path: {})
    config, storage = env
    sber = add_vacancy(storage, "Сбер")
    romashka = add_vacancy(storage, "Ромашка")
    nobody = add_vacancy(storage, "Неизвестное ООО")
    no_name = add_vacancy(storage, "unknown")
    provider = AnswerProvider({
        "Сбер": {"identified": "high", "russian_company": True, "matching_candidates": ["c1", "c2"],
                 "legal_entities": [{"name": "ПАО Сбербанк", "inn": "7707083893"}], "note": "Сбербанк"},
        "Ромашка": {"identified": "high", "russian_company": True, "matching_candidates": [],
                    "legal_entities": [{"name": "ООО Ромашка", "inn": "7710140679"}],
                    "other_it_entities_possible": False},
    })
    result = run_accreditation(config, storage, lambda: provider, PoliteHttpClient(0, 0), threading.Event())
    assert result.problem is None and result.employers_asked == 3 and len(provider.inputs) == 1
    sent = {e["employer"]: e for e in provider.inputs[0]}
    assert {c["name"] for c in sent["Сбер"]["candidates"]} >= {'ООО "СБЕРТЕХ"'}, "register candidates are offered"
    assert all("source" not in c for c in sent["Сбер"]["candidates"])
    state = {v: storage.vacancies.get(v) for v in (sber, romashka, nobody, no_name)}
    assert state[sber].facts.it_accreditation == "yes" and state[sber].group_no == 7
    assert state[romashka].facts.it_accreditation == "unknown" and state[romashka].group_no == 7
    assert state[romashka].facts.it_inn_evidence == "no_active_match" and state[romashka].user_status == "new"
    assert state[nobody].facts.it_accreditation == "unknown" and state[nobody].group_no == 7
    assert state[no_name].facts.it_accreditation == "unknown" and state[no_name].group_no == 7
    assert state[no_name].facts.it_inn_evidence == "missing"
    from vacancy_retriever.web.views import CardBuilder

    for vacancy_id in (romashka, no_name):
        flags = CardBuilder(config, storage).build(state[vacancy_id]).flags
        assert "ИНН not found" in flags
        assert "ИНН unknown" not in flags
    # cached: a second pass asks nothing; «unknown» is asked again only after recheck_unknown_days
    again = AnswerProvider({})
    assert run_accreditation(config, storage, lambda: again, PoliteHttpClient(0, 0), threading.Event()).employers_asked == 0
    assert again.inputs == []


def test_a_new_register_snapshot_redecides_without_llm(env):
    config, storage = env
    romashka = add_vacancy(storage, "Ромашка")
    provider = AnswerProvider({"Ромашка": {"identified": "high", "russian_company": True,
                                           "legal_entities": [{"name": "ООО Ромашка", "inn": "7710140679"}],
                    "other_it_entities_possible": False}})
    run_accreditation(config, storage, lambda: provider, PoliteHttpClient(0, 0), threading.Event())
    assert storage.vacancies.get(romashka).facts.it_accreditation == "unknown"
    folder = config.paths.data / "it_registry"
    records = json.loads((folder / "2026-11-03.json").read_text())["records"]
    records.append({"inn": "7710140679", "ogrn": "9", "name": 'ООО "РОМАШКА"', "status": "Действует"})
    (folder / "2026-11-20.json").write_text(json.dumps({"snapshot_date": "2026-11-20", "records": records}))
    silent = AnswerProvider({})
    run_accreditation(config, storage, lambda: silent, PoliteHttpClient(0, 0), threading.Event())
    assert silent.inputs == [] and storage.vacancies.get(romashka).facts.it_accreditation == "yes"
    assert storage.vacancies.get(romashka).group_no == 7
    assert storage.vacancies.get(romashka).facts.it_inn_evidence == ""


def test_register_refresh_downloads_only_a_newer_snapshot(tmp_path):
    import httpx

    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        if request.url.path.endswith("/data"):
            return httpx.Response(200, json=[{"name": "2022-09-25.json", "download_url": "https://raw.test/old"},
                                             {"name": "2026-11-03.json", "download_url": "https://raw.test/new"},
                                             {"name": "README.md", "download_url": "https://raw.test/readme"}])
        return httpx.Response(200, json={"snapshot_date": "2026-11-03", "records": []})

    http = PoliteHttpClient(0, 0, transport=httpx.MockTransport(handler))
    store = RegistryStore(tmp_path, "https://api.test/repos/x/contents/data", 7)
    assert store.refresh(http, NOW) is None and (tmp_path / "2026-11-03.json").exists()
    assert calls == ["https://api.test/repos/x/contents/data", "https://raw.test/new"]
    assert store.refresh(http, NOW + timedelta(days=1)) is None and len(calls) == 2, "not due yet"
    assert store.refresh(http, NOW + timedelta(days=8)) is None and len(calls) == 3, "listing only, nothing newer"
    assert store.load().snapshot_date == "2026-11-03"


def test_feed_shows_accreditation_tags(env, monkeypatch):
    from vacancy_retriever.web.views import CardBuilder

    config, storage = env
    vacancy = storage.vacancies.get(add_vacancy(storage, "Сбер", it_accreditation="yes",
                                                it_accreditation_note='ООО "СБЕРТЕХ" (ИНН 7736632467) — в реестре'))
    flags = CardBuilder(config, storage).build(vacancy).flags
    accredited = next(f for f in flags if f == "IT accredited")
    assert accredited.kind == "ok" and "СБЕРТЕХ" in accredited.title
    unchecked = storage.vacancies.get(add_vacancy(storage, "Кто-то"))
    flag = next(f for f in CardBuilder(config, storage).build(unchecked).flags if f == "IT accreditation not checked")
    assert flag.kind == "plain" and "Not checked yet" in flag.title


def test_local_match_survives_missing_register_for_other_employers(tmp_paths, monkeypatch):
    monkeypatch.setattr(RegistryStore, "refresh", lambda *args: None)
    config = AppConfig(tmp_paths)
    storage = Storage.open(tmp_paths.default_db, tmp_paths.token_log)
    unknown = add_vacancy(storage, "Компания вне базы")
    tbank = add_vacancy(storage, "Tinkoff Bank JSC")
    provider = AnswerProvider({})
    result = run_accreditation(config, storage, lambda: provider, PoliteHttpClient(0, 0), threading.Event())
    assert provider.inputs == [] and result.problem and result.checked == 1
    assert storage.vacancies.get(unknown).facts.it_accreditation is None
    assert storage.vacancies.get(tbank).facts.it_accreditation == "yes"
    storage.db.close()


def test_resolver_keeps_employers_missing_from_the_reply_for_later(env):
    config, storage = env

    async def ask(system, user, n):
        return {"results": []}

    resolver = AccreditationResolver(config, storage.accreditation, registry(), ask)
    assert asyncio.run(resolver.resolve([EmployerQuery("Сбер")])) == []
    assert storage.accreditation.get_many(["сбер"]) == {}


def test_the_employer_inn_from_the_source_needs_no_llm(env, monkeypatch):
    """trudvsem gives the employer's ИНН: active in the register → «yes» at once; otherwise the usual check by name."""
    config, storage = env
    monkeypatch.setattr("vacancy_retriever.accreditation.stage.load_knowledge", lambda path: {})
    tech = add_vacancy(storage, "АО Сбертех")
    bank = add_vacancy(storage, "ПАО Сбербанк")
    storage.items.set_meta(storage.vacancies.get(tech).primary_raw_id, "employer_inn", SBERTECH.inn)
    storage.items.set_meta(storage.vacancies.get(bank).primary_raw_id, "employer_inn", SBERBANK.inn)
    provider = AnswerProvider({"ПАО Сбербанк": {"identified": "high", "russian_company": True,
                                                "matching_candidates": [], "legal_entities": []}})
    run_accreditation(config, storage, lambda: provider, PoliteHttpClient(0, 0), threading.Event())
    assert storage.vacancies.get(tech).facts.it_accreditation == "yes"
    assert "ИНН из вакансии" in storage.vacancies.get(tech).facts.it_accreditation_note
    assert [e["employer"] for batch in provider.inputs for e in batch] == ["ПАО Сбербанк"], \
        "an annulled ИНН is not «no» by itself: the group may have an accredited IT company"


def test_local_knowledge_resolves_aliases_before_register_and_llm(env, monkeypatch):
    config, storage = env

    def unexpected(*args):
        pytest.fail("A local match must skip the register and LLM")

    monkeypatch.setattr("vacancy_retriever.accreditation.stage.registry_store", unexpected)
    sber = add_vacancy(storage, "PJSC «SBERBANK»", it_accreditation="no")
    sbertech = add_vacancy(storage, "ООО «Сбер-Тех»")
    alfa = add_vacancy(storage, "ALFA DIGITAL LLC", it_accreditation="yes")
    missing = add_vacancy(storage, "Miractal")
    identified = add_vacancy(storage, "ADIDAS AG")

    http = PoliteHttpClient(0, 0)
    try:
        result = run_accreditation(config, storage, unexpected, http, threading.Event())
    finally:
        http.close()

    assert result.checked == 5 and result.employers_asked == 0
    for vacancy_id in (sber, sbertech):
        facts = storage.vacancies.get(vacancy_id).facts
        assert facts.it_accreditation == "yes"
        assert SBERBANK.inn in facts.it_accreditation_note and SBERTECH.inn in facts.it_accreditation_note
    vacancy = storage.vacancies.get(alfa)
    assert vacancy.group_no == 8 and vacancy.facts.it_accreditation == "no"
    assert "7728168971, 5074075200" in vacancy.facts.it_accreditation_note
    for vacancy_id, evidence in ((missing, "missing"), (identified, "no_active_match")):
        vacancy = storage.vacancies.get(vacancy_id)
        assert vacancy.group_no == 7 and vacancy.facts.it_accreditation == "unknown"
        assert vacancy.facts.it_inn_evidence == evidence


def test_entities_named_without_an_inn_are_found_by_name(env, monkeypatch):
    """The LLM knows «ООО СберТех» but not its ИНН: the register by the exact name gives it → yes."""
    config, storage = env
    vacancy = add_vacancy(storage, "СберЛизинг")
    provider = AnswerProvider({"СберЛизинг": {"identified": "high", "russian_company": True,
                                              "legal_entities": [{"name": 'ООО "СБЕРТЕХ"', "inn": ""}],
                                              "other_it_entities_possible": True}})
    run_accreditation(config, storage, lambda: provider, PoliteHttpClient(0, 0), threading.Event())
    facts = storage.vacancies.get(vacancy).facts
    assert facts.it_accreditation == "yes" and SBERTECH.inn in facts.it_accreditation_note


def test_no_is_blocked_by_an_active_entity_named_like_the_brand(env):
    """VK: the LLM listed only the annulled «Одноклассники» and said «nothing else» — ООО «ВК» is active → unknown."""
    config, storage = env
    folder = config.paths.data / "it_registry"
    data = json.loads((folder / "2026-11-03.json").read_text())
    data["records"] += [{"inn": "7743001840", "ogrn": "7", "name": 'ООО "ВК"', "status": "Действует"},
                        {"inn": "7705773443", "ogrn": "8", "name": 'ООО "ОДНОКЛАССНИКИ"', "status": "Аннулирована"}]
    (folder / "2026-11-03.json").write_text(json.dumps(data))
    vk = add_vacancy(storage, "VK / Одноклассники")
    provider = AnswerProvider({"VK / Одноклассники": {
        "identified": "high", "russian_company": True, "other_it_entities_possible": False,
        "legal_entities": [{"name": "ООО «Одноклассники»", "inn": "7705773443"}]}})
    run_accreditation(config, storage, lambda: provider, PoliteHttpClient(0, 0), threading.Event())
    facts = storage.vacancies.get(vk).facts
    assert facts.it_accreditation == "unknown" and "7743001840" in facts.it_accreditation_note


def test_no_russian_speaking_tag_in_russian_groups(env):
    """Groups 3 / 6 / 7 / 8 mean a Russian employer: the «Russian-speaking» tag there is noise (user 20.11.2026)."""
    config, storage = env
    from vacancy_retriever.web.views import CardBuilder

    vacancy = storage.vacancies.get(add_vacancy(storage, "Сбер"))
    assert vacancy.group_no == 7 and vacancy.facts.russian_link
    assert "Russian-speaking" not in CardBuilder(config, storage).build(vacancy).flags
    vacancy.group_no = 1
    assert "Russian-speaking" in CardBuilder(config, storage).build(vacancy).flags


def test_a_sign_in_the_vacancy_needs_neither_the_register_nor_the_llm(env):
    """ГПХ, an «ИП …» employer or a placeholder name (rules.yaml → no_it_accreditation_signs, 27.11.2026)."""
    config, storage = env
    placeholder = add_vacancy(storage, "крупный российский банк", employer_placeholder=True,
                              no_accreditation_sign="«крупный российский банк» is not a company name")
    provider = AnswerProvider({})
    result = run_accreditation(config, storage, lambda: provider, PoliteHttpClient(0, 0), threading.Event())
    assert result.employers_asked == 0 and provider.inputs == []
    record = storage.vacancies.get(placeholder)
    assert record.group_no == 8 and record.facts.accreditation == "no"
    assert record.facts.it_accreditation is None, "the register was not asked"


@pytest.mark.parametrize(("text", "expected"), [
    ("Мы — аккредитованная IT-компания.", True),
    ("Преимущества:\n• Работа в аккредитованной ИТ‑компании", True),
    ("Мы являемся аккредитованной российской IT-компанией.", True),
    ("Наша компания аккредитована Минцифры.", True),
    ("Для нас важен опыт работы в аккредитованной IT-компании.", False),
    ("Мы сотрудничаем с аккредитованной IT-компанией.", False),
    ("Мы — не аккредитованная IT-компания.", False),
    ("Мы — аккредитованная IT-компания. IT-аккредитация отозвана.", False),
])
def test_accreditation_claim_requires_an_employer_statement(text, expected):
    assert bool(accreditation_claim(text)) is expected


def test_claim_in_saved_description_wins_over_name_and_prior_verdict(env, monkeypatch):
    config, storage = env
    vacancy_id = add_vacancy(storage, "ALFA DIGITAL LLC", it_accreditation="no",
                             no_accreditation_sign="The vacancy mentions «ГПХ»")
    record = storage.vacancies.get(vacancy_id)
    assert record.group_no == 8
    detail = "О вакансии\n" + "Обязанности и требования. " * 60 + "\nМы — аккредитованная IT-компания."
    storage.db.execute("UPDATE raw_items SET detail_text = ? WHERE id = ?", (detail, record.primary_raw_id))

    def unexpected(*args):
        pytest.fail("No register or provider should be needed")

    monkeypatch.setattr("vacancy_retriever.accreditation.stage.registry_store", unexpected)
    with closing(PoliteHttpClient(0, 0)) as http:
        summary = run_accreditation(config, storage, unexpected, http, threading.Event())
    saved = storage.vacancies.get(vacancy_id)
    assert summary.checked == 1 and saved.group_no == 7
    assert saved.facts.accreditation == "yes" and "В вакансии" in saved.facts.accreditation_note


def test_gemini_upgrades_a_cached_unknown_when_any_valid_inn_is_active(env, monkeypatch):
    config, storage = env
    vacancy_id = add_vacancy(storage, "ИТ-бренд")
    provider = AnswerProvider({})
    with closing(PoliteHttpClient(0, 0)) as http:
        run_accreditation(config, storage, lambda: provider, http, threading.Event())
        assert storage.vacancies.get(vacancy_id).facts.accreditation == "unknown"
        monkeypatch.setattr(config, "secrets", SimpleNamespace(get={"GEMINI_API_KEY": "test"}.get))
        provider.inputs.clear()

        async def find(self, batch):
            assert [q.employer for q in batch] == ["ИТ-бренд"]
            return {1: [{"name": SBERBANK.name, "inn": SBERBANK.inn},
                        {"name": SBERTECH.name, "inn": SBERTECH.inn}]}

        monkeypatch.setattr(GeminiInnSearch, "find", find)
        summary = run_accreditation(config, storage, lambda: provider, http, threading.Event())
        assert summary.employers_asked == 1 and provider.inputs == []
        facts = storage.vacancies.get(vacancy_id).facts
        assert facts.accreditation == "yes" and SBERTECH.inn in facts.accreditation_note
        assert SBERBANK.inn not in facts.accreditation_note
        assert run_accreditation(config, storage, lambda: provider, http, threading.Event()).employers_asked == 0


@pytest.mark.parametrize("grounded", [True, False])
def test_gemini_reads_only_grounded_structured_json(monkeypatch, grounded):
    async_client = httpx.AsyncClient

    def respond(request):
        body = json.loads(request.content)
        assert request.headers["x-goog-api-key"] == "test"
        assert body["tools"] == [{"type": "google_search"}]
        assert body["response_format"]["mime_type"] == "application/json"
        assert body["store"] is False
        assert "private detail" not in body["input"]
        data = {"results": [{"input_id": 1, "legal_entities": [
            {"name": SBERTECH.name, "inn": SBERTECH.inn},
            {"name": "Wrong checksum", "inn": "1234567890"},
        ]}]}
        steps = [{"type": "google_search_result"}] if grounded else []
        steps.append({"type": "model_output", "content": [{"type": "text", "text": json.dumps(data)}]})
        return httpx.Response(200, json={"steps": steps})

    monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: async_client(
        transport=httpx.MockTransport(respond), **kwargs))
    search = GeminiInnSearch("test", "test-model", "Use Google Search")
    queries = [EmployerQuery("Сбер", {"text": "private detail", "city": "Москва"})]
    if grounded:
        assert asyncio.run(search.find(queries)) == {1: [{"name": SBERTECH.name, "inn": SBERTECH.inn}]}
    else:
        with pytest.raises(LlmError, match="Google Search did not run"):
            asyncio.run(search.find(queries))


@pytest.mark.parametrize("search_fails", [False, True])
def test_gemini_without_active_inn_leaves_legacy_resolution_available(env, monkeypatch, search_fails):
    config, storage = env
    monkeypatch.setattr(config, "secrets", SimpleNamespace(get={"GEMINI_API_KEY": "test"}.get))
    vacancy_id = add_vacancy(storage, "Яндекс")
    provider = AnswerProvider({"Яндекс": {"identified": "high", "matching_candidates": ["c1"]}})

    async def find(self, batch):
        if search_fails:
            raise LlmError("Gemini ИНН search: HTTP 429")
        return {1: [{"name": SBERBANK.name, "inn": SBERBANK.inn}]}

    monkeypatch.setattr(GeminiInnSearch, "find", find)
    with closing(PoliteHttpClient(0, 0)) as http:
        summary = run_accreditation(config, storage, lambda: provider, http, threading.Event())
    assert summary.employers_asked == 1 and len(provider.inputs) == 1
    assert bool(summary.problem) is search_fails
    assert storage.vacancies.get(vacancy_id).facts.accreditation == "yes"


def test_accreditation_uses_codex_search_without_a_gemini_key(env, monkeypatch):
    config, storage = env
    vacancy_id = add_vacancy(storage, "Бренд СберТеха")
    calls = []

    async def complete(self, system, user, model, schema=None):
        calls.append(self._web_search)
        assert json.loads(user)[0]["employer"] == "Бренд СберТеха"
        assert "legal_entities" in json.dumps(schema)
        data = {"results": [{"input_id": 1, "legal_entities": [{"name": SBERTECH.name, "inn": SBERTECH.inn}]}]}
        return LlmResponse(data, LlmUsage(10, 5, model=model), json.dumps(data), "chatgpt")

    monkeypatch.setattr(CodexCliProvider, "complete_json", complete)
    provider = CodexCliProvider(config.llm.codex_cli, config.paths.llm_cwd, config.llm.stage_models.resume)
    with closing(PoliteHttpClient(0, 0)) as http:
        summary = run_accreditation(config, storage, lambda: provider, http, threading.Event())
    assert summary.problem is None and calls == [True]
    facts = storage.vacancies.get(vacancy_id).facts
    assert facts.accreditation == "yes" and SBERTECH.inn in facts.accreditation_note


def test_search_results_without_an_active_match_explain_the_gap(env, monkeypatch):
    config, storage = env
    with_inn = add_vacancy(storage, "Ромашка")
    without_inn = add_vacancy(storage, "Неизвестный бренд")
    monkeypatch.setattr(config, "secrets", SimpleNamespace(get={"GEMINI_API_KEY": "test"}.get))

    async def find(self, batch):
        return {index: [{"name": "ООО Ромашка", "inn": "7710140679"}] if query.employer == "Ромашка" else []
                for index, query in enumerate(batch, 1)}

    monkeypatch.setattr(GeminiInnSearch, "find", find)
    with closing(PoliteHttpClient(0, 0)) as http:
        run_accreditation(config, storage, lambda: AnswerProvider({}), http, threading.Event())
    rows = {record.id: record.facts for record in storage.vacancies.feed()}
    assert rows[with_inn].it_inn_evidence == "no_active_match"
    assert "7710140679" in rows[with_inn].it_accreditation_note and "2026-11-03" in rows[with_inn].it_accreditation_note
    assert rows[without_inn].it_inn_evidence == "missing"
    assert "не подтвердил ИНН" in rows[without_inn].it_accreditation_note
    assert {row.accreditation for row in rows.values()} == {"unknown"}
