from __future__ import annotations

import base64
import threading

import httpx
import pytest

from vacancy_retriever.collectors.availability import VacancyAvailability
from vacancy_retriever.collectors.base import RawItem, RunCancelled
from vacancy_retriever.collectors.http import PoliteHttpClient
from vacancy_retriever.config import AppConfig
from vacancy_retriever.pipeline.availability import check_feed_availability
from vacancy_retriever.pipeline.manager import AlreadyRunning, RunManager
from vacancy_retriever.pipeline.runner import RunOptions
from vacancy_retriever.storage import Storage
from vacancy_retriever.storage.vacancies import NewVacancy

HH = "https://hh.ru/vacancy/"


@pytest.fixture
def mock_sites(monkeypatch):
    def install(handler):
        def client(**options):
            return PoliteHttpClient(0, 0, transport=httpx.MockTransport(handler), **options)

        monkeypatch.setattr("vacancy_retriever.pipeline.availability.PoliteHttpClient", client)
        return client(retries=0, follow_redirects=False)

    return install


@pytest.mark.parametrize(("url", "status", "body", "reason"), [
    (HH + "1", 200, '<h1 data-qa="vacancy-title">Аналитик <span>В архиве с 3 ноября 2026</span></h1>', "archived"),
    (HH + "1", 200, '<h2 data-qa="title">Вакансия в архиве</h2><button>Откликнуться</button>', "archived"),
    ("https://career.habr.com/vacancies/1", 200, '<div>Вакансия в архиве</div>', "archived"),
    ("https://youngjunior.ru/data/jobs/1", 200, '<span>Вакансия в архиве с 3 ноября 2026</span><h1>Аналитик</h1>',
     "archived"),
    ("https://hirify.me/jobs/1-analitik", 200, '<div>This vacancy is archived</div><h1>Аналитик</h1>', "archived"),
    ("https://www.superjob.ru/vakansii/data-1.html", 200, '<span>Вакансия перемещена в архив</span><h1>Data</h1>',
     "archived"),
    ("https://career.habr.com/vacancies/1", 200, '<h1>Вакансия</h1><p>Вакансия в архиве</p>', None),
    (HH + "1", 200, '<h1 data-qa="vacancy-title">Работа в архиве</h1>', None),
    (HH + "1", 200, '<h1>Ошибка 404</h1>', None),
    (HH + "1", 404, '<h1>Ошибка 404</h1>', "http_404"),
    (HH + "1", 410, '<h1>Page gone</h1>', "http_410"),
    (HH + "1", 404, '<h1>Verify you are human</h1>', None),
    (HH + "1", 404, '<h1>Access denied</h1>', None),
    (HH + "1", 403, '<h2 data-qa="title">Вакансия в архиве</h2>', None),
    (HH + "1", 429, '<h2 data-qa="title">Вакансия в архиве</h2>', None),
    (HH + "1", 503, '<h2 data-qa="title">Вакансия в архиве</h2>', None),
])
def test_only_confirmed_availability_signals(config, mock_sites, url, status, body, reason):
    client = mock_sites(lambda r: httpx.Response(status, text=body, headers={"Content-Type": "text/html"}))
    try:
        assert VacancyAvailability(config.sources.availability, client).check([url]) == reason
    finally:
        client.close()


def test_only_same_vacancy_redirect_is_followed_and_tracking_is_stripped(config, mock_sites):
    seen = []
    valid = "https://www.superjob.ru/vacancy/show.html?id=11"
    search = "https://www.superjob.ru/vacancy/show.html?id=12"
    encoded = base64.urlsafe_b64encode(b"/vacancy/show.html?id=11&id_subs=123").decode()

    def handler(request):
        seen.append(str(request.url))
        if str(request.url) == valid:
            return httpx.Response(302, headers={"location": "/vakansii/data-11.html"})
        if str(request.url) == search:
            return httpx.Response(302, headers={"location": "/vacancy/search/"})
        assert request.url.path == "/vakansii/data-11.html"
        return httpx.Response(410)

    client = mock_sites(handler)
    try:
        checker = VacancyAvailability(config.sources.availability, client)
        assert checker.check([f"https://www.superjob.ru/ml/r/{encoded}/?i=login-token"]) == "http_410"
        assert checker.check([search]) is None
        assert checker.check(["https://get-works.ru/job-detail.php?vac=11", "https://linkedin.com/jobs/view/11"]) is None
        assert seen == [valid, "https://www.superjob.ru/vakansii/data-11.html", search]
    finally:
        client.close()


def test_inconclusive_alternative_keeps_vacancy_in_feed(config, mock_sites):
    def handler(request):
        if request.url.path == "/vacancy/2":
            raise httpx.ReadTimeout("timed out", request=request)
        return httpx.Response(404)

    client = mock_sites(handler)
    try:
        checker = VacancyAvailability(config.sources.availability, client)
        assert checker.check([HH + "1", HH + "2"]) is None
        assert checker.check([HH + "1"]) == "http_404"
    finally:
        client.close()


@pytest.mark.parametrize("status", [200, 403, 404])
def test_one_archive_marker_is_enough_regardless_of_link_order(config, mock_sites, status):
    def handler(request):
        if request.url.path == "/vacancy/2":
            return httpx.Response(200, text='<h2 data-qa="title">Вакансия в архиве</h2>',
                                  headers={"Content-Type": "text/html"})
        return httpx.Response(status)

    client = mock_sites(handler)
    try:
        checker = VacancyAvailability(config.sources.availability, client)
        assert checker.check([HH + "1", HH + "2"]) == "archived"
        assert checker.check([HH + "2", HH + "1"]) == "archived"
    finally:
        client.close()


def add_vacancy(storage, run_id, number, url):
    raw_id = storage.items.insert(run_id, RawItem("site", number, url, "Job description", None), "scored")
    vacancy_id = storage.vacancies.insert(
        run_id, NewVacancy(raw_id, "llm", "Data Analyst", "Employer", "ds_ml", "junior", "show", None, None)
    )
    storage.vacancies.attach_source(run_id, vacancy_id, raw_id, "site", url)
    return vacancy_id


def test_marks_staged_and_committed_feed_separately(tmp_paths, mock_sites):
    mock_sites(lambda r: httpx.Response(410 if r.url.path == "/vacancy/1" else 200)).close()
    config = AppConfig(tmp_paths)
    storage = Storage.open(tmp_paths.default_db, tmp_paths.token_log)
    old_run = storage.runs.start({})
    existing = add_vacancy(storage, old_run, "1", HH + "1")
    storage.runs.commit(old_run, {}, 30)
    run_id = storage.runs.start({})
    staged = add_vacancy(storage, run_id, "2", HH + "1")
    working = add_vacancy(storage, run_id, "3", HH + "2")
    updates = []

    def progress(checked, total):
        updates.append((checked, total))

    assert check_feed_availability(config, storage, threading.Event(), progress, run_id=run_id) == 1
    assert updates == [(0, 2), (1, 2), (2, 2)]
    assert storage.vacancies.feed_count() == 1
    assert sum(storage.vacancies.new_in_feed_for_run(run_id).values()) == 1
    storage.runs.commit(run_id, {}, 30)
    assert {v.id for v in storage.vacancies.feed()} == {existing, working}

    cancel = threading.Event()
    with pytest.raises(RunCancelled):
        check_feed_availability(config, storage, cancel, lambda n, total: cancel.set() if n else None)
    assert storage.vacancies.feed_count() == 2
    updates.clear()
    count = check_feed_availability(config, storage, threading.Event(), progress, vacancy_ids={existing, staged})
    assert count == 1
    assert updates == [(0, 1), (1, 1)]
    assert [v.id for v in storage.vacancies.feed()] == [working]
    assert [tuple(r) for r in storage.db.query(
        "SELECT id, user_status, unavailable_reason FROM vacancies WHERE unavailable_reason IS NOT NULL ORDER BY id"
    )] == [(existing, "new", "http_410"), (staged, "new", "http_410")]
    storage.db.close()


def test_manual_check_reports_progress_and_shares_run_lock(tmp_paths, monkeypatch):
    config = AppConfig(tmp_paths)
    storage = Storage.open(tmp_paths.default_db, tmp_paths.token_log)
    manager = RunManager(config, storage)
    started, finish = threading.Event(), threading.Event()

    def check(config, storage, cancel, update, *, vacancy_ids):
        assert vacancy_ids == {1, 2, 3}
        update(1, 3)
        started.set()
        assert finish.wait(5)
        update(3, 3)
        return 2

    monkeypatch.setattr("vacancy_retriever.pipeline.manager.check_feed_availability", check)
    manager.start_availability_check({1, 2, 3})
    try:
        assert started.wait(5)
        status = manager.status()
        assert status["operation"] == "feed_availability"
        assert status["message"] == "Checked 1/3 vacancies"
        assert status["percent"] == 33.3
        with pytest.raises(AlreadyRunning):
            manager.start(RunOptions(notify=False))
    finally:
        finish.set()
        manager._thread.join(5)
    status = manager.status()
    assert not status["running"]
    assert status["message"] == "Checked 3/3 vacancies · 2 removed from Feed"
    assert status["last_run"] is None
    storage.db.close()
