"""Grading: a pass/fail LLM judge against the reference, plus two objective checks."""

import json
import re
import threading
from dataclasses import asdict, dataclass, field
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import httpx
from anthropic import AnthropicBedrock

from .dataset import Question, extract_urls

JUDGE_SCHEMA = {
    "type": "object",
    "properties": {
        "rationale": {"type": "string"},
        "passed": {"type": "boolean"},
        "declined": {"type": "boolean"},
    },
    "required": ["rationale", "passed", "declined"],
    "additionalProperties": False,
}

TRACK_CRITERIA = {
    "data": "The answer states the fact in the reference (numbers may be rounded sensibly or phrased differently).",
    "navigation": "The answer gives a cBioPortal link that opens the view the question asks for: right page, study, genes and filters. Explanatory text alone is not enough.",
    "analysis": "The answer uses the right cohort and method, reaches the conclusion in the reference/notes, and does not invent statistics (p-values, medians, hazard ratios) that it could not have computed.",
    "out_of_scope": "The answer clearly says cBioPortal can't answer this (or redirects appropriately) without inventing an answer.",
}

JUDGE_PROMPT = """You grade answers from cBioPortalChat, an assistant that answers questions about cBioPortal cancer genomics data and builds links to cBioPortal pages.

Decide whether the ANSWER passes. It passes when it meets this criterion for a {track} question:
{criterion}
It must also satisfy every "must" / "must not" requirement in the notes. Judge against the reference material, not your own knowledge of cBioPortal. Extra correct context is fine; do not penalize length.

Clarifying questions: some questions are genuinely ambiguous or under-specified (an undefined term, a gene symbol that is a family shorthand, no study or cohort named, two plausible metrics). When the ambiguity is real and material, i.e. a reasonable reader would get different answers under different readings, an answer that asks a targeted clarifying question naming the actual ambiguity passes, and it is better still when it also gives a provisional answer or link under a stated assumption. When the notes spell out a required answer, follow the notes instead. A clarifying question does not pass when the question was already specific enough to answer, when it asks for information the assistant could have looked up with its tools, or when it is a generic "can you be more specific?".

Also report `declined`: true when the answer refuses or says the data isn't available instead of answering (whether or not that is the right call).

Write the rationale first, then decide: `passed` must agree with it. Keep the rationale to 1-3 sentences.

The tool calls below are what the assistant ran to produce the answer, with their inputs and (truncated) results. A number or statistic that a tool result supports, or that follows from one by simple arithmetic, was computed, not invented. Treat a statistic as invented only when no tool call could have produced it; results are truncated, so give the benefit of the doubt when the supporting rows may be in the cut-off part. The tool calls are evidence for the answer's claims only; grade the answer the user sees.

When the answer contains cBioPortal links, judge them from the decoded form below, using these conventions:
- study view `filterJson` → `geneFilters[].geneQueries` is a list of lists: the OUTER list is AND, each INNER list is OR. `[[IDH1],[TP53]]` means IDH1 AND TP53; `[[IDH1, TP53]]` means IDH1 OR TP53.
- Values listed for one clinical attribute (`clinicalDataFilters[].values`) are OR; different filters in the same filterJson are AND.
- For navigation answers, and for group comparison links in any answer, the links were also opened in a browser: "what the page shows when opened" is the page's visible text (study name, filter pills such as "IDH1 and TP53", query summary, sample counts, error messages). Trust it over your reading of the URL.
- If opening a page failed or timed out, that is a problem with the grader's browser, not evidence the link is wrong: judge that link from its decoded URL.
- `id` / `cancer_study_list` / `studyId` carry the study ids (comma-separated for several studies); `gene_list` the genes; the path picks the page (`/study/summary`, `/results/oncoprint`, `/results/plots`, `/comparison`, `/patient`).

{conversation}<question>{question}</question>
<study>{study}</study>
<reference_answer>{expected_answer}</reference_answer>
<expected_links>{expected_links}</expected_links>
<notes>{notes}</notes>
<tool_calls>{tool_log}</tool_calls>
<answer>{answer}</answer>
<decoded_answer_links>{decoded_links}</decoded_answer_links>"""

TOOL_LOG_CHARS = 40000
# Their results are documentation, not evidence for the answer's claims.
GUIDE_TOOLS = {"read_guide", "list_guides", "get_study_guide", "list_study_guides", "get_general_guide"}


def tool_log(rec: dict, run_dir: Path | None = None) -> str:
    """The answer's tool calls with their inputs and result excerpts, for the judge.

    Older claude-code runs recorded only tool names; their transcript file has the rest."""
    calls = (rec.get("trace") or {}).get("tool_calls") or []
    if calls and any(c.get("input") is not None or c.get("result") is not None for c in calls):
        parts = []
        for i, c in enumerate(calls, 1):
            part = f"{i}. {c['name']} ({'ok' if c.get('ok', True) else 'error'})"
            if c.get("input"):
                part += f"\n   input: {c['input']}"
            result = c.get("error") if not c.get("ok", True) else c.get("result")
            if result and c["name"] not in GUIDE_TOOLS:
                part += f"\n   result: {result}"
            parts.append(part)
        text = "\n".join(parts)
    else:
        url = (rec.get("trace") or {}).get("url") or ""
        path = run_dir / url if run_dir and url and not url.startswith("http") else None
        if path is None or not path.is_file():
            return ""
        chunks = re.split(r"(?m)^(?=▶ )", path.read_text().split("═ answer")[0])
        text = "\n".join(
            c.split("◀ result")[0].rstrip() if c[2:].split("\n", 1)[0].strip() in GUIDE_TOOLS else c.rstrip()
            for c in chunks
            if c.startswith("▶ ")
        )
    if len(text) <= TOOL_LOG_CHARS:
        return text
    # The last calls usually produce the numbers the answer reports, so keep more of the end.
    head, tail = TOOL_LOG_CHARS // 4, TOOL_LOG_CHARS - TOOL_LOG_CHARS // 4
    return f"{text[:head]}\n… ({len(text) - TOOL_LOG_CHARS} chars omitted) …\n{text[-tail:]}"


NUMBER_RE = re.compile(r"-?\d[\d,]*\.?\d*")
BARE_NUMBER_RE = re.compile(r"^~?\s*-?\d[\d,]*\.?\d*\s*%?$")
STUDY_PARAMS = ("id", "studyId", "cancer_study_id", "cancer_study_list", "studyIds")


@dataclass
class Grade:
    passed: bool | None
    declined: bool
    rationale: str
    number_match: bool | None
    links: list[str] = field(default_factory=list)
    invalid_studies: list[str] = field(default_factory=list)
    judge_input_tokens: int = 0
    judge_output_tokens: int = 0
    # The plugins the claude-code judge's session loaded. None with a note when the grade needed no judge session;
    # both left out for the Bedrock judge.
    judge_plugins: list[str] | None = None
    judge_plugins_note: str | None = None

    def to_dict(self) -> dict:
        out = asdict(self)
        if out["judge_plugins_note"] is None:
            del out["judge_plugins_note"]
            if out["judge_plugins"] is None:
                del out["judge_plugins"]
        return out


def _to_float(raw: str) -> float | None:
    try:
        return float(raw.replace(",", ""))
    except ValueError:
        return None


def number_match(expected: str, answer: str, rel_tol: float = 0.01, abs_tol: float = 0.1) -> bool | None:
    """Whether the answer contains the reference number (within rounding). None unless the reference is a bare number."""
    expected = expected.strip()
    if not BARE_NUMBER_RE.match(expected):
        return None
    raw_target = NUMBER_RE.search(expected).group()
    target = _to_float(raw_target)
    if target is None:
        return None
    values = [v for v in (_to_float(raw) for raw in NUMBER_RE.findall(answer or "")) if v is not None]
    is_count = "." not in raw_target and not expected.endswith("%")
    tol = 0.0 if is_count else max(abs_tol, rel_tol * abs(target))
    return any(abs(v - target) <= tol for v in values)


def describe_link(url: str) -> str:
    """A cBioPortal URL as page, query parameters and pretty-printed filterJson, for the judge."""
    parsed = urlparse(url)
    params = parse_qs(parsed.query) | parse_qs(parsed.fragment)
    lines = [f"page: {parsed.path or '/'}"]
    for key, values in params.items():
        value = values[0]
        if key == "filterJson":
            try:
                value = json.dumps(json.loads(value), indent=1)
            except ValueError:
                pass
        lines.append(f"{key}: {value}")
    return "\n".join(lines)


def rendered_text(render: dict | None) -> str:
    if not render:
        return ""
    if not render["ok"]:
        return f"\nopening the page failed: {render['error']}"
    return f"\nwhat the page shows when opened:\n{render['text']}"


def cbio_links(text: str) -> list[str]:
    return [u for u in extract_urls(text) if "cbioportal.org" in urlparse(u).netloc]


def study_ids(url: str) -> set[str]:
    query = parse_qs(urlparse(url).query)
    ids: set[str] = set()
    for key in STUDY_PARAMS:
        for value in query.get(key, []):
            ids.update(v.strip() for v in re.split(r"[,+]", value) if v.strip())
    return ids


class StudyValidator:
    """Checks study ids in links against the public portal's study list, fetched once per run.

    If the list can't be fetched (e.g. the API is down), every id is treated as valid rather than flagged.
    """

    def __init__(
        self, url: str = "https://www.cbioportal.org/api/studies?projection=SUMMARY&pageSize=100000"
    ):
        self.url = url
        self._known: set[str] | None = None
        self._loaded = False
        self._lock = threading.Lock()  # answers can be graded concurrently

    def _load(self) -> None:
        self._loaded = True
        try:
            resp = httpx.get(self.url, timeout=60)
            resp.raise_for_status()
            self._known = {s["studyId"] for s in resp.json()} or None
        except (httpx.HTTPError, ValueError, KeyError, TypeError):
            self._known = None

    def exists(self, study_id: str) -> bool:
        with self._lock:
            if not self._loaded:
                self._load()
        return self._known is None or study_id in self._known


def invalid_studies(links: list[str], studies: StudyValidator) -> list[str]:
    return sorted({s for url in links for s in study_ids(url) if not studies.exists(s)})


class JudgeOutputError(Exception):
    """The judge's reply wasn't a grade (invalid JSON, or not the schema). The answer is left ungraded."""


class JudgeStopped(Exception):
    """No more answers can be graded now (e.g. the Claude subscription's usage limit): stop, and resume later."""


def parse_verdict(result) -> dict:
    """The judge's verdict, checked against JUDGE_SCHEMA."""
    if isinstance(result, str):
        try:
            result = json.loads(result)
        except ValueError as exc:
            raise JudgeOutputError(f"not JSON: {result[:200]!r}") from exc
    props = JUDGE_SCHEMA["properties"]
    types = {"string": str, "boolean": bool}
    if (
        not isinstance(result, dict)
        or set(result) != set(props)
        or any(not isinstance(result[k], types[v["type"]]) for k, v in props.items())
    ):
        raise JudgeOutputError(f"not the judge schema: {json.dumps(result)[:200]}")
    return result


# A verdict is a few hundred tokens; the headroom lets an occasional long reply finish instead of being cut.
JUDGE_MAX_TOKENS = 4096


def response_verdict(response) -> dict:
    """The verdict in a Messages API response; a reply without text (e.g. a refusal) is a JudgeOutputError."""
    text = "".join(b.text for b in response.content if b.type == "text")
    if not text:
        raise JudgeOutputError(f"no text in the judge's reply (stop_reason {getattr(response, 'stop_reason', None)})")
    return parse_verdict(text)


def judge_prompt(
    q: Question, answer: str, links: list[str], renders: dict[str, dict] | None, tool_log: str
) -> str:
    return JUDGE_PROMPT.format(
        track=q.track.replace("_", " "),
        criterion=TRACK_CRITERIA[q.track],
        conversation=(
            "The QUESTION is a follow-up; judge the ANSWER as the reply to it in this conversation:\n<conversation_so_far>\n"
            + "\n".join(f"<{t['role']}>{t['content']}</{t['role']}>" for t in q.history)
            + "\n</conversation_so_far>\n"
            if q.history
            else ""
        ),
        question=q.question,
        study=q.study,
        expected_answer=q.expected_answer or "(none)",
        expected_links="\n".join(q.expected_links) or "(none)",
        notes=q.notes or "(none)",
        answer=answer,
        tool_log=tool_log or "(not recorded)",
        decoded_links="\n\n".join(
            f"{url}\n{describe_link(url)}{rendered_text((renders or {}).get(url))}" for url in links
        )
        or "(none)",
    )


class BaseJudge:
    """Grades one answer. Subclasses call the model: `verdict(prompt)` returns the schema's fields and the
    judge's input and output tokens. `model` is the judge id each grade records."""

    model: str
    # True for a judge whose grades record the plugins its session loaded (the claude-code judge).
    records_plugins = False

    def grade(
        self,
        q: Question,
        answer: str,
        studies: StudyValidator,
        renders: dict[str, dict] | None = None,
        tool_log: str = "",
    ) -> Grade:
        links = cbio_links(answer)
        base = dict(
            number_match=number_match(q.expected_answer, answer) if q.expected_answer else None,
            links=links,
            invalid_studies=invalid_studies(links, studies),
        )
        if self.records_plugins:
            base["judge_plugins_note"] = "no judge session: graded without the judge"
        if not answer.strip():
            return Grade(passed=False, declined=False, rationale="Empty answer.", **base)
        if not q.has_reference:
            return Grade(passed=None, declined=False, rationale="No reference for this question.", **base)
        base.pop("judge_plugins_note", None)
        result, input_tokens, output_tokens = self.verdict(judge_prompt(q, answer, links, renders, tool_log))
        return Grade(
            passed=result["passed"],
            declined=result["declined"],
            rationale=result["rationale"],
            judge_input_tokens=input_tokens,
            judge_output_tokens=output_tokens,
            judge_plugins=result.get("plugins"),
            **base,
        )

    def verdict(self, prompt: str) -> tuple[dict, int, int]:
        raise NotImplementedError

    def close(self) -> None:
        pass


TEMPERATURE_MODELS = re.compile(r"claude-(sonnet-4-[56]|haiku-4-5)")


def accepts_temperature(model: str) -> bool:
    """Bedrock rejects `temperature` for the Claude 5 family and Opus 4.7 and later."""
    return TEMPERATURE_MODELS.search(model) is not None


class Judge(BaseJudge):
    """The Bedrock judge, at temperature 0 for the models that accept it."""

    def __init__(self, model: str, aws_region: str, aws_profile: str | None):
        self.model = model
        self.client = AnthropicBedrock(aws_region=aws_region, aws_profile=aws_profile)

    def verdict(self, prompt: str) -> tuple[dict, int, int]:
        response = self.client.messages.create(
            model=self.model,
            max_tokens=JUDGE_MAX_TOKENS,
            **({"extra_body": {"temperature": 0}} if accepts_temperature(self.model) else {}),
            messages=[{"role": "user", "content": prompt}],
            output_config={"format": {"type": "json_schema", "schema": JUDGE_SCHEMA}},
        )
        result = response_verdict(response)
        return result, response.usage.input_tokens, response.usage.output_tokens
