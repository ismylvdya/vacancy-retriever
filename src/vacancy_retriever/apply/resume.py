from __future__ import annotations

import json
import logging
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from ..llm.base import LlmError, LlmProvider
from ..storage.llm_calls import LlmCallRecord, LlmCallRepository
from .models import ApplyError, Materials, VacancyDossier

log = logging.getLogger(__name__)

CV_LINK_MARKER = "[ВСТАВИТЬ]"
PLACEHOLDER = re.compile(r"\[ВСТАВИТЬ\]|(?:❗️?)+\s*ВСТАВИТЬ\s*(?:❗️?)+")
_PDF_LINE = re.compile(r"^PDF: (.+?)\s+pages=(\d+)", re.M)
_STRAIGHT_QUOTES = str.maketrans({quote: '"' for quote in "\u00ab\u00bb\u201c\u201d\u201e\u201f\u2039\u203a"})
_LETTER_PUNCTUATION = str.maketrans({
    **dict.fromkeys("‒–—―−←→↔⇒⟶➜", "--"),
    **dict.fromkeys("‘’‚‛", "'"),
    **dict.fromkeys("\u00a0\u2009\u202f", " "),
    "…": "...", "•": "-", "‑": "-",
})
_MARKDOWN_LINK = re.compile(
    r"""!?\[(?:\\.|\[[^\]\n]*\]|[^\[\]\\\n])*\]\([ \t]*
    (?:<(?P<angle>(?:https?://|mailto:)[^<>\s]+)>|
        (?P<bare>(?:https?://|mailto:)(?:\\[()]|[^\s()\\<>]|\([^()\s]*\))+))
    (?:[ \t]+(?:"[^"\n]*"|'[^'\n]*'|\([^()\n]*\)))?[ \t]*\)""",
    re.VERBOSE,
)
_MARKDOWN_AUTOLINK = re.compile(r"<((?:https?://|mailto:)[^<>\s]+)>")
_LETTER_URL = re.compile(r"((?:https?://|mailto:)[^<>\s]+)")

APP_RULES = """You are running inside the Vacancy Retriever app, without tools: you cannot run commands or read files.
The supplied resume-tailor instructions contain all the reference material for this request.
The app runs `build.py build` itself when a CV is requested.

%(request)s Follow the skill's decisions and honesty rules exactly.

If the company is not stated, never write "Unknown" (or "unknown", «Неизвестно») anywhere: leave "company" empty
("") in the selection, greet neutrally (RU «Добрый день!», EN «Dear Hiring Team,») and do not name a company in the
letter or the CV title.

Reply with ONE JSON object and nothing else:
{%(selection_key)s%(letter_key)s
 "skills": [<3-%(max)d key hard skills / tools the VACANCY requires, short canonical names (Python, SQL, A/B testing),
            most important first, in the vacancy's terms — not limited to the candidate's skills>]}"""


WITH_LETTER = {
    "request": "The user has explicitly asked for BOTH the tailored resume and a motivation letter for this vacancy. "
               "Use the motivation-letter format from references/letters.md.",
    "letter_key": '\n "letter": "<the letter as plain text without a code fence, ending with the verbatim Резюме/CV '
                  '[ВСТАВИТЬ] and GitHub lines>",',
}
CV_ONLY = {"request": "The user has asked ONLY for the tailored resume: no cover letter.", "letter_key": ""}
SELECTION_KEY = '"selection": <selection.json exactly as in the skill\'s schema, valid JSON without comments>,'


MANUAL_RULES = """You are running inside the Vacancy Retriever app, without tools. This vacancy is NON-IT (manual /
trade / hands-on work), so by the resume-tailor skill no resume is built: write ONLY the cover letter, following the
«Non-IT letters» section of references/letters.md below (and the rules that section says still apply).

The letter is ALWAYS in Russian, whatever the language of the vacancy. Never invent what the user has not stated; a
requirement he cannot honestly cover is simply not claimed.

If the company is not stated, never write "Unknown" (or "unknown", «Неизвестно»): greet neutrally («Добрый день!») and
do not name a company in the letter.

Reply with ONE JSON object and nothing else:
{"letter": "<the letter as plain text without a code fence, ending with the verbatim Telegram / WhatsApp line>",
 "skills": [<3-%(max)d key skills / tools the VACANCY requires, short names, most important first, in Russian>]}"""


SKILLS_RULES = """You read one job vacancy and list the key hard skills / tools it requires: 3-%(max)d short canonical
names (Python, SQL, A/B testing, Airflow), most important first, in the vacancy's own terms. Reply with ONE JSON
object and nothing else: {"skills": ["…", "…"]}"""


class ResumeSkill:
    """The user's resume-tailor Claude skill: its instructions are the prompt, its build.py makes the PDF."""

    def __init__(self, skill_dir: Path, tex_bin_dir: Path | None = None, tex_cache_dir: Path | None = None):
        self.skill_dir = skill_dir
        self.tex_bin_dir = tex_bin_dir
        self.tex_cache_dir = tex_cache_dir

    @property
    def script(self) -> Path:
        return self.skill_dir / "scripts" / "build.py"

    def _check(self) -> None:
        if not self.script.exists():
            raise ApplyError(f"resume-tailor skill not found in {self.skill_dir} (config/apply.yaml → resume.skill_dir)",
                             kind="setup")

    def _env(self) -> dict[str, str]:
        env = dict(os.environ)
        if self.tex_bin_dir:
            env["PATH"] = f"{self.tex_bin_dir}{os.pathsep}{env.get('PATH', '')}"
        if self.tex_cache_dir:  # Tectonic's packages stay in the project (.cache/tectonic), not in ~/Library/Caches
            env["TECTONIC_CACHE_DIR"] = str(self.tex_cache_dir)
        return env

    def _run(self, *args: str, timeout: int) -> str:
        self._check()
        result = subprocess.run([sys.executable, str(self.script), *args], capture_output=True, text=True,
                                env=self._env(), timeout=timeout, cwd=self.skill_dir)
        if result.returncode != 0:
            raise ApplyError(f"build.py {args[0]} failed: {(result.stdout + result.stderr).strip()[-400:]}")
        return result.stdout

    def instructions(self) -> str:
        self._check()
        parts = []
        for name in ("SKILL.md", "references/letters.md", "references/projects_facts.md"):
            path = self.skill_dir / name
            if path.exists():
                parts.append(f"===== {name} =====\n{path.read_text(encoding='utf-8')}")
        return "\n\n".join(parts)

    def letters(self) -> str:
        """references/letters.md for a hands-on vacancy; an old copy of the skill without its rules is a setup error."""
        self._check()
        path = self.skill_dir / "references" / "letters.md"
        text = path.read_text(encoding="utf-8") if path.exists() else ""
        if "Non-IT letters" not in text:
            raise ApplyError(f"No «Non-IT letters» rules in {path}: an old copy of the skill? "
                             "(config/apply.yaml → resume.skill_dir)", kind="setup")
        return f"===== references/letters.md =====\n{text}"

    def catalog(self) -> str:
        return self._run("catalog", timeout=60)

    def build(self, selection: dict[str, Any], out_dir: Path) -> tuple[Path, str | None]:
        """Compiles the one-page CV. Returns the PDF and a warning (e.g. it did not fit one page)."""
        path = self._env()["PATH"]
        if not (shutil.which("tectonic", path=path) or shutil.which("xelatex", path=path)):
            raise ApplyError("Neither tectonic nor xelatex found: brew install tectonic (docs/APPLY.md)", kind="setup")
        out_dir.mkdir(parents=True, exist_ok=True)
        # The skill's own schema shows "section_order": null, but build.py fails on a null: optional keys are dropped.
        selection = {key: value for key, value in selection.items() if value is not None}
        if str(selection.get("company", "")).strip().casefold() in {"unknown", "неизвестно", "n/a", "na", "-"}:
            selection["company"] = ""  # never «Unknown» in the file name
        selection_path = out_dir / "selection.json"
        selection_path.write_text(json.dumps(selection, ensure_ascii=False, indent=1), encoding="utf-8")
        output = self._run("build", str(selection_path), "--out", str(out_dir), timeout=300)
        match = _PDF_LINE.search(output)
        if not match or not Path(match.group(1)).exists():
            raise ApplyError(f"build.py produced no PDF: {output.strip()[-400:]}")
        pdf = Path(match.group(1))
        if "__" in pdf.stem:  # no company: Ismailov_CV__DA.pdf → Ismailov_CV_DA.pdf
            tidy = pdf.with_name(re.sub(r"_{2,}", "_", pdf.stem).strip("_") + pdf.suffix)
            pdf.replace(tidy)
            for other in pdf.parent.glob(f"{pdf.stem}.*"):
                other.replace(other.with_name(tidy.stem + other.suffix))
            return tidy, "The CV does not fit one page" if int(match.group(2)) > 1 else None
        warning = "The CV does not fit one page" if int(match.group(2)) > 1 else None
        return Path(match.group(1)), warning


class MaterialsWriter:
    """One LLM call per vacancy: CV selection + cover letter + the vacancy's key skills."""

    def __init__(self, provider: LlmProvider, model: str, skill: ResumeSkill, calls: LlmCallRepository,
                 max_skills: int = 10, max_input_chars: int = 9000, skills_model: str | None = None):
        self._provider = provider
        self._model = model
        self._skills_model = skills_model or model
        self._skill = skill
        self._calls = calls
        self._max_skills = max_skills
        self._max_input_chars = max_input_chars

    def system_prompt(self, letter: bool = True, *, cv: bool = True, cv_link: bool = True) -> str:
        """Build the prompt for the requested materials."""
        choice = dict(WITH_LETTER if letter else CV_ONLY)
        if not cv:
            choice["request"] = "The user has asked for only a motivation letter. Follow references/letters.md."
            if not cv_link:
                choice["request"] += (" No CV is attached. Omit the CV/Résumé footer line and references to the CV."
                                      " Keep the GitHub line.")
                choice["letter_key"] = '\n "letter": "<the letter as plain text, ending with the GitHub line>",'
        rules = APP_RULES % {"max": self._max_skills, "selection_key": SELECTION_KEY if cv else "", **choice}
        parts = [rules, self._skill.instructions()]
        if cv:
            parts.append(f"===== build.py catalog =====\n{self._skill.catalog()}")
        return "\n\n".join(parts)

    def user_prompt(self, dossier: VacancyDossier) -> str:
        head = [f"Vacancy: {dossier.title}"]
        if dossier.employer:  # an unknown employer is simply not mentioned (never «Unknown»)
            head.append(f"Company: {dossier.employer}")
        else:
            head.append("Company: not stated in the vacancy")
        if dossier.company_hint:
            head.append(dossier.company_hint)
        return "\n".join([*head, "", dossier.text[: self._max_input_chars]])

    async def write(self, dossier: VacancyDossier, application_id: int | None = None,
                    letter: bool = True) -> Materials:
        response = await self._call("resume", self.system_prompt(letter), self.user_prompt(dossier), self._model,
                                    application_id)
        return self.parse(response.data, self._max_skills, letter)

    async def write_letter(self, dossier: VacancyDossier, application_id: int, *, cv_link: bool) -> Materials:
        response = await self._call("letter", self.system_prompt(cv=False, cv_link=cv_link),
                                    self.user_prompt(dossier), self._model, application_id)
        materials = self.parse(response.data, self._max_skills, with_cv=False)
        if not cv_link:
            materials.letter = "".join(line for line in materials.letter.splitlines(keepends=True)
                                       if not PLACEHOLDER.search(line)).strip()
        return materials

    async def write_manual(self, dossier: VacancyDossier, application_id: int | None = None) -> Materials:
        """Hands-on work: one call for the letter and the vacancy's skills; no CV selection, no catalog."""
        system = "\n\n".join([MANUAL_RULES % {"max": self._max_skills}, self._skill.letters()])
        response = await self._call("letter", system, self.user_prompt(dossier), self._model, application_id)
        letter = response.data.get("letter")
        if not isinstance(letter, str) or not letter.strip():
            raise ApplyError("LLM reply has no cover letter")
        skills = [str(s).strip() for s in response.data.get("skills") or [] if str(s).strip()]
        return Materials({}, letter.strip(), skills[: self._max_skills])

    async def skills(self, dossier: VacancyDossier, application_id: int | None = None) -> list[str]:
        """Not now: only the vacancy's key skills — a small call with the scoring model, no CV and no letter."""
        system = SKILLS_RULES % {"max": self._max_skills}
        response = await self._call("skills", system, self.user_prompt(dossier), self._skills_model, application_id)
        skills = [str(s).strip() for s in response.data.get("skills") or [] if str(s).strip()]
        if not skills:
            raise ApplyError("LLM reply has no skills")
        return skills[: self._max_skills]

    async def _call(self, stage: str, system: str, user: str, model: str, application_id: int | None) -> Any:
        started = time.monotonic()
        try:
            response = await self._provider.complete_json(system, user, model)
        except LlmError as exc:
            self._record(stage, model, started, None, str(exc), application_id)
            kind = {"limit": "limit", "auth": "setup"}.get(exc.kind, "other")
            raise ApplyError(f"LLM: {exc}", kind=kind) from exc
        self._record(stage, model, started, response, None, application_id)
        return response

    @staticmethod
    def parse(data: dict[str, Any], max_skills: int = 10, with_letter: bool = True, *,
              with_cv: bool = True) -> Materials:
        selection = data.get("selection") if with_cv else {}
        letter = data.get("letter") if with_letter else ""
        if with_cv and (not isinstance(selection, dict) or not {"lang", "company", "role_abbr"} <= selection.keys()):
            raise ApplyError("LLM reply has no valid selection (lang, company, role_abbr)")
        if with_letter and (not isinstance(letter, str) or not letter.strip()):
            raise ApplyError("LLM reply has no cover letter")
        skills = [str(s).strip() for s in data.get("skills") or [] if str(s).strip()]
        return Materials(selection, str(letter).strip(), skills[:max_skills])

    def _record(self, stage: str, model: str, started: float, response: Any, error: str | None,
                application_id: int | None) -> None:
        usage = response.usage if response else None
        model = (usage.model if usage else None) or model
        duration = time.monotonic() - started
        log.log(logging.INFO if error is None else logging.WARNING,
                "Application %s · %s · %s/%s · %.1fs · %s",
                application_id, stage, self._provider.name, model, duration, error or "ok")
        self._calls.record(LlmCallRecord(
            run_id=None, stage=stage, provider=self._provider.name, model=model,
            n_items=1, input_tokens=usage.input_tokens if usage else None,
            output_tokens=usage.output_tokens if usage else None,
            cache_read_tokens=usage.cache_read_tokens if usage else None,
            cache_creation_tokens=usage.cache_creation_tokens if usage else None,
            ok=error is None, duration_s=duration, error=error,
            tokens_unknown=not (usage and usage.known), auth_source=response.auth_source if response else None,
            application_id=application_id, five_hour=usage.five_hour if usage else None,
            seven_day=usage.seven_day if usage else None,
            five_hour_resets_at=usage.five_hour_resets_at if usage else None))


def normalize_letter_format(letter: str) -> str:
    def bare_url(match: re.Match[str]) -> str:
        return re.sub(r"\\([()])", r"\1", match["angle"] or match["bare"])

    letter = _MARKDOWN_LINK.sub(bare_url, letter.translate(_STRAIGHT_QUOTES))
    letter = _MARKDOWN_AUTOLINK.sub(r"\1", letter)
    return "".join(part if index % 2 else part.translate(_LETTER_PUNCTUATION)
                   for index, part in enumerate(_LETTER_URL.split(letter)))


def insert_cv_link(letter: str, pdf_url: str | None) -> str:
    """Fill the CV link, keeping a keyboard-only marker until the PDF URL is available."""
    return PLACEHOLDER.sub(lambda _: pdf_url or CV_LINK_MARKER, letter, count=1)
