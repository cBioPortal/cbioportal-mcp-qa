import json
import re
from pathlib import Path

import pytest

from cbioportal_mcp_qa import report as report_mod
from cbioportal_mcp_qa import run as run_mod
from cbioportal_mcp_qa.dataset import Question, load_questions, parse_selection
from cbioportal_mcp_qa.grade import StudyValidator, cbio_links, describe_link, invalid_studies, number_match
from cbioportal_mcp_qa.report import record_cost, summarize, write_report
from cbioportal_mcp_qa.run import Run
from cbioportal_mcp_qa.traces import _tool_calls


class OfflineStudies(StudyValidator):
    def __init__(self, known: set[str]):
        self.known = known

    def exists(self, study_id: str) -> bool:
        return study_id in self.known


def q(**overrides) -> Question:
    base = dict(
        id=1, category="Cohort & clinical counts", study="msk_chord_2024", question="How many patients?"
    )
    return Question(**{**base, **overrides})


def test_repo_questions_load_with_unique_ids():
    questions = load_questions()
    assert len(questions) >= 69
    assert len({x.id for x in questions}) == len(questions)


def test_parse_selection():
    questions = [q(id=i) for i in range(1, 11)]
    assert [x.id for x in parse_selection("1-3,7", questions)] == [1, 2, 3, 7]
    assert parse_selection(None, questions) == questions


@pytest.mark.parametrize(
    ("expected", "answer", "result"),
    [
        ("7", "There are 7 glioblastoma studies.", True),
        ("25,040", "MSK-CHORD has 25040 patients", True),
        ("5.1%", "about 5.05% of profiled samples", True),
        ("548", "cBioPortal hosts 550 studies", False),
        ("7", "There are 8 studies.", False),
        ("TP53, KRAS", "TP53", None),
        ("26 patients (5.1%)", "26", None),
    ],
)
def test_number_match(expected, answer, result):
    assert number_match(expected, answer) is result


def test_links_flag_unknown_studies():
    answer = (
        "See https://www.cbioportal.org/study/summary?id=msk_chord_2024,made_up_study "
        "and https://www.cbioportal.org/results/oncoprint?cancer_study_list=luad_tcga and https://example.org"
    )
    links = cbio_links(answer)
    assert len(links) == 2
    assert invalid_studies(links, OfflineStudies({"msk_chord_2024", "luad_tcga"})) == ["made_up_study"]


def test_repo_questions_have_valid_tracks_and_categories():
    from cbioportal_mcp_qa.dataset import CATEGORIES, TRACKS

    questions = load_questions()
    assert {q.track for q in questions} <= set(TRACKS)
    assert {q.category for q in questions} <= set(CATEGORIES)


def test_tool_calls_parse_errors_from_tool_batch():
    obs = {
        "output": {
            "messages": [
                {
                    "id": ["langchain_core", "messages", "ToolMessage"],
                    "kwargs": {
                        "name": "navigate_to_results_view_mcp_cbioportal-navigator",
                        "status": "error",
                        "content": "Error: Received tool input did not match expected schema",
                    },
                },
                {
                    "id": ["langchain_core", "messages", "ToolMessage"],
                    "kwargs": {
                        "name": "clickhouse_run_select_query_mcp_cbioportal-database",
                        "status": "success",
                        "content": '{"rows": []}',
                    },
                },
                {"id": ["langchain_core", "messages", "AIMessage"], "kwargs": {}},
            ]
        }
    }
    calls = _tool_calls(obs)
    assert [(c.name, c.ok) for c in calls] == [
        ("navigate_to_results_view", False),
        ("clickhouse_run_select_query", True),
    ]
    assert "expected schema" in calls[0].error


def _record(
    qid, model, passed, answer="42", status=200, cache=True, tool_ok=True, declined=False, track="data"
):
    reply = {
        "answer": answer,
        "response_id": f"chatcmpl-{qid}-{model}",
        "status": status,
        "error": None if status == 200 else "boom",
        "latency_s": 30.0 + qid,
        "started_at": 0.0,
        "prompt_tokens": 100_000,
        "completion_tokens": 1_000,
        "cache_read_tokens": 80_000 if cache else None,
        "cache_write_tokens": 10_000 if cache else None,
    }
    rec = {
        "question": {
            "id": qid,
            "category": "Cohort & clinical counts",
            "track": track,
            "study": "msk_chord_2024",
            "question": f"Q{qid}?",
            "expected_answer": "42",
            "expected_links": [],
            "notes": "",
            "checked": None,
            "source": "curated",
        },
        "model": model,
        "repeat": 1,
        "reply": reply,
        "trace": {
            "trace_id": "t",
            "url": "https://example/t",
            "llm_calls": 3,
            "models": [],
            "tool_calls": [
                {
                    "name": "clickhouse_run_select_query",
                    "ok": tool_ok,
                    "error": None if tool_ok else "did not match expected schema",
                }
            ],
        },
    }
    if status != 200:
        rec.pop("trace")
    if passed is not None:
        rec["grade"] = {
            "passed": passed,
            "declined": declined,
            "rationale": "because",
            "number_match": True,
            "links": [],
            "invalid_studies": [],
            "judge_input_tokens": 500,
            "judge_output_tokens": 50,
        }
    return rec


@pytest.fixture
def fake_run(tmp_path, monkeypatch):
    monkeypatch.setattr(run_mod, "RESULTS_DIR", tmp_path)
    monkeypatch.setattr(report_mod, "RESULTS_DIR", tmp_path)
    bench = Run.create(
        "beta", ["haiku", "sonnet"], 1, "us.anthropic.claude-sonnet-4-6", "input/questions.yaml"
    )
    records = [
        _record(1, "haiku", True),
        _record(1, "sonnet", True),
        _record(2, "haiku", False, tool_ok=False, track="navigation"),
        _record(2, "sonnet", False, declined=True, track="navigation"),
        _record(3, "haiku", None, status=500),
        _record(3, "sonnet", None, cache=False),
    ]
    for rec in records:
        bench.records[run_mod.record_key(rec["question"]["id"], rec["model"], 1)] = rec
    bench.save()
    return bench


def test_record_cost_uses_cache_split():
    cost, complete = record_cost(_record(1, "haiku", True))
    # 10k uncached @1 + 10k write @1.25 + 80k read @0.10 + 1k out @5, per million
    assert complete is True
    assert cost == pytest.approx((10_000 * 1 + 10_000 * 1.25 + 80_000 * 0.10 + 1_000 * 5) / 1e6)


def test_summarize_outcomes_tracks_and_disagreements(fake_run):
    summary = summarize(fake_run)
    haiku, sonnet = summary["models"]
    assert haiku.outcomes == {"pass": 1, "fail": 1, "error": 1}
    assert haiku.pass_rate == 50.0 and haiku.answers == 2
    assert haiku.schema_errors == 1 and haiku.tool_error_rate == 50.0
    assert haiku.number_disagreements == 1  # number found but judged fail
    assert sonnet.outcomes == {"pass": 1, "declined": 1, "ungraded": 1}
    assert sonnet.precision == 100.0 and sonnet.coverage == 50.0
    assert sonnet.cost_complete is False
    rates = {row["track"]: row["values"] for row in summary["by_track"]}
    assert rates["data"] == {"haiku": 100.0, "sonnet": 100.0}
    assert rates["navigation"] == {"haiku": 0.0, "sonnet": 0.0}


def test_write_report_renders_report_and_index(fake_run):
    out = write_report(fake_run)
    html = out.read_text()
    assert "Haiku 4.5" in html and "Sonnet 5" in html and "Request failed" in html
    assert (out.parent.parent / "index.html").exists()
    headline = json.loads((out.parent / "summary.json").read_text())
    assert headline["models"]["haiku"]["pass_rate"] == 50.0
    assert headline["models"]["sonnet"]["by_track"]["navigation"] == 0.0
    assert headline["models"]["haiku"]["by_category"]["Cohort & clinical counts"] == 50.0


def test_describe_link_decodes_study_view_filter_json():
    url = (
        "https://www.cbioportal.org/study/summary?id=lgg_tcga_pan_can_atlas_2018#filterJson="
        "%7B%22geneFilters%22%3A%5B%7B%22geneQueries%22%3A%5B%5B%7B%22hugoGeneSymbol%22%3A%22IDH1%22%7D%5D%2C"
        "%5B%7B%22hugoGeneSymbol%22%3A%22TP53%22%7D%5D%5D%2C%22molecularProfileIds%22%3A%5B%22"
        "lgg_tcga_pan_can_atlas_2018_mutations%22%5D%7D%5D%7D"
    )
    text = describe_link(url)
    assert "page: /study/summary" in text
    assert "id: lgg_tcga_pan_can_atlas_2018" in text
    assert '"hugoGeneSymbol": "IDH1"' in text and '"hugoGeneSymbol": "TP53"' in text
    assert cbio_links(f"See {url} for details.") == [url]


def test_index_shows_runner_and_flags_changed_setup(tmp_path, monkeypatch):
    monkeypatch.setattr(report_mod, "RESULTS_DIR", tmp_path)
    versions = {
        "cbioportal_api": {
            "portal_version": "v7.1.2",
            "db_schema_version": "3.0.0",
            "gene_table_version": "hgnc_v7",
        },
        "image_digests": {
            "cbioportal_mcp": "sha256:a06ebc2283e0",
            "cbioportal_navigator": "sha256:4135b03b8257",
        },
        "cbioportal_navigator": {"version": "1.0.0"},
        "claude_code": "2.1.282 (Claude Code)",
    }
    runs = {
        "20260101-0000": {"runner": "agents-api"},
        "20260102-0000": {"runner": "claude-code", "agent_prompt": {"sha256": "aaa"}, "versions": versions},
        "20260103-0000": {"runner": "claude-code", "agent_prompt": {"sha256": "bbb"}, "versions": versions},
    }
    for run_id, extra in runs.items():
        (tmp_path / run_id).mkdir()
        summary = {
            "run_id": run_id,
            "target": "beta",
            "n_questions": 1,
            "n_gradeable": 1,
            "models": {
                "haiku": {
                    "label": "Haiku 4.5",
                    "pass_rate": 50.0,
                    "errors": 0,
                    "by_track": {},
                    "cost_per_pass": None,
                    "median_latency": None,
                }
            },
        }
        (tmp_path / run_id / "summary.json").write_text(json.dumps(summary | {"runner": extra["runner"]}))
        (tmp_path / run_id / "run.json").write_text(json.dumps(extra))
    assert report_mod.run_setup(runs["20260102-0000"]) == {
        "runner": "Claude Code 2.1.282",
        "benchmark": None,
        "questions": None,
        "prompt": "aaa",
        "cbioportal_mcp": "a06ebc2",
        "navigator": "1.0.0 4135b03",
        "cbioportal": "v7.1.2 / DB 3.0.0 / hgnc_v7",
    }
    assert report_mod.run_setup(runs["20260101-0000"])["runner"] == "LibreChat"
    html = report_mod.write_index().read_text()
    newest, middle, oldest = (html.index(r) for r in sorted(runs, reverse=True))
    assert 'was: aaa"><span class="muted">prompt' in html[newest:middle]
    assert 'was: LibreChat"><strong>Claude Code' in html[middle:oldest]
    assert "was: LibreChat" not in html[newest:middle]


def test_index_shows_benchmark_commit_and_question_set(tmp_path, monkeypatch):
    monkeypatch.setattr(report_mod, "RESULTS_DIR", tmp_path)
    question = {"id": 1, "question": "How many studies?", "expected_answer": "554"}
    runs = {
        "20260101-0000": {"planned_questions": [question]},
        "20260102-0000": {
            "planned_questions": [question | {"expected_answer": "560"}],
            "versions": {"benchmark": {"git_commit": "abc1234", "modified": True}},
        },
    }
    for run_id, extra in runs.items():
        (tmp_path / run_id).mkdir()
        summary = {"run_id": run_id, "target": "beta", "runner": "agents-api", "n_questions": 1, "n_gradeable": 1,
                   "models": {"haiku": {"label": "Haiku 5.5", "pass_rate": 50.0, "errors": 0, "by_track": {},
                                        "cost_per_pass": None, "median_latency": None}}}  # fmt: skip
        (tmp_path / run_id / "summary.json").write_text(json.dumps(summary))
        (tmp_path / run_id / "run.json").write_text(json.dumps(extra))
    old, new = (report_mod.questions_fingerprint(r["planned_questions"]) for r in runs.values())
    assert old != new and report_mod.questions_fingerprint([question]) == old
    html = report_mod.write_index().read_text()
    newest = html[html.index("20260102-0000") : html.index("20260101-0000")]
    assert "<code>abc1234 (modified)</code>" in newest
    assert f'was: {old}"><span class="muted">questions</span> <code>{new}</code>' in newest


def test_multiturn_history_loads_and_is_validated(tmp_path):
    turns = [{"role": "user", "content": "EGFR in LUAD?"}, {"role": "assistant", "content": "12.4%"}]
    good = {"id": 1, "category": "Alteration frequency", "question": "And KRAS?", "history": turns}
    path = tmp_path / "q.yaml"
    path.write_text(json.dumps([good]))
    assert load_questions(path)[0].history == tuple(turns)
    for bad in (turns[:1], turns[::-1]):
        path.write_text(json.dumps([good | {"history": bad}]))
        with pytest.raises(ValueError, match="history"):
            load_questions(path)
    assert load_questions(Path("input/questions-multiturn.yaml"))


def test_agents_api_sends_history_as_messages():
    import asyncio

    from cbioportal_mcp_qa.agent import AgentClient, AgentReply
    from cbioportal_mcp_qa.config import TARGETS

    client = AgentClient(TARGETS["beta"], "key")
    sent = {}

    async def fake_post(body, started):
        sent.update(body)
        return AgentReply("ok", "r1", 200, None, 1.0, started)

    client._post = fake_post
    history = ({"role": "user", "content": "a"}, {"role": "assistant", "content": "b"})
    assert asyncio.run(client.ask("c", "haiku", history)).answer == "ok"
    assert sent["messages"] == [*history, {"role": "user", "content": "c"}]
    asyncio.run(client.aclose())


def test_judge_sees_the_conversation():
    from cbioportal_mcp_qa.grade import Judge

    q = Question(
        id=1,
        category="Alteration frequency",
        study="luad",
        question="And KRAS?",
        notes="A correct answer must: give KRAS",
        history=({"role": "user", "content": "EGFR in LUAD?"}, {"role": "assistant", "content": "12.4%"}),
    )
    prompts = []

    class Messages:
        def create(self, **kwargs):
            prompts.append(kwargs["messages"][0]["content"])
            raise RuntimeError("stop")

    judge = Judge.__new__(Judge)
    judge.model, judge.client = "m", type("C", (), {"messages": Messages()})()
    with pytest.raises(RuntimeError):
        judge.grade(
            q, "29.7%", StudyValidator.__new__(StudyValidator), tool_log="1. clickhouse_run_select_query"
        )
    assert "<conversation_so_far>" in prompts[0] and "EGFR in LUAD?" in prompts[0]
    assert "<tool_calls>1. clickhouse_run_select_query</tool_calls>" in prompts[0]


def test_index_has_one_table_per_question_set(tmp_path, monkeypatch):
    monkeypatch.setattr(report_mod, "RESULTS_DIR", tmp_path)
    model = {"label": "Haiku 4.5", "pass_rate": 50.0, "errors": 0, "by_track": {}, "cost_per_pass": None}
    runs = {
        "20260101-0000": ("input/questions.yaml", "aaa"),
        "20260102-0000": ("input/questions-multiturn.yaml", "bbb"),
        "20260103-0000": ("input/questions.yaml", "aaa"),
    }
    for run_id, (questions_file, prompt) in runs.items():
        (tmp_path / run_id).mkdir()
        summary = {
            "run_id": run_id,
            "target": "beta",
            "runner": "claude-code",
            "n_questions": 1,
            "n_gradeable": 1,
            "models": {"haiku": model | {"median_latency": None}},
        }
        (tmp_path / run_id / "summary.json").write_text(json.dumps(summary))
        (tmp_path / run_id / "run.json").write_text(
            json.dumps({"questions_file": questions_file, "agent_prompt": {"sha256": prompt}})
        )
    html = report_mod.write_index().read_text()
    main = html.index('<h2 id="runs-questions">Main benchmark')
    multiturn = html.index('<h2 id="runs-questions-multiturn">Multi-turn follow-ups')
    assert 'href="test-sets.html#questions-multiturn"' in html
    sets_page = (tmp_path / "test-sets.html").read_text()
    sets_table = sets_page[: sets_page.index("</table>")]
    assert "Main benchmark" in sets_table and "Multi-turn follow-ups" in sets_table
    assert 'href="index.html#runs-questions-multiturn">1<' in sets_table
    assert main < multiturn
    assert "20260103-0000" in html[main:multiturn] and "20260101-0000" in html[main:multiturn]
    assert "20260102-0000" in html[multiturn:]

    # The multi-turn run's different prompt doesn't count as a change for the main set.
    assert 'class="changed"' not in html[main:multiturn]
    assert 'class="chg"' in html  # the legend


def test_index_lists_checks_apart_from_runs(tmp_path, monkeypatch):
    monkeypatch.setattr(report_mod, "RESULTS_DIR", tmp_path)
    assert 'id="checks"' not in report_mod.write_index().read_text()
    for name, date in (("db-latency-20260101", "2026-01-01"), ("db-latency-20260102", "2026-01-02")):
        (tmp_path / name).mkdir()
        check = {"title": f"Latency check {date}", "date": date, "kind": "DB latency check", "summary": "s"}
        (tmp_path / name / "check.json").write_text(json.dumps(check))
    html = report_mod.write_index().read_text()
    checks = html[html.index('<h2 id="checks">') :]
    assert 'href="#checks">Comparisons and checks<' in html
    assert checks.index("db-latency-20260102/report.html") < checks.index("db-latency-20260101/report.html")
    assert "DB latency check" in checks


def test_test_sets_page_lists_the_questions():
    info = report_mod.question_set_info("input/questions-multiturn.yaml")
    assert info["title"] == "Multi-turn follow-ups" and info["n_questions"] == len(info["questions"]) > 0
    assert sum(n for _, n in info["tracks"]) == sum(n for _, n in info["categories"]) == info["n_questions"]
    html = (
        report_mod._env()
        .get_template("test_sets.html.j2")
        .render(question_sets=[info | {"runs": []}], track_labels=report_mod.TRACK_LABELS)
    )
    assert html.count('<details class="q"') == info["n_questions"]
    assert "Conversation so far" in html


def test_tool_calls_pair_langfuse_args_with_results():
    obs = {
        "input": {
            "messages": [
                {"kwargs": {"tool_calls": [{"id": "c1", "name": "q", "args": {"query": "SELECT 1"}}]}},
            ]
        },
        "output": {
            "messages": [
                {
                    "id": ["langchain_core", "messages", "ToolMessage"],
                    "kwargs": {
                        "name": "clickhouse_run_select_query_mcp_cbioportal-database",
                        "tool_call_id": "c1",
                        "content": '{"rows":[{"n":548}]}',
                    },
                }
            ]
        },
    }
    (call,) = _tool_calls(obs)
    assert call.input == '{"query": "SELECT 1"}' and call.result == '{"rows":[{"n":548}]}'


def test_tool_log_for_the_judge(tmp_path):
    from cbioportal_mcp_qa.grade import tool_log

    rec = {
        "trace": {
            "tool_calls": [
                {"name": "read_guide", "ok": True, "input": '{"uri": "g"}', "result": "# Guide text"},
                {"name": "clickhouse_run_select_query", "ok": True, "input": "SELECT 1", "result": "548"},
                {"name": "navigate_to_study_view", "ok": False, "error": "bad input", "input": "{}"},
            ]
        }
    }
    log = tool_log(rec)
    assert "SELECT 1" in log and "548" in log and "bad input" in log
    assert "Guide text" not in log
    # Older claude-code records: only names, so the transcript file is used.
    (tmp_path / "transcripts").mkdir()
    (tmp_path / "transcripts" / "a.txt").write_text(
        "Q (haiku): q\n\n▶ read_guide\n{}\n\n◀ result\n# Guide text\n\n"
        '▶ clickhouse_run_select_query\nSELECT 2\n\n◀ result\n{"rows": 7}\n\n═ answer (success)\n7'
    )
    old = {"trace": {"url": "transcripts/a.txt", "tool_calls": [{"name": "read_guide", "ok": True}]}}
    log = tool_log(old, tmp_path)
    assert "SELECT 2" in log and '{"rows": 7}' in log
    assert "Guide text" not in log and "═ answer" not in log
    assert tool_log({"trace": {}}, tmp_path) == ""


def test_results_and_test_sets_pages_share_nav_and_width(tmp_path, monkeypatch):
    monkeypatch.setattr(report_mod, "RESULTS_DIR", tmp_path)
    (tmp_path / "db-latency-20260101").mkdir()
    (tmp_path / "db-latency-20260101" / "check.json").write_text(
        json.dumps({"title": "t", "date": "2026-01-01", "kind": "DB latency check", "summary": "s"})
    )
    report_mod.write_index()
    index = (tmp_path / "index.html").read_text()
    sets = (tmp_path / "test-sets.html").read_text()

    def links(html):
        nav = html[html.index('<nav class="pages">') : html.index("</nav>")]
        return re.findall(r"<(?:a|span)[^>]*>([^<]+)</", nav)

    assert links(index) == links(sets) == ["Benchmark results", "Test sets", "Comparisons and checks"]
    assert 'href="index.html#checks"' in sets and 'href="#checks"' in index
    style = lambda html: re.search(r"main \{ max-width: [^;]+;", html).group(0)
    assert style(index) == style(sets)


def test_index_leaves_out_partial_runs():
    runs = [
        {"run_id": "20260104-0000", "n_questions": 8},
        {"run_id": "20260103-0000", "n_questions": 161},
        {"run_id": "20260102-0000", "n_questions": 16},
        {"run_id": "20260101-0000", "n_questions": 146},
    ]
    assert [r["run_id"] for r in report_mod.full_runs(runs)] == ["20260103-0000", "20260101-0000"]
