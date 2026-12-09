from __future__ import annotations

import re
from urllib.parse import urljoin

import httpx
from bs4 import BeautifulSoup

from ..config import AvailabilityRule
from .email.parsers.superjob import real_path
from .http import BlockedError, ForbiddenDomainError, PoliteHttpClient

_GONE = {404, 410}
_REDIRECTS = {301, 302, 303, 307, 308}
_DENIED = re.compile(
    r"captcha|access denied|request blocked|verify (?:you are|that you are)|"
    r"доступ (?:ограничен|запрещ[её]н)|подтвердите, что вы не робот",
    re.I,
)


class VacancyAvailability:
    def __init__(self, rules: dict[str, AvailabilityRule], http: PoliteHttpClient):
        self._rules = rules
        self._http = http
        self._outcomes: dict[str, str | None] = {}
        self._blocked_hosts: set[str] = set()

    def check(self, links: list[str]) -> str | None:
        targets = dict.fromkeys(target for link in links if (target := self._target(link)))
        evidence = []
        for url, host, identity in targets:
            if url not in self._outcomes:
                self._outcomes[url] = self._probe(url, host, identity)
            result = self._outcomes[url]
            if result == "archived":
                return result
            evidence.append(result)
        return evidence[0] if evidence and all(evidence) else None

    def _target(self, link: str) -> tuple[str, str, str] | None:
        try:
            url = httpx.URL(link)
        except httpx.InvalidURL:
            return None
        host = url.host.removeprefix("www.")
        rule = self._rules.get(host)
        if not rule or url.scheme != "https" or url.userinfo or url.port is not None:
            return None
        if host == "superjob.ru" and url.path.startswith("/ml/r/"):
            try:
                decoded = httpx.URL(real_path(link))
            except httpx.InvalidURL:
                return None
            if decoded.host and decoded.host.removeprefix("www.") != host:
                return None
            url = url.copy_with(path=decoded.path, query=decoded.query)
        match = rule.vacancy_path.fullmatch(url.path)
        if not match:
            return None
        identity = match.groupdict().get("id")
        if host == "superjob.ru" and not identity:
            identity = url.params.get("id")
            if not identity or not re.fullmatch(r"[0-9]+", identity):
                return None
            url = url.copy_with(params={"id": identity}, fragment=None)
        else:
            url = url.copy_with(query=None, fragment=None)
        return str(url), host, identity or url.path

    def _probe(self, url: str, host: str, identity: str) -> str | None:
        if host in self._blocked_hosts:
            return None
        for _ in range(3):
            try:
                response = self._http.get(url)
            except BlockedError as exc:
                if exc.alert != "http_403":
                    self._blocked_hosts.add(host)
                return None
            except httpx.HTTPStatusError as exc:
                response = exc.response
            except (httpx.RequestError, ForbiddenDomainError):
                return None
            if response.status_code in _REDIRECTS:
                try:
                    redirected = urljoin(url, response.headers.get("location", ""))
                except ValueError:
                    return None
                target = self._target(redirected)
                if not target or target[1:] != (host, identity) or target[0] == url:
                    return None
                url = target[0]
                continue
            return self._classify(response, self._rules[host])
        return None

    @staticmethod
    def _classify(response: httpx.Response, rule: AvailabilityRule) -> str | None:
        status = response.status_code
        if status not in _GONE and (not response.is_success or not rule.archive_text):
            return None
        if response.history or response.headers.get("cf-mitigated") == "challenge":
            return None
        html = "html" in response.headers.get("content-type", "")
        if status in _GONE:
            if _DENIED.search(response.text[:6000]):
                return None
            return f"http_{status}"
        if not html:
            return None
        soup = BeautifulSoup(response.content, "lxml")
        for element in soup.select(rule.archive_selectors):
            if rule.before_title and element.name == "h1":
                break
            if element.find(["h1", "main", "section", "article"]) or element.find_parent(
                ["template", "noscript", "script"]
            ):
                continue
            label = " ".join(element.get_text(" ", strip=True).split())
            if rule.archive_text and rule.archive_text.fullmatch(label):
                return "archived"
        return None
