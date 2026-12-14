"""SuperJob vacancy alerts and public vacancy descriptions."""

from __future__ import annotations

import base64
import binascii
import json
import re
from email.message import Message
from urllib.parse import parse_qs, urlsplit

from bs4 import BeautifulSoup

from ...base import DetailPage
from ...http import PoliteHttpClient
from . import IgnoreLetter, ParsedVacancy, UnknownLetter, clean, html_soup, is_bulk, register_parser

_HOST = "www.superjob.ru"
_REDIRECT = re.compile(r"/ml/r/([A-Za-z0-9_-]+=*)/?")
_VACANCY = re.compile(r"/vakansii/[^/\s]+-([0-9]+)\.html")
_BY_ID = "/vacancy/show.html"
_EXPERIENCE_LABEL = re.compile(r"опыт работы\b.{0,60}", re.I)


def real_path(href: str) -> str:
    """Decode the tracking path without opening the link or keeping its login token."""
    try:
        parts = urlsplit(href)
    except ValueError:
        return ""
    if parts.netloc.lower() not in ("", "superjob.ru", _HOST) or parts.scheme not in ("", "https", "http"):
        return ""
    match = _REDIRECT.fullmatch(parts.path)
    if not match:
        return href
    encoded = match.group(1)
    try:
        return base64.urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4)).decode("utf-8", "replace")
    except (binascii.Error, ValueError):
        return ""


def vacancy_link(href: str) -> tuple[str, str] | None:
    """Return a public vacancy URL and its ID, leaving out all tracking and login parameters."""
    try:
        parts = urlsplit(real_path(href))
    except ValueError:
        return None
    if parts.netloc.lower() not in ("", "superjob.ru", _HOST) or parts.scheme not in ("", "https", "http"):
        return None
    if match := _VACANCY.fullmatch(parts.path):
        return f"https://{_HOST}{parts.path}", match.group(1)
    if parts.path == _BY_ID:
        ids = parse_qs(parts.query, keep_blank_values=True).get("id", [])
        if len(ids) == 1 and re.fullmatch(r"[0-9]+", ids[0]):
            return f"https://{_HOST}{_BY_ID}?id={ids[0]}", ids[0]
    return None


@register_parser("superjob")
def parse(message: Message) -> list[ParsedVacancy]:
    vacancies: list[ParsedVacancy] = []
    seen: set[str] = set()
    links = html_soup(message).find_all("a", href=True)
    for link in sorted(links, key=lambda link: not link.find_parent(["h1", "h2"])):
        target = vacancy_link(link["href"])
        title = clean(link.get_text(" "))
        if not target or not title or target[1] in seen:
            continue
        url, vacancy_id = target
        seen.add(vacancy_id)
        block = link.find_parent(["tr", "td", "div"]) or link
        lines = [line for line in (clean(t) for t in block.stripped_strings) if line and line != title]
        company, location = "", ""
        if link.find_parent(["h1", "h2"]):
            for line in lines:
                if employer := re.fullmatch(r"(.+),\s+г\.\s*(.+)", line):
                    company, location = employer.groups()
                    break
        text = "\n".join([title, *lines[:4], "SuperJob — подборка вакансий (Россия)"])
        vacancies.append(ParsedVacancy(title=title, url=url, company=company, location=location,
                                       text=text, key=f"superjob:{vacancy_id}", detail_url=url))
    if vacancies:
        return vacancies
    if is_bulk(message):
        raise IgnoreLetter("SuperJob promo without vacancies")
    raise UnknownLetter("SuperJob letter without vacancies")


def fetch_page(http: PoliteHttpClient, url: str) -> DetailPage | None:
    target = vacancy_link(url)
    if target is None:
        return None
    response = http.get(target[0])
    final = vacancy_link(str(response.url))
    if final is None or final[1] != target[1]:
        return None
    soup = BeautifulSoup(response.content, "lxml")
    header = soup.select_one(".f-test-vacancy-base-info")
    labels = list(dict.fromkeys(line for line in header.stripped_strings
                                if _EXPERIENCE_LABEL.fullmatch(line))) if header else []
    for script in soup.find_all("script", type="application/ld+json"):
        try:
            posting = json.loads(script.string or "")
        except json.JSONDecodeError:
            continue
        if not isinstance(posting, dict) or posting.get("@type") != "JobPosting":
            continue
        description = posting.get("description")
        if isinstance(description, str):
            text = "\n".join(BeautifulSoup(description, "lxml").stripped_strings)
            if text:
                return DetailPage(text, labels)
    return None
