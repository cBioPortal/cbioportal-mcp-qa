import asyncio
import math
import shlex
from dataclasses import asdict
from pathlib import Path

import click
import httpx
from click.core import ParameterSource

from .agent import AgentClient
from .agent_prompt import (
    deployed_effort,
    describe_agents,
    effort_parameters,
    fetch_agent_prompt,
    fetch_model_specs,
    prompt_fingerprint,
)
from .agy_cli import DEFAULT_EFFORT as AGY_DEFAULT_EFFORT
from .agy_cli import AgyClient
from .anthropic_api import (
    DEFAULT_AGENT_MODEL,
    DEFAULT_JUDGE_MODEL,
    PROVIDERS,
    AnthropicAPIClient,
    APIJudge,
    NoCredentials,
    detect_provider,
)
from .chat_eval import evaluate, load_run_data, render_markdown, verdict_json
from .claude_code import (
    EFFORT_LEVELS,
    NO_EFFORT,
    THINKING_OFF_EFFORT,
    THINKING_OFF_EFFORT_LEVELS,
    USAGE_LIMIT,
    ClaudeCodeClient,
    configured_effort,
    find_connector,
    prompt_parity,
    session_effort,
    thinking_modes,
    thinking_off_effort_error,
)
from .claude_judge import ClaudeCodeJudge
from .compare import compare as compare_runs
from .compare import write_compare
from .config import MODELS, TARGETS, load_settings
from .dataset import (
    ASKED_FIELDS,
    DEFAULT_QUESTIONS,
    REFERENCE_FIELDS,
    Question,
    definition_fields,
    load_questions,
    parse_selection,
)
from .grade import BaseJudge, Judge, JudgeStopped
from .limits import LimitWaiter
from .mcp_oauth import OAuthTokens
from .mcp_oauth import login as oauth_login
from .openai_chat import MAX_TOOL_ROUNDS, OpenAIChatClient
from .persist import append_text, scrub_tree, secret_pieces, write_json, write_text
from .redact import add_secret, describe_error, redact
from .report import reasoning_effort as recorded_effort
from .report import write_index, write_report
from .run import (
    Run,
    attach_traces,
    collect_answers,
    grade_answers,
    render_navigation_links,
    wait_for_ingestion,
)
from .traces import Langfuse
from .versions import collect as collect_versions
from .versions import database_mcp_env

MODEL_CHOICES = [k for k in MODELS if any(k in t.specs for t in TARGETS.values())]


def _models(value: str | None, target: str, runner: str = "agents-api") -> list[str]:
    """The models to ask, checked against what the target offers (default: all of them).

    The claude-code runner doesn't go through the target's LibreChat specs, so any model with a Claude Code id works."""
    if runner == "api":
        offered = [k for k, m in MODELS.items() if m.claude_code_id or m.bedrock_id]
        models = [m.strip() for m in value.split(",") if m.strip()] if value else [DEFAULT_AGENT_MODEL]
        if unknown := [m for m in models if m not in offered]:
            raise click.BadParameter(f"the api runner has no model(s) {unknown}; choose from {offered}")
        return models
    if runner == "openai":
        offered = [k for k, m in MODELS.items() if m.openai_id]
        models = [m.strip() for m in value.split(",") if m.strip()] if value else offered[:1]
        if unknown := [m for m in models if m not in offered]:
            raise click.BadParameter(f"the openai runner has no model(s) {unknown}; choose from {offered}")
        return models
    if runner == "agy":
        offered = [k for k, m in MODELS.items() if m.agy_id]
        models = [m.strip() for m in value.split(",") if m.strip()] if value else offered[:1]
        if unknown := [m for m in models if m not in offered]:
            raise click.BadParameter(f"the agy runner has no model(s) {unknown}; choose from {offered}")
        return models
    offered = list(TARGETS[target].specs)
    if runner == "claude-code":
        offered += [k for k, m in MODELS.items() if m.claude_code_id and k not in offered]
    models = [m.strip() for m in value.split(",") if m.strip()] if value else offered
    unknown = [m for m in models if m not in offered]
    if unknown:
        raise click.BadParameter(f"target {target} has no model(s) {unknown}; choose from {offered}")
    if runner == "claude-code" and (no_cc := [m for m in models if not MODELS[m].claude_code_id]):
        raise click.BadParameter(f"the claude-code runner can't run {no_cc}: they aren't a single model")
    return models


def _langfuse(settings) -> Langfuse:
    langfuse = Langfuse(settings.langfuse_host, settings.langfuse_public_key, settings.langfuse_secret_key)
    if not langfuse.enabled:
        click.echo("LANGFUSE_PUBLIC_KEY / LANGFUSE_SECRET_KEY not set: skipping tool-call stats", err=True)
    return langfuse


RUNNERS = ["agents-api", "claude-code", "openai", "api", "agy"]
runner_option = click.option(
    "--runner",
    type=click.Choice(RUNNERS),
    default="agents-api",
    show_default=True,
    help="agents-api: the deployed agent through LibreChat. claude-code: headless Claude Code with the "
    "deployed agent's prompt and the same MCP servers (runs on the Claude subscription). openai: a model on an "
    "OpenAI-compatible endpoint (OPENAI_BASE_URL: Ollama, vLLM) with the same prompt and MCP servers, the tool "
    "loop run here. api: Claude through the Anthropic SDK (ANTHROPIC_API_KEY or Bedrock, see --provider), the "
    "tool loop run here, with --system-prompt-file (optional) plus the MCP servers' served instructions; no "
    "kubectl or Claude Code (the CI runner). Default model: haiku.",
)

provider_option = click.option(
    "--provider",
    type=click.Choice(PROVIDERS),
    default=None,
    help="api runner and judge: anthropic (ANTHROPIC_API_KEY) or bedrock (AWS credentials, AWS_REGION). "
    "Default: QA_PROVIDER, else auto (the Claude API when ANTHROPIC_API_KEY is set, else Bedrock when AWS "
    "credentials are).",
)

# Runners that answer with the agent's prompt and the MCP servers themselves (not the deployed agent).
LOCAL_RUNNERS = {"claude-code", "openai", "api", "agy"}


def openai_options(f):
    """The system prompt from a file, and options of the openai runner."""
    f = click.option(
        "--max-tool-rounds",
        type=int,
        default=MAX_TOOL_ROUNDS,
        show_default=True,
        help="openai runner: tool rounds before the model must answer without tools.",
    )(f)
    f = click.option(
        "--reasoning-effort",
        default=None,
        help="openai runner: the request's reasoning_effort (e.g. none to turn a thinking model's reasoning off, "
        "as the deployed agent runs). Default: not sent, the server's default. claude-code runner: the effort level "
        "(low, medium, high, xhigh, max) of every session, set as CLAUDE_CODE_EFFORT_LEVEL in the sessions' "
        "--settings; a model without effort levels records n/a. Haiku 5.5 runs with thinking disabled, so it takes "
        "only low, medium or high, and without one it is pinned to medium. Default: not set, sessions run at "
        "whatever their settings resolve and the effort is recorded as unknown.",
    )(f)
    f = click.option(
        "--system-prompt-file",
        type=click.Path(exists=True, dir_okay=False, path_type=Path),
        default=None,
        help="claude-code and openai runners: use this file as the agent's instructions instead of reading the "
        "target agent's from its MongoDB via kubectl (e.g. a run's recorded results/<run>/agent-prompt.md).",
    )(f)
    return f


def claude_code_options(f):
    """Options of the claude-code runner (ignored by the Agents API runner)."""
    f = click.option(
        "--require-beta-mcp/--no-require-beta-mcp",
        default=True,
        show_default=True,
        help="claude-code runner on a beta target: fail unless the database MCP is beta's (DATABASE_MCP_URL at "
        "beta's service, or DATABASE_MCP_ENV=beta for a port-forward or local image); --no-require-beta-mcp "
        "only warns.",
    )(f)
    return claude_code_session_options(f)


def claude_code_session_options(f):
    """How the claude-code runner's sessions bill and which settings they load."""
    f = click.option(
        "--claude-code-user-settings",
        is_flag=True,
        help="Load the Claude home's user settings (and project/local ones) in claude-code runner sessions. By "
        "default only managed settings apply, so effortLevel, hooks and plugins from ~/.claude stay out. Never "
        "applies to the claude-code judge.",
    )(f)
    return claude_code_billing_options(f)


def claude_code_billing_options(f):
    """How `claude` sessions bill and which plugins they may load: the claude-code runner's and judge's."""
    f = click.option(
        "--claude-code-allow-plugins",
        is_flag=True,
        help="Run claude-code sessions (runner and judge) even though they load plugins that can't be turned "
        "off from a session, e.g. Claude Code's cc-plugin-sec-default on Team and Enterprise logins. By default "
        "every plugin that can be is turned off, a preflight (no model call) checks what is left, and any "
        "plugin is refused. Recorded in run.json; each answer and grade records its session's plugins.",
    )(f)
    f = click.option(
        "--claude-code-trust-org-policy",
        is_flag=True,
        envvar="CLAUDE_CODE_TRUST_ORG_POLICY",
        help="Run claude-code sessions on a Team or Enterprise login (or any plan but Pro/Max). Their "
        "organization can push server-managed settings that a session applies without caching, so the billing "
        "guard can't check them beforehand; this trusts that policy not to bill per token.",
    )(f)
    f = click.option(
        "--claude-code-allow-api-billing",
        is_flag=True,
        envvar="CLAUDE_CODE_ALLOW_API_BILLING",
        help="Let claude-code sessions use ANTHROPIC_API_KEY / ANTHROPIC_AUTH_TOKEN / ANTHROPIC_BASE_URL, a "
        "cloud provider (CLAUDE_CODE_USE_*) or an apiKeyHelper, billed per token. By default those are "
        "removed or refused so answers bill the subscription login.",
    )(f)
    return f


JUDGE_RUNNERS = ["bedrock", "claude-code", "api"]


def judge_options(f):
    f = click.option(
        "--judge-model",
        default=None,
        help="Judge model: a model key (sonnet-5.5), Bedrock id or Claude Code id. Default: JUDGE_MODEL "
        "(Sonnet 5.5 on Bedrock), or the same model through Claude Code.",
    )(f)
    f = click.option(
        "--judge-runner",
        type=click.Choice(JUDGE_RUNNERS),
        default="bedrock",
        show_default=True,
        help="bedrock: the Bedrock judge at temperature 0 (bills AWS). claude-code: the same prompt through "
        "`claude -p` on the Claude subscription, no tools; grades are recorded as claude-code:<model>, can't be "
        "at temperature 0, and aren't comparable with Bedrock grades. Takes the --claude-code-trust-org-policy "
        "and --claude-code-allow-api-billing options; user settings are never loaded. api: the Anthropic SDK on "
        "the Claude API or Bedrock (see --provider), default judge sonnet-5.5.",
    )(f)
    f = click.option(
        "--judge-allow-managed-customizations",
        is_flag=True,
        help="claude-code judge: grade even though managed (policy) settings give its sessions hooks, a managed "
        "CLAUDE.md, plugins or MCP servers that a session can't turn off. Recorded in run.json.",
    )(f)
    return f


def wait_options(f):
    """`--wait-on-limit`: wait out the Claude subscription's usage limit instead of stopping."""
    f = click.option(
        "--max-wait",
        type=click.FloatRange(min=0),
        callback=_finite,
        default=360.0,
        show_default=True,
        help="With --wait-on-limit: minutes of waiting in all; a wait that would go past it stops instead.",
    )(f)
    f = click.option(
        "--wait-on-limit",
        is_flag=True,
        help="On the Claude subscription's usage limit (claude-code runner or judge), sleep until it resets (the "
        "time in the message, e.g. 'resets 9:50pm (Pacific/Honolulu)', or 15 min when there is none) and carry "
        "on, instead of stopping with the --resume command.",
    )(f)
    return f


def _finite(ctx, param, value):
    if value is not None and not math.isfinite(value):
        raise click.BadParameter("must be a finite number of minutes")
    return value


def _waiter(wait_on_limit: bool, max_wait: float) -> LimitWaiter | None:
    return LimitWaiter(max_wait * 60) if wait_on_limit else None


screenshots_option = click.option(
    "--screenshots/--no-screenshots",
    default=True,
    show_default=True,
    help="Save a screenshot of each rendered page. Screenshots are pixels, so they aren't redacted; they only "
    "show the public cBioPortal pages answers linked to.",
)


def _agent_prompt(settings, target: str) -> dict:
    try:
        return fetch_agent_prompt(TARGETS[target].agent_id, settings.kube_context)
    except Exception as exc:
        raise click.ClickException(
            f"could not read the {target} agent's prompt via kubectl: {describe_error(exc, 2000)}"
        ) from exc


def _database_connector(settings) -> str | None:
    """How the claude-code runner reaches the database MCP: an explicitly named claude.ai connector, else a
    DATABASE_MCP_URL (e.g. a port-forward), else the claude.ai connector pointing at DATABASE_CONNECTOR_URL."""
    if settings.database_connector or settings.database_mcp_url:
        return settings.database_connector
    connector = find_connector(settings.database_connector_url)
    if connector is None:
        raise click.ClickException(
            f"no claude.ai connector points at {settings.database_connector_url}; add it in claude.ai, set "
            "CLAUDE_AI_DATABASE_CONNECTOR to its name, or set DATABASE_MCP_URL (e.g. a port-forward)"
        )
    return connector


def _check_target_allowed(target: str, allow_prod: bool) -> None:
    """Runs on prod add benchmark traffic to prod usage numbers (chat transcripts, Bedrock, MCP telemetry), so
    they need an explicit opt-in."""
    if target == "prod" and not allow_prod:
        raise click.UsageError(
            "--target prod sends benchmark traffic through production chat.cbioportal.org and its database "
            "MCP, which counts in prod usage numbers. Use a beta target, or pass --allow-prod."
        )


def _check_database_mcp(settings, target: str, runner: str, require_beta: bool) -> str | None:
    """Which database MCP (beta, prod, local, unknown, conflict) the claude-code runner reaches. Warns when a
    beta target would be answered from another one or it can't be told, and on any target when
    DATABASE_MCP_ENV contradicts the URL; with `require_beta`, a beta target fails instead."""
    if runner not in LOCAL_RUNNERS:
        return None
    env = database_mcp_env(settings)
    beta = target.startswith("beta")
    if env != "conflict" and (not beta or env == "beta"):
        return env
    where = settings.database_mcp_url or f"the claude.ai connector for {settings.database_connector_url}"
    if env == "conflict":
        problem = (
            f"DATABASE_MCP_ENV={settings.database_mcp_env} contradicts the database MCP's URL ({where}); unset "
            "it or fix DATABASE_MCP_URL."
        )
    elif env == "prod":
        problem = (
            f"--target {target} but the database MCP is PROD ({where}), not beta's "
            f"({TARGETS[target].mcp_deployment}): answers use prod's server, guides and ClickHouse buffers."
        )
    else:
        problem = (
            f"--target {target} but the database MCP ({where}) is {env}, not beta's; set DATABASE_MCP_ENV=beta "
            "if it is (e.g. a port-forward of the beta service)."
        )
    if require_beta and beta:
        raise click.ClickException(f"{problem} See README: point DATABASE_MCP_URL at the beta MCP.")
    bar = "!" * 100
    hint = "Point DATABASE_MCP_URL at the beta MCP (README); --require-beta-mcp makes this an error."
    click.echo(f"{bar}\nWARNING: {problem}\n{hint if beta else ''}\n{bar}", err=True)
    return env


def _warn_thinking(runner: str, models: list[str]) -> None:
    """The deployed agent runs with thinking off; say which claude-code models can't (Sonnet 5.5)."""
    if runner != "claude-code":
        return
    for model, mode in thinking_modes(models).items():
        if mode != "disabled":
            click.echo(
                f"Warning: {model} runs with {mode} thinking under claude-code (it can't have thinking fully "
                "turned off), so its answers aren't a thinking-off comparison with the deployed agent",
                err=True,
            )


def _check_runner_options(settings, runner: str, models: list[str], system_prompt_file) -> None:
    """Options that only some runners use, refused where they would be recorded but not used."""
    _warn_thinking(runner, models)
    if system_prompt_file and runner not in LOCAL_RUNNERS:
        raise click.UsageError(
            f"--system-prompt-file needs --runner claude-code, openai or api: the {runner} runner asks the deployed "
            "agent, which uses its own instructions"
        )
    if runner == "openai" and settings.openai_served_model and len(models) > 1:
        raise click.UsageError(
            f"OPENAI_SERVED_MODEL={settings.openai_served_model} would answer for every model in {models}: "
            "run one model per run, or unset it to use each model's own name on the server"
        )


def _claude_code_effort(model: str, effort: str | None) -> str | None:
    """A claude-code model's effort: the --reasoning-effort its sessions are given, or the level a thinking-off
    model is pinned to without one (Haiku 5.5: medium); n/a for a model without effort levels, None (unknown)
    otherwise."""
    return NO_EFFORT if not MODELS[model].effort_levels else session_effort(model, effort)


def _check_cost_caps(
    questions: int, models: int, repeats: int, max_questions: int | None, max_answers: int | None
) -> None:
    """Refuse a run larger than its caps before anything is asked."""
    if max_questions is not None and questions > max_questions:
        raise click.UsageError(f"{questions} questions selected, more than --max-questions {max_questions}")
    answers = questions * models * repeats
    if max_answers is not None and answers > max_answers:
        raise click.UsageError(
            f"{questions} questions × {models} models × {repeats} repeats = {answers} answers, more than "
            f"--max-answers {max_answers}"
        )


def _check_claude_code_effort(runner: str, models: list[str], effort: str | None) -> None:
    """A claude-code --reasoning-effort every effort-capable model accepts (Claude Code ignores an unknown level and
    lowers one a model lacks, silently)."""
    if runner == "api" and effort:
        raise click.UsageError("--reasoning-effort isn't supported by the api runner (it runs thinking off)")
    if runner == "agy":
        if effort and (unsupported := [m for m in models if effort not in MODELS[m].effort_levels]):
            raise click.UsageError(f"--reasoning-effort {effort!r} isn't a level of {', '.join(unsupported)}")
        return
    if runner != "claude-code" or not effort:
        return
    if effort not in EFFORT_LEVELS:
        raise click.UsageError(
            f"--reasoning-effort {effort!r} isn't a Claude Code effort level ({', '.join(EFFORT_LEVELS)})"
        )
    if unsupported := [
        m for m in models if MODELS[m].effort_levels and effort not in MODELS[m].effort_levels
    ]:
        raise click.UsageError(f"--reasoning-effort {effort} isn't a level of {', '.join(unsupported)}")
    # Their sessions run with thinking off, which the API rejects above effort high.
    if effort not in THINKING_OFF_EFFORT_LEVELS and (off := [m for m in models if m in THINKING_OFF_EFFORT]):
        raise click.UsageError(thinking_off_effort_error(effort, off))


def _session_efforts(runner: str, reasoning_effort: str | None, models: list[str]) -> dict:
    """The reasoning effort this invocation asks each model with, for a runner that sets it (openai: the request's
    reasoning_effort; claude-code: the --reasoning-effort sessions are given, None if none). Empty for the
    deployed agent's own."""
    if runner == "openai":
        return {m: reasoning_effort or "default" for m in models}
    if runner == "agy":
        return {m: reasoning_effort or AGY_DEFAULT_EFFORT for m in models}
    if runner == "api":
        return {m: "default" for m in models}
    if runner == "claude-code":
        return {m: _claude_code_effort(m, reasoning_effort) for m in models}
    return {}


def _current_deployed_efforts(settings, target: str, models: list[str]) -> dict:
    """Each model's deployed effort as the agent and LibreChat are configured now (None where it can't be read)."""
    root = TARGETS[target].agent_id
    try:
        agents = {
            root: {
                "effort_parameters": effort_parameters(
                    fetch_agent_prompt(root, settings.kube_context).get("model_parameters")
                )
            }
        }
    except Exception:  # noqa: BLE001 - the resume only warns when the configuration can't be read
        agents = {}
    return _deployed_efforts(settings, target, models, agents)[0]


def _check_resume_effort(settings, bench, runner: str, target: str, reasoning_effort) -> None:
    """Refuse a resume that would ask a model at another effort than the run recorded for it: the report has one
    row per model, so the answers would be pooled. A deployed effort that can't be read again only warns."""
    models = bench.data["models"]
    if runner in LOCAL_RUNNERS:
        now = _session_efforts(runner, reasoning_effort, models)
    else:
        now = _current_deployed_efforts(settings, target, models)
    changed, unread = [], []
    for m in models:
        before = recorded_effort(bench.data, m)
        if runner == "claude-code":
            # The --reasoning-effort given (or a thinking-off model's pinned level), or unknown both times.
            if before != now[m]:
                changed.append(f"{m}: {before or 'unknown'!r} → {now[m] or 'unknown'!r}")
            continue
        if before is None:
            continue
        if now.get(m) is None:
            unread.append(m)
        elif now[m] != before:
            changed.append(f"{m}: {before!r} → {now[m]!r}")
    if changed:
        # A run from before Haiku 5.5's effort was pinned (unknown, and adaptive thinking): no resume matches it.
        legacy = [
            m
            for m in models
            if runner == "claude-code"
            and m in THINKING_OFF_EFFORT
            and recorded_effort(bench.data, m) is None
            and now[m] is not None
        ]
        hint = (
            f"; its {', '.join(legacy)} answers predate thinking-disabled sessions at a pinned effort, so it can't "
            "be resumed: start a new run"
            if legacy
            else "; resume at the run's effort, or start a new run"
        )
        raise click.ClickException(
            f"run {bench.data['run_id']} was answered at another reasoning effort than this resume would ask at "
            f"({'; '.join(changed)}){hint}"
        )
    if unread:
        click.echo(
            f"Warning: couldn't read the deployed reasoning effort of {', '.join(unread)} again; resuming without "
            "checking it",
            err=True,
        )


def _deployed_efforts(settings, target: str, models: list[str], agents: dict) -> tuple[dict, dict]:
    """The effort each model of the deployed agent answers with (None where it couldn't be read), and the
    modelSpecs' effort parameters they were resolved from (or the error reading them)."""
    t = TARGETS[target]
    agent_params = (agents.get(t.agent_id) or {}).get("effort_parameters")
    specs: dict = {}
    if any(t.specs[m] for m in models):
        try:
            specs = fetch_model_specs(t.librechat_deployment, settings.kube_context)
        except Exception as exc:  # noqa: BLE001 - recorded, never fatal: the effort shows as unknown
            specs = {"error": describe_error(exc)}
    readable = None if "error" in specs else specs
    return {m: deployed_effort(agent_params, t.specs[m], readable) for m in models}, specs


# What a resumed openai run must match to stay one configuration.
OPENAI_SETUP_KEYS = ("base_url", "served_model", "backend", "reasoning_effort", "max_tool_rounds", "tools")


def _record_openai_setup(bench, described: dict) -> None:
    """The endpoint the run was started with stays its `openai` record; a resume against a different one is
    warned about and kept in `openai_resumes`."""
    first = bench.data.get("openai")
    if not first:
        bench.data["openai"] = described
        return
    if diff := [k for k in OPENAI_SETUP_KEYS if first.get(k) != described.get(k)]:
        click.echo(f"Warning: this resume's endpoint differs from the run's ({', '.join(diff)})", err=True)
    bench.data.setdefault("openai_resumes", []).append(described)


def _client(
    settings,
    target: str,
    runner: str,
    prompt: str | None = None,
    transcript_dir: Path | None = None,
    allow_api_billing: bool = False,
    user_settings: bool = False,
    trust_org_policy: bool = False,
    allow_plugins: bool = False,
    reasoning_effort: str | None = None,
    max_tool_rounds: int = MAX_TOOL_ROUNDS,
    models: list[str] = (),
    provider: str | None = None,
):
    if runner == "api":
        if not settings.database_mcp_url:
            raise click.ClickException(
                "the api runner needs DATABASE_MCP_URL (e.g. http://localhost:8000/db/mcp)"
            )
        try:
            resolved = detect_provider(provider)
        except (NoCredentials, ValueError) as exc:
            raise click.ClickException(str(exc)) from exc
        return AnthropicAPIClient(
            prompt or "",
            settings.database_mcp_url,
            settings.navigator_mcp_url,
            resolved,
            aws_region=settings.aws_region,
            max_tool_rounds=max_tool_rounds,
            transcript_dir=transcript_dir,
        )
    if runner == "agy":
        try:
            token = None if settings.database_mcp_url else OAuthTokens(settings.database_connector_url)
        except RuntimeError as exc:
            raise click.ClickException(str(exc)) from exc
        return AgyClient(
            prompt or _agent_prompt(settings, target)["instructions"],
            settings.database_mcp_url or settings.database_connector_url,
            settings.navigator_mcp_url,
            database_token=token,
            reasoning_effort=reasoning_effort,
            transcript_dir=transcript_dir,
        )
    if runner == "openai":
        try:
            # The public database MCP needs the OAuth login (mcp-login); a DATABASE_MCP_URL (port-forward) doesn't.
            token = None if settings.database_mcp_url else OAuthTokens(settings.database_connector_url)
        except RuntimeError as exc:
            raise click.ClickException(str(exc)) from exc
        return OpenAIChatClient(
            prompt or _agent_prompt(settings, target)["instructions"],
            settings.openai_base_url,
            settings.database_mcp_url or settings.database_connector_url,
            settings.navigator_mcp_url,
            database_token=token,
            api_key=settings.openai_api_key,
            served_model=settings.openai_served_model,
            reasoning_effort=reasoning_effort,
            max_tool_rounds=max_tool_rounds,
            transcript_dir=transcript_dir,
        )
    if runner == "claude-code":
        try:
            return ClaudeCodeClient(
                prompt or _agent_prompt(settings, target)["instructions"],
                settings.database_mcp_url,
                settings.navigator_mcp_url,
                database_connector=_database_connector(settings),
                transcript_dir=transcript_dir,
                allow_api_billing=allow_api_billing,
                isolate_settings=not user_settings,
                trust_org_policy=trust_org_policy,
                allow_plugins=allow_plugins,
                effort=reasoning_effort,
                models=models,
            )
        except RuntimeError as exc:
            raise click.ClickException(redact(str(exc))) from exc
    return AgentClient(TARGETS[target], settings.api_key)


def _judge(settings) -> Judge:
    return Judge(settings.judge_model, settings.aws_region, settings.aws_profile)


def _make_judge(
    settings,
    judge_runner: str,
    judge_model: str | None,
    allow_api_billing: bool = False,
    trust_org_policy: bool = False,
    allow_managed_customizations: bool = False,
    allow_plugins: bool = False,
    provider: str | None = None,
) -> BaseJudge:
    if judge_runner == "api":
        try:
            return APIJudge(
                judge_model or DEFAULT_JUDGE_MODEL, detect_provider(provider), settings.aws_region
            )
        except (NoCredentials, ValueError) as exc:
            raise click.ClickException(f"api judge: {exc}") from exc
    if judge_runner == "claude-code":
        try:
            judge = ClaudeCodeJudge(
                judge_model or settings.judge_model,
                allow_api_billing=allow_api_billing,
                trust_org_policy=trust_org_policy,
                allow_managed_customizations=allow_managed_customizations,
                allow_plugins=allow_plugins,
            )
        except (RuntimeError, ValueError) as exc:
            raise click.ClickException(f"claude-code judge: {redact(str(exc))}") from exc
        if judge.managed_customizations:
            click.echo(
                "Warning: --judge-allow-managed-customizations: the judge sessions inherit these managed "
                f"customizations: {', '.join(judge.managed_customizations)}",
                err=True,
            )
        if judge.plugins:
            click.echo(
                f"Warning: --claude-code-allow-plugins: the judge sessions load {judge.plugins}", err=True
            )
        return judge
    if not judge_model:
        return _judge(settings)
    return Judge(_bedrock_judge_model(settings, judge_model), settings.aws_region, settings.aws_profile)


def _bedrock_judge_model(settings, judge_model: str | None) -> str:
    if not judge_model:
        return settings.judge_model
    model = MODELS[judge_model].bedrock_id if judge_model in MODELS else judge_model
    if not model:
        raise click.BadParameter(f"{judge_model} has no Bedrock id", param_hint="--judge-model")
    return model


def _grade(
    bench: Run, judge: BaseJudge, concurrency: int, command: str, waiter: LimitWaiter | None = None
) -> None:
    """Grade, and on a stop (the subscription's usage limit, per-token billing) write the report and say how to
    resume. With a waiter, a usage limit is waited out and grading carries on."""
    if describe := getattr(judge, "describe", None):
        bench.data["claude_code_judge"] = describe()
        bench.save()
    try:
        while True:
            try:
                grade_answers(bench, judge, concurrency)
                break
            except JudgeStopped as exc:
                if waiter and USAGE_LIMIT.search(str(exc)) and waiter.wait(str(exc)):
                    judge.stopped = None
                    continue
                raise
    except JudgeStopped as exc:
        click.echo(f"Report: {write_report(bench)}")
        raise click.ClickException(
            f"grading stopped: {exc}. The grades so far are saved; once it is resolved (a usage limit resets), "
            f"continue with `{command}`."
        ) from exc
    finally:
        if close := getattr(judge, "close", None):
            close()


def _grade_command(
    run: str,
    judge_runner: str,
    judge_model: str | None,
    concurrency: int,
    trust_org_policy: bool = False,
    allow_api_billing: bool = False,
    allow_managed_customizations: bool = False,
    allow_plugins: bool = False,
    provider: str | None = None,
) -> str:
    """The `grade` command that continues grading this run (as it was named: id or path) with the same judge."""
    cmd = ["uv", "run", "cbioportal-mcp-qa", "grade", run]
    if judge_runner != "bedrock":
        cmd += ["--judge-runner", judge_runner]
    if judge_model:
        cmd += ["--judge-model", judge_model]
    if concurrency != 1:
        cmd += ["--concurrency", str(concurrency)]
    if judge_runner == "api" and provider:
        cmd += ["--provider", provider]
    if judge_runner == "claude-code":
        cmd += [
            flag
            for flag, on in (
                ("--claude-code-trust-org-policy", trust_org_policy),
                ("--claude-code-allow-api-billing", allow_api_billing),
                ("--judge-allow-managed-customizations", allow_managed_customizations),
                ("--claude-code-allow-plugins", allow_plugins),
            )
            if on
        ]
    return shlex.join(cmd)


@click.group()
def cli() -> None:
    """Benchmark cBioChat by asking the deployed agent the questions in input/questions.yaml."""


@cli.command("mcp-login")
@click.option(
    "--url",
    default=None,
    help="MCP endpoint to log in to. Default: DATABASE_CONNECTOR_URL (the public database MCP).",
)
def mcp_login(url: str | None) -> None:
    """Log in to the database MCP for the openai runner (OAuth in a browser, once; the token is then refreshed)."""
    settings = load_settings()
    url = url or settings.database_connector_url
    try:
        path = oauth_login(url, ask=lambda prompt: click.prompt(prompt, prompt_suffix=""), say=click.echo)
    except (RuntimeError, httpx.HTTPError) as exc:
        raise click.ClickException(redact(str(exc))) from exc
    click.echo(f"Logged in to {url}; tokens in {path} (keep it private, it is gitignored)")


@cli.command()
@click.argument("question")
@click.option("--target", type=click.Choice(list(TARGETS)), default="beta", show_default=True)
@click.option("--allow-prod", is_flag=True, help="Allow --target prod (counts in prod usage numbers).")
@click.option(
    "--model",
    type=click.Choice(
        MODEL_CHOICES
        + [k for k, m in MODELS.items() if k not in MODEL_CHOICES and (m.openai_id or m.claude_code_id or m.agy_id)]
    ),
    default=None,
    help="Default: the target's first.",
)
@runner_option
@provider_option
@claude_code_options
@openai_options
def ask(
    question: str,
    target: str,
    allow_prod: bool,
    model: str | None,
    runner: str,
    system_prompt_file: Path | None,
    reasoning_effort: str | None,
    max_tool_rounds: int,
    claude_code_allow_api_billing: bool,
    claude_code_allow_plugins: bool,
    claude_code_trust_org_policy: bool,
    claude_code_user_settings: bool,
    require_beta_mcp: bool,
    provider: str | None,
) -> None:
    """Ask the deployed agent a single question."""
    _check_target_allowed(target, allow_prod)
    settings = load_settings()
    model = _models(model, target, runner)[0]
    _check_runner_options(settings, runner, [model], system_prompt_file)
    _check_claude_code_effort(runner, [model], reasoning_effort)
    _check_database_mcp(settings, target, runner, require_beta_mcp)

    async def go():
        client = _client(
            settings,
            target,
            runner,
            system_prompt_file.read_text() if system_prompt_file else None,
            allow_api_billing=claude_code_allow_api_billing,
            user_settings=claude_code_user_settings,
            trust_org_policy=claude_code_trust_org_policy,
            allow_plugins=claude_code_allow_plugins,
            reasoning_effort=reasoning_effort,
            max_tool_rounds=max_tool_rounds,
            models=[model],
            provider=provider,
        )
        try:
            if runner in ("openai", "api", "agy"):
                await client.start()
            return await client.ask(question, model)
        finally:
            await client.aclose()

    reply = asyncio.run(go())
    if reply.error:
        raise click.ClickException(f"{reply.status}: {reply.error}")
    click.echo(reply.answer)
    click.echo(
        f"\n--- {reply.latency_s:.0f}s · prompt {reply.prompt_tokens} (cache read {reply.cache_read_tokens}, "
        f"write {reply.cache_write_tokens}) · completion {reply.completion_tokens} · id {reply.response_id}",
        err=True,
    )
    if reply.trace is not None and "plugins" in reply.trace:
        click.echo(f"--- plugins loaded: {reply.trace['plugins']}", err=True)


@cli.command()
@click.option("--target", type=click.Choice(list(TARGETS)), default="beta", show_default=True)
@click.option("--allow-prod", is_flag=True, help="Allow --target prod (counts in prod usage numbers).")
@click.option(
    "--models",
    "models_arg",
    default=None,
    help="Comma-separated. Default: every model the target offers (beta: haiku,sonnet; beta-router: router).",
)
@click.option("--questions", "selection", default=None, help='Question ids, e.g. "1-10,15". Default: all.')
@click.option(
    "--questions-file",
    type=click.Path(exists=True, path_type=Path),
    default=DEFAULT_QUESTIONS,
    show_default=True,
)
@click.option(
    "--repeats",
    type=click.IntRange(min=1),
    default=1,
    show_default=True,
    help="Times to ask each question per model.",
)
@click.option(
    "--max-questions",
    type=click.IntRange(min=1),
    default=None,
    help="Refuse to start (before any model call) when more questions than this are selected. A cost cap for CI.",
)
@click.option(
    "--max-answers",
    type=click.IntRange(min=1),
    default=None,
    help="Refuse to start (before any model call) when questions × models × repeats exceeds this. A cost cap.",
)
@click.option("--concurrency", type=int, default=3, show_default=True, help="Parallel requests to the agent.")
@click.option(
    "--resume",
    default=None,
    help="Run id to continue (re-asks only missing/failed answers). Options of the run that you don't give again "
    "(--questions, --questions-file, --no-grade, the judge, concurrency, rendering, --wait-on-limit) are the "
    "run's; the --claude-code-* opt-ins must be given again.",
)
@click.option("--no-grade", is_flag=True, help="Only collect answers and traces.")
@judge_options
@click.option(
    "--judge-concurrency", type=int, default=6, show_default=True, help="Answers graded in parallel."
)
@click.option(
    "--render/--no-render",
    default=True,
    show_default=True,
    help="Open navigation answers' links in Chromium.",
)
@screenshots_option
@runner_option
@provider_option
@claude_code_options
@openai_options
@wait_options
def run(
    target,
    allow_prod,
    models_arg,
    selection,
    questions_file,
    repeats,
    concurrency,
    resume,
    no_grade,
    judge_runner,
    judge_model,
    judge_allow_managed_customizations,
    judge_concurrency,
    render,
    screenshots,
    runner,
    claude_code_allow_api_billing,
    claude_code_allow_plugins,
    claude_code_trust_org_policy,
    claude_code_user_settings,
    require_beta_mcp,
    system_prompt_file,
    reasoning_effort,
    max_tool_rounds,
    wait_on_limit,
    max_wait,
    provider,
    max_questions,
    max_answers,
) -> None:
    """Ask every selected question with each model, attach traces, grade, and write the report."""
    settings = load_settings()
    ctx = click.get_current_context()
    opts = dict(ctx.params)
    if resume:
        bench = Run.load(resume)
        # What to ask and how to grade stay the run's unless given again (runs from before `options`: defaults).
        stored = bench.data.get("options") or {}
        for name in RESTORED_ON_RESUME:
            if name in stored and ctx.get_parameter_source(name) is ParameterSource.DEFAULT:
                opts[name] = stored[name]
        opts["questions_file"] = Path(opts["questions_file"])
        (
            selection,
            questions_file,
            no_grade,
            judge_runner,
            judge_model,
            judge_concurrency,
            concurrency,
            render,
            screenshots,
            require_beta_mcp,
            system_prompt_file,
            reasoning_effort,
            max_tool_rounds,
            wait_on_limit,
            max_wait,
            provider,
        ) = (opts[name] for name in RESTORED_ON_RESUME)
        if system_prompt_file:
            system_prompt_file = Path(system_prompt_file)
    available = load_questions(questions_file)
    questions = parse_selection(selection, available)
    if resume:
        # Also every question the run planned (an earlier selection) with a turn not answered yet (missing, or a
        # failure), so no resume strands them: from the questions file when it still has them, else as they were
        # planned.
        by_id = {q.id: q for q in available}
        selected = {q.id for q in questions}
        questions += [
            by_id.get(qid) or Question.from_dict(q)
            for qid, q in sorted(bench.unfinished().items())
            if qid not in selected
        ]
    if not questions:
        raise click.UsageError("no questions selected")
    if resume:
        target = bench.data["target"]
        runner = bench.data.get("runner", "agents-api")
    else:
        models = _models(models_arg, target, runner)
    _check_target_allowed(target, allow_prod)
    _check_runner_options(settings, runner, bench.data["models"] if resume else models, system_prompt_file)
    _check_claude_code_effort(runner, bench.data["models"] if resume else models, reasoning_effort)
    _check_cost_caps(
        len(questions),
        len(bench.data["models"] if resume else models),
        bench.data["repeats"] if resume else repeats,
        max_questions,
        max_answers,
    )
    agent = None
    if system_prompt_file:
        agent = {"instructions": system_prompt_file.read_text(), "source": str(system_prompt_file)}
        if runner == "api":
            # Masked wherever it could surface (an answer quoting it, a transcript), also line by line.
            for piece in secret_pieces(agent["instructions"]):
                add_secret(piece)
    elif runner == "api":
        # No kubectl: the agent's prompt is only what --system-prompt-file gives; the MCP servers add their own.
        agent = None
    elif runner in LOCAL_RUNNERS or not resume:
        try:
            agent = fetch_agent_prompt(TARGETS[target].agent_id, settings.kube_context)
        except Exception as exc:  # noqa: BLE001 - only the claude-code runner needs the prompt itself
            if runner in LOCAL_RUNNERS:
                raise click.ClickException(
                    f"could not read the {target} agent's prompt via kubectl: {describe_error(exc, 2000)}"
                ) from exc
            agent_error = describe_error(exc)
    prompt = agent["instructions"] if agent and runner in LOCAL_RUNNERS else None
    mcp_env = _check_database_mcp(settings, target, runner, require_beta_mcp)
    # Before the run exists: the claude-code judge, like the runner, refuses to start on per-token billing.
    judge = None
    if not no_grade and judge_runner in ("claude-code", "api"):
        judge = _make_judge(
            settings,
            judge_runner,
            judge_model,
            claude_code_allow_api_billing,
            claude_code_trust_org_policy,
            judge_allow_managed_customizations,
            claude_code_allow_plugins,
            provider,
        )
    client = _client(
        settings,
        target,
        runner,
        prompt,
        allow_api_billing=claude_code_allow_api_billing,
        user_settings=claude_code_user_settings,
        trust_org_policy=claude_code_trust_org_policy,
        allow_plugins=claude_code_allow_plugins,
        reasoning_effort=reasoning_effort,
        max_tool_rounds=max_tool_rounds,
        models=bench.data["models"] if resume else models,
        provider=provider,
    )
    if resume:
        _check_resume_effort(settings, bench, runner, target, reasoning_effort)
        recorded = (bench.data.get("agent_prompt") or {}).get("sha256")
        if prompt and recorded and prompt_fingerprint(prompt)["sha256"] != recorded:
            click.echo("Warning: the agent's prompt changed since this run started", err=True)
    else:
        prompt_info = {"agent_id": TARGETS[target].agent_id, "target": target}
        if agent:
            prompt_info |= prompt_fingerprint(agent["instructions"]) | {
                "agent_updated_at": agent.get("updated_at")
            }
            if agent.get("source"):
                prompt_info["source"] = agent["source"]
        elif runner == "api":
            prompt_info["source"] = "mcp-server-instructions-only"
        else:
            prompt_info["error"] = agent_error
        root = TARGETS[target].agent_id
        extra = {
            "agent_prompt": prompt_info,
            "target_config": {"url": TARGETS[target].url, "agent_id": root, "specs": TARGETS[target].specs},
            # The target agent and every agent it hands off to (the router's specialists).
            "agents": {}
            if system_prompt_file or runner == "api"
            else describe_agents(
                root,
                settings.kube_context,
                lambda agent_id, ctx: (
                    agent if agent and agent_id == root else fetch_agent_prompt(agent_id, ctx)
                ),
            ),
            "versions": collect_versions(settings, runner, target),
        }
        # The reasoning effort answers are asked with, for the report and for --resume to keep.
        if runner == "openai":
            extra["reasoning_effort"] = reasoning_effort or "default"
        elif runner == "agy":
            extra["reasoning_efforts"] = _session_efforts(runner, reasoning_effort, models)
        elif runner == "api":
            extra["reasoning_efforts"] = _session_efforts(runner, reasoning_effort, models)
        elif runner == "claude-code":
            extra["reasoning_efforts"] = _session_efforts(runner, reasoning_effort, models)
            # Where sessions could pick an effort up from: what is configured, not the effort they run at.
            extra["claude_code_configured_effort"] = configured_effort(client.env, client.isolate_settings)
        else:
            # The deployed agent's own, per model (its modelSpec can change it).
            extra["reasoning_efforts"], extra["model_specs"] = _deployed_efforts(
                settings, target, models, extra["agents"]
            )
        if runner in ("openai", "api", "agy"):
            extra["database_mcp"] = settings.database_mcp_url or settings.database_connector_url
            extra["database_mcp_env"] = mcp_env
            extra["navigator_mcp"] = settings.navigator_mcp_url
        if runner == "claude-code":
            extra["database_mcp"] = client.setup.connector or settings.database_mcp_url
            extra["database_mcp_env"] = mcp_env
            extra["navigator_mcp"] = settings.navigator_mcp_url
            extra["claude_code"] = client.describe() | {
                "prompt": prompt_parity(prompt, settings.database_mcp_url),
                "thinking": thinking_modes(models),
            }
        judge_id = judge.model if judge else _bedrock_judge_model(settings, judge_model)
        bench = Run.create(target, models, repeats, judge_id, str(questions_file), runner, extra)
        if agent:
            # A record of the prompt this run tested (the benchmark itself always reads the live agent).
            # The api runner's prompt can be a secret (CI's CHAT_SYSTEM_PROMPT): only its hash is recorded.
            if runner != "api":
                write_text(bench.dir / "agent-prompt.md", agent["instructions"])
    # What the run means to ask (the report and `compare` count unasked turns as missing), and the options
    # `--resume` keeps.
    bench.plan(questions)
    bench.data["options"] = {
        name: str(opts[name]) if name in PATH_OPTIONS and opts[name] is not None else opts[name]
        for name in RESTORED_ON_RESUME
    }
    bench.save()
    click.echo(
        f"Run {bench.data['run_id']} ({runner}): {len(questions)} questions × {bench.data['models']} × "
        f"{bench.data['repeats']} against {TARGETS[target].agent_id} ({target})"
    )

    if runner in LOCAL_RUNNERS:
        client.transcript_dir = bench.dir / "transcripts"

    waiter = _waiter(wait_on_limit, max_wait)

    async def go():
        try:
            if runner == "openai":
                await client.start()
                _record_openai_setup(bench, client.describe())
                bench.save()
            elif runner == "api":
                await client.start()
                bench.data.setdefault("api", client.describe())
                bench.save()
            elif runner == "agy":
                await client.start()
                bench.data.setdefault("agy", client.describe())
                if db_info := client.server_info.get("cbioportal-database"):
                    bench.data.setdefault("versions", {}).setdefault("cbioportal_mcp", db_info)
                bench.save()
            while True:
                await collect_answers(bench, questions, client, concurrency)
                # Only a usage limit resets by itself; the other stops need you.
                stops = getattr(client, "stops", [])
                if not (
                    waiter
                    and stops
                    and all(kind == "usage_limit" for kind, _ in stops)
                    and waiter.wait(stops[0][1])
                ):
                    break
                client.clear_usage_limit()
        finally:
            await client.aclose()

    asyncio.run(go())
    if stops := getattr(client, "stops", []):
        raise click.ClickException(_stop_message(client, stops, _resume_command(ctx, opts, bench)))
    if unasked := bench.missing_records():
        # Only a stop leaves planned answers unasked; anything else is a bug, and never a successful run.
        raise click.ClickException(
            f"{len(unasked)} planned answers are still missing; continue with `{_resume_command(ctx, opts, bench)}`."
        )
    if runner == "agents-api":
        wait_for_ingestion()
        click.echo(f"Attached {attach_traces(bench, _langfuse(settings))} traces")
    if render:
        rendered = render_navigation_links(bench, settings.chromium_path, screenshots=screenshots)
        click.echo(f"Rendered {rendered} navigation links")
    if not no_grade:
        judge = judge or _make_judge(settings, judge_runner, judge_model, provider=provider)
        _grade(
            bench,
            judge,
            judge_concurrency,
            _grade_command(
                resume or bench.data["run_id"],
                judge_runner,
                judge_model,
                judge_concurrency,
                claude_code_trust_org_policy,
                claude_code_allow_api_billing,
                judge_allow_managed_customizations,
                claude_code_allow_plugins,
                provider,
            ),
            waiter,
        )
    click.echo(f"Report: {write_report(bench)}")
    if unfinished := bench.unfinished():
        # Graded and reported, but not a finished run: its failed answers are asked again on resume.
        ids = ", ".join(f"Q{qid}" for qid in sorted(unfinished))
        raise click.ClickException(
            f"{len(unfinished)} planned questions have answers that failed ({ids}); ask them again with "
            f"`{_resume_command(ctx, opts, bench)}`."
        )


# `run` options `--resume` takes from the run when they aren't given again. The --claude-code-* opt-ins (billing,
# org policy, plugins, user settings) and --judge-allow-managed-customizations are guards: never restored.
RESTORED_ON_RESUME = (
    "selection",
    "questions_file",
    "no_grade",
    "judge_runner",
    "judge_model",
    "judge_concurrency",
    "concurrency",
    "render",
    "screenshots",
    "require_beta_mcp",
    "system_prompt_file",
    "reasoning_effort",
    "max_tool_rounds",
    "wait_on_limit",
    "max_wait",
    "provider",
)
PATH_OPTIONS = {"questions_file", "system_prompt_file"}
# Fixed by the run itself on --resume.
NOT_IN_RESUME = {"target", "allow_prod", "models_arg", "repeats", "runner", "resume"}


def _resume_command(ctx: click.Context, opts: dict, bench: Run) -> str:
    """The `run --resume` command that continues this run with every option it ran with that isn't a default."""
    cmd = ["cbioportal-mcp-qa", "run", "--resume", bench.data["run_id"]]
    for param in ctx.command.params:
        if not isinstance(param, click.Option) or param.name in NOT_IN_RESUME:
            continue
        value = opts[param.name]
        if param.name == "questions_file":
            value, default = str(value), str(param.default)
        else:
            default = param.default
        if value == default or value is None:
            continue
        if param.is_flag:
            cmd.append(param.opts[0] if value else param.secondary_opts[0])
        else:
            cmd += [param.opts[0], str(value)]
    return shlex.join(cmd)


def _stop_message(client, stops: list[tuple[str, str]], resume_cmd: str) -> str:
    """Why the run stopped (its first stop, with any others after it) and how to continue."""
    kind, reason = stops[0]
    if kind == "signin":
        head = (
            f"{reason}: authenticate it (claude.ai → Settings → Connectors, or `/mcp` in `claude` with the same "
            f"CLAUDE_CONFIG_DIR), then continue with `{resume_cmd}`."
        )
    elif kind == "api_billing":
        head = f"{reason}. Once it bills the subscription again, continue with `{resume_cmd}`."
    elif kind == "plugins_error":
        head = (
            f"Stopped: {reason}. The answer it stopped on, and any not yet asked, aren't recorded; answers so "
            f"far are saved. Turn the plugin off (or add --claude-code-allow-plugins to run with it, recorded in "
            f"run.json), then continue with `{resume_cmd}`."
        )
    else:
        head = (
            f"Claude subscription limit: {reason}. Once it resets, continue with `{resume_cmd}` (same "
            f"CLAUDE_CONFIG_DIR), or add --wait-on-limit to wait for it."
        )
    others = "".join(f" Also stopped: {message}." for _, message in stops[1:])
    return f"{head}{others} Stopped before grading."


@cli.command("render")
@click.argument("run_id")
@click.option("--concurrency", type=int, default=3, show_default=True)
@screenshots_option
def render_cmd(run_id: str, concurrency: int, screenshots: bool) -> None:
    """Open the cBioPortal links in navigation answers and record what each page shows (then regrade them)."""
    bench = Run.load(run_id)
    rendered = render_navigation_links(bench, load_settings().chromium_path, concurrency, screenshots)
    click.echo(f"Rendered {rendered} links")
    click.echo(f"Report: {write_report(bench)}")


@cli.command()
@click.argument("run_id")
def traces(run_id: str) -> None:
    """Attach Langfuse stats to answers that don't have them yet (e.g. after ingestion lag)."""
    bench = Run.load(run_id)
    click.echo(f"Attached {attach_traces(bench, _langfuse(load_settings()))} traces")
    click.echo(f"Report: {write_report(bench)}")


@cli.command()
@click.argument("run_id")
@click.option("--regrade", is_flag=True, help="Discard existing grades first.")
@click.option(
    "--refresh-questions",
    is_flag=True,
    help="Update each question's references (expected answer, links, notes, track) from the current questions "
    "file, then regrade (implies --regrade). The question text and history stay as they were asked.",
)
@judge_options
@provider_option
@click.option("--concurrency", type=int, default=1, show_default=True, help="Answers graded in parallel.")
@claude_code_billing_options
@wait_options
def grade(
    run_id: str,
    regrade: bool,
    refresh_questions: bool,
    judge_runner: str,
    judge_model: str | None,
    judge_allow_managed_customizations: bool,
    concurrency: int,
    claude_code_allow_api_billing: bool,
    claude_code_allow_plugins: bool,
    claude_code_trust_org_policy: bool,
    wait_on_limit: bool,
    max_wait: float,
    provider: str | None,
) -> None:
    """Grade answers that don't have a grade yet (and answers the judge left ungraded)."""
    bench = Run.load(run_id)
    # Before any grade is discarded: the claude-code judge refuses to start on per-token billing.
    judge = _make_judge(
        load_settings(),
        judge_runner,
        judge_model,
        claude_code_allow_api_billing,
        claude_code_trust_org_policy,
        judge_allow_managed_customizations,
        claude_code_allow_plugins,
        provider,
    )
    if refresh_questions:
        current = {q.id: asdict(q) for q in load_questions(Path(bench.data["questions_file"]))}
        reworded = set()
        for rec in bench.records.values():
            new = current.get(rec["question"]["id"])
            if new is None:
                continue
            asked, now = definition_fields(rec["question"]), definition_fields(new)
            if any(asked[f] != now[f] for f in ASKED_FIELDS):
                reworded.add(rec["question"]["id"])
            # The answer was to the text and history that were asked, so only the references change.
            rec["question"] = rec["question"] | {f: new[f] for f in REFERENCE_FIELDS}
        if reworded:
            click.echo(
                f"Warning: {len(reworded)} questions were reworded since this run asked them "
                f"({', '.join(map(str, sorted(reworded)))}). They keep the text that was asked and are graded "
                "against the current references; `compare` flags them against runs that asked the new text.",
                err=True,
            )
    if regrade or refresh_questions:
        for rec in bench.records.values():
            rec.pop("grade", None)
        bench.save()
    _grade(
        bench,
        judge,
        concurrency,
        _grade_command(
            run_id,
            judge_runner,
            judge_model,
            concurrency,
            claude_code_trust_org_policy,
            claude_code_allow_api_billing,
            judge_allow_managed_customizations,
            claude_code_allow_plugins,
            provider,
        ),
        _waiter(wait_on_limit, max_wait),
    )
    click.echo(f"Report: {write_report(bench)}")


@cli.command()
@click.argument("run_id", required=False)
def report(run_id: str | None) -> None:
    """Re-render a run's report (or just the results index when no run id is given)."""
    click.echo(write_report(Run.load(run_id)) if run_id else write_index())


@cli.command()
@click.argument("run_a")
@click.argument("run_b")
@click.option("--model-a", default=None, help="Model of RUN_A to compare (needed when it ran several).")
@click.option("--model-b", default=None, help="Model of RUN_B to compare (needed when it ran several).")
@click.option(
    "--allow-mismatch",
    is_flag=True,
    help="Compare even if the judge, questions file or a question's text, history or references differ "
    "(those questions are marked).",
)
@click.option(
    "--out",
    type=click.Path(file_okay=False, path_type=Path),
    default=None,
    help="Output directory. Default: results/compare/<A>-<model>_vs_<B>-<model>/.",
)
def compare(
    run_a: str, run_b: str, model_a: str | None, model_b: str | None, allow_mismatch: bool, out: Path | None
) -> None:
    """Compare RUN_B against the baseline RUN_A per question and in aggregate (repeats pooled).

    Refuses runs graded differently unless --allow-mismatch. Writes compare.html, compare.md and compare.json,
    and prints the markdown."""
    try:
        result = compare_runs(Run.load(run_a), Run.load(run_b), model_a, model_b, allow_mismatch)
    except ValueError as exc:
        raise click.UsageError(str(exc)) from exc
    html = write_compare(result, out)
    click.echo((html.parent / "compare.md").read_text())
    for warning in result["warnings"]:
        click.echo(f"Warning: {warning}", err=True)
    click.echo(f"Report: {html}")


@cli.command("chat-eval-gate")
@click.argument("baseline_run")
@click.argument("candidate_run")
@click.option(
    "--max-pass-drop",
    type=float,
    default=10.0,
    show_default=True,
    help="Fail when the candidate's pass rate is more than this many percentage points below the baseline's.",
)
@click.option(
    "--max-tool-error-increase",
    type=int,
    default=8,
    show_default=True,
    help="Fail when the candidate has more than this many tool errors more than the baseline (all turns).",
)
@click.option(
    "--max-invalid-study-increase",
    type=int,
    default=1,
    show_default=True,
    help="Fail when the candidate links more than this many more distinct nonexistent study ids.",
)
@click.option("--model", default=None, help="Model to compare when the runs asked several.")
@click.option("--title", default="Chat behavioral eval", show_default=True)
@click.option(
    "--summary",
    "summary_path",
    type=click.Path(dir_okay=False, path_type=Path),
    default=None,
    help="Append the markdown summary to this file (e.g. $GITHUB_STEP_SUMMARY).",
)
@click.option(
    "--json",
    "json_path",
    type=click.Path(dir_okay=False, path_type=Path),
    default=None,
    help="Write the verdict as JSON.",
)
def chat_eval_gate(
    baseline_run: str,
    candidate_run: str,
    max_pass_drop: float,
    max_tool_error_increase: int,
    max_invalid_study_increase: int,
    model: str | None,
    title: str,
    summary_path: Path | None,
    json_path: Path | None,
) -> None:
    """Gate a candidate MCP server on its chat answers: compare CANDIDATE_RUN against BASELINE_RUN (same questions,
    model, judge and data) and exit 1 when the pass rate dropped, or tool errors or nonexistent study ids rose,
    beyond the thresholds."""
    verdict = evaluate(
        load_run_data(baseline_run),
        load_run_data(candidate_run),
        max_pass_drop=max_pass_drop,
        max_tool_error_increase=max_tool_error_increase,
        max_invalid_study_increase=max_invalid_study_increase,
        model=model,
    )
    markdown = render_markdown(verdict, title)
    click.echo(markdown)
    if summary_path:
        append_text(summary_path, markdown + "\n")
    if json_path:
        write_json(json_path, verdict_json(verdict), indent=1)
    if not verdict.ok:
        failed = [c.name for c in verdict.checks if not c.ok] + verdict.problems
        raise click.ClickException(f"chat eval regression: {'; '.join(failed)}")


@cli.command("scrub-artifacts")
@click.argument("root", type=click.Path(exists=True, file_okay=False, path_type=Path))
@click.option(
    "--secret-env",
    "secret_envs",
    multiple=True,
    help="An environment variable whose value must not appear in any file (repeatable): e.g. CHAT_SYSTEM_PROMPT, "
    "CLICKHOUSE_PASSWORD. Missing or empty variables are skipped.",
)
def scrub_artifacts(root: Path, secret_envs: tuple[str, ...]) -> None:
    """Make ROOT safe to upload: mask the named secrets (and every secret-looking environment variable) in every
    text file under it, remove every other file, and exit 1 if a secret is still found anywhere."""
    import os

    load_settings()  # registers the environment's secret-looking variables too
    secrets = [(name, os.environ.get(name, "")) for name in secret_envs]
    scrubbed, removed, problems = scrub_tree(root, secrets)
    click.echo(f"Scrubbed {scrubbed} files under {root}; removed {len(removed)} non-text files")
    if problems:
        raise click.ClickException("not safe to upload: " + "; ".join(problems))
