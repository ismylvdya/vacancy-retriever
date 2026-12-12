"""Accreditation claims made by the hiring company in a vacancy."""

import re

_IT = r"(?:[iи][tт]|айти)"
_ORG = rf"(?:{_IT}[\s‐‑–—-]*(?:компани\w+|организаци\w+)|компани\w+ в сфере {_IT})"
_ACCREDITED = r"акк?редитованн?\w*"
_CLAIM = re.compile(
    rf"(?:^|[.!?;:\n•])[^\w\n]*(?:"
    rf"(?:(?:мы|наша компания)\s*[—–-]?\s*(?:являемся\s+|является\s+)?|работа\s+в\s+)?"
    rf"(?:российск\w+\s+)?{_ACCREDITED}\s+(?:минцифры\s+)?(?:российск\w+\s+)?{_ORG}"
    rf"|(?:мы\s+)?{_ORG}\s*[,]?\s+{_ACCREDITED}(?:\s+минцифры)?"
    rf"|(?:мы|наша компания)\s*[—–-]?\s*{_ACCREDITED}\s+минцифры"
    rf"|(?:мы|наша компания)\s+(?:имеем|имеет|получили|получила)\s+"
    rf"(?:{_IT}[\s‐‑–—-]+аккредитацию|аккредитацию\s+минцифры)"
    rf"|{_IT}[\s‐‑–—-]+аккредитация\s*(?:минцифры\s*)?[:—–-]?\s*(?:есть|действует)"
    rf")\b",
    re.IGNORECASE,
)
_NEGATION = re.compile(
    rf"\b(?:не\s+{_ACCREDITED}(?:\s+минцифры)?\s+(?:российск\w+\s+)?{_ORG}|"
    rf"{_ORG}\s+не\s+{_ACCREDITED}|"
    rf"(?:без|нет)\s+(?:{_IT}[\s‐‑–—-]+аккредитации|аккредитации\s+минцифры)|"
    rf"(?:{_IT}[\s‐‑–—-]+аккредитация|аккредитация\s+минцифры)\s+(?:отозвана|аннулирована|истекла|отсутствует))\b",
    re.IGNORECASE,
)


def accreditation_claim(text: str) -> str:
    match = _CLAIM.search(text)
    if match is None or _NEGATION.search(text):
        return ""
    claim = " ".join(match.group().strip(" .!?;:\n•‐‑–—-\t").split())
    return f"В вакансии: «{claim}»"
