"""Answer questions with a model through the local Antigravity CLI (`agy -p`), connected to the same two MCP
servers the deployed agent uses (cbioportal-database and cbioportal-navigator).

Each question runs in its own isolated temporary workspace directory with:
- `.agents/agents/cbioportal/agent.md` carrying the deployed agent's instructions followed by the MCP servers'
  own instructions (LibreChat's order with `serverInstructions: true`), plus a brief instruction to rely solely
  on the cBioPortal MCP tools;
- `.agents/mcp_config.json` configuring `cbioportal-database` (with a fresh OAuth bearer token when using the
  public endpoint) and `cbioportal-navigator`;
- `--settings` denying shell commands and web access so answers come strictly from the MCP servers.
"""

import asyncio
import hashlib
import json
import tempfile
import time
from pathlib import Path

from .agent import AgentReply
from .agent_prompt import prompt_fingerprint
from .claude_code import HEADERS, NAVIGATOR_SERVER, conversation_prompt
from .config import MODELS
from .mcp_http import AsyncMCPSession
from .openai_chat import DATABASE_SERVER, format_turns, system_prompt_with_servers
from .persist import write_secret_json, write_text
from .redact import describe_error, redact
from .traces import ToolCall, TraceStats, excerpt

DEFAULT_EFFORT = "medium"
DEFAULT_TIMEOUT_S = 600.0
SERVER_INSTRUCTIONS_DELIVERY = "agy runner (appended to custom agent.md, LibreChat order)"
AGENT_NAME = "cbioportal"
AGENT_EXTRA_INSTRUCTION = (
    "\n\n---\n"
    "Benchmark execution constraints: Answer using ONLY the `cbioportal-database` and `cbioportal-navigator` "
    "MCP tools (you may read their local MCP tool schema JSON files as needed). Do not run shell commands, "
    "search the web, or open browser pages."
)
# Deny built-in shell/web/write tools while keeping MCP calls and read_file (needed by agy for MCP tool schemas).
SESSION_SETTINGS = json.dumps(
    {
        "modelProvider": "",
        "toolPermission": "always-proceed",
        "permissions": {
            "deny": [
                "command(*)",
                "web(*)",
                "write_file(*)",
                "edit_file(*)",
            ]
        },
    }
)


def agy_model_id(model: str, effort: str | None) -> str:
    """Resolve a benchmark model key + effort to an `agy --model` identifier (e.g. `gemini-4-neon-medium`)."""
    base = MODELS[model].agy_id
    if not base:
        raise ValueError(f"model {model!r} has no agy_id")
    level = effort or DEFAULT_EFFORT
    return f"{base}-{level}"


def parse_stream_json(stdout: str) -> dict:
    """Parse `agy -p --output-format stream-json` NDJSON output into answer, usage, tool calls, and turns."""
    tool_calls: list[ToolCall] = []
    turns: list[tuple[str, str, tuple[str, bool]]] = []
    llm_calls = 0
    tool_rounds = 0
    in_tool_batch = False
    result_event: dict | None = None
    conversation_id = ""
    fallback_text: list[str] = []

    for raw in stdout.splitlines():
        raw = raw.strip()
        if not raw or not raw.startswith("{"):
            continue
        try:
            ev = json.loads(raw)
        except json.JSONDecodeError:
            continue

        kind = ev.get("event")
        if kind == "init":
            conversation_id = ev.get("conversation_id") or conversation_id
        elif kind == "step_update":
            su = ev.get("step_update") or {}
            step_type = su.get("step_type")
            state = su.get("state")
            if step_type == "agent_response":
                if su.get("text_delta"):
                    fallback_text.append(su["text_delta"])
                if state == "DONE":
                    llm_calls += 1
                    in_tool_batch = False
            elif step_type == "tool" and su.get("tool_name") == "call_mcp_tool" and state in ("DONE", "ERROR"):
                info = su.get("tool_info") or {}
                params = info.get("parameters") or {}
                tool_name = params.get("ToolName") or "call_mcp_tool"
                args = params.get("Arguments")
                if args is None:
                    args = {}
                args_str = json.dumps(args, ensure_ascii=False) if isinstance(args, (dict, list)) else str(args)
                is_error = state == "ERROR" or bool(info.get("error"))
                if is_error:
                    err_obj = info.get("error")
                    if isinstance(err_obj, dict):
                        output = err_obj.get("message") or json.dumps(err_obj, ensure_ascii=False)
                    else:
                        output = str(err_obj or info.get("output") or "tool error")
                else:
                    raw_out = info.get("output")
                    output = raw_out if isinstance(raw_out, str) else json.dumps(raw_out, ensure_ascii=False)

                if not in_tool_batch:
                    tool_rounds += 1
                    in_tool_batch = True

                tool_calls.append(
                    ToolCall(
                        name=tool_name,
                        ok=not is_error,
                        error=excerpt(output) if is_error else None,
                        input=excerpt(args_str),
                        result=excerpt(output),
                    )
                )
                turns.append((tool_name, args_str, (output, is_error)))
        elif kind == "result":
            result_event = ev.get("result") or {}
            conversation_id = result_event.get("conversation_id") or conversation_id

    return {
        "result": result_event,
        "conversation_id": conversation_id,
        "fallback_text": "".join(fallback_text).strip(),
        "tool_calls": tool_calls,
        "turns": turns,
        "llm_calls": llm_calls,
        "tool_rounds": tool_rounds,
    }


class AgyClient:
    """Same interface as AgentClient / OpenAIChatClient: `await ask(question, model)` returns an AgentReply.

    `start()` connects to the MCP servers to fetch their versions and instructions; call it before asking."""

    def __init__(
        self,
        system_prompt: str,
        database_url: str,
        navigator_url: str,
        database_token=None,
        reasoning_effort: str | None = None,
        timeout_s: float = DEFAULT_TIMEOUT_S,
        transcript_dir: Path | None = None,
    ):
        self.agent_prompt = system_prompt
        self.database_url = database_url
        self.navigator_url = navigator_url
        self.database_token = database_token
        self.reasoning_effort = reasoning_effort or DEFAULT_EFFORT
        self.timeout_s = timeout_s
        self.transcript_dir = transcript_dir
        self.servers = {
            DATABASE_SERVER: AsyncMCPSession(database_url, HEADERS, database_token),
            NAVIGATOR_SERVER: AsyncMCPSession(navigator_url, HEADERS),
        }
        self.urls = {DATABASE_SERVER: database_url, NAVIGATOR_SERVER: navigator_url}
        self.server_instructions: dict[str, str | None] = {}
        self.server_info: dict[str, dict] = {}
        self.system_prompt = system_prompt

    async def start(self) -> None:
        for name, mcp in self.servers.items():
            self.server_info[name] = await mcp.initialize()
            self.server_instructions[name] = mcp.instructions
        self.system_prompt = system_prompt_with_servers(
            self.agent_prompt, [i for i in self.server_instructions.values() if i]
        )

    def describe(self) -> dict:
        return {
            "reasoning_effort": self.reasoning_effort,
            "mcp_servers": {
                name: {
                    "url": self.urls[name],
                    **{k: self.server_info[name].get(k) for k in ("name", "version")},
                }
                for name in self.servers
            },
            "prompt": {
                "system_prompt": prompt_fingerprint(self.agent_prompt),
                "server_instructions": {
                    k: prompt_fingerprint(v) if v else None for k, v in self.server_instructions.items()
                },
                "server_instructions_delivery": SERVER_INSTRUCTIONS_DELIVERY,
                "combined": prompt_fingerprint(self.system_prompt),
            },
        }

    def _mcp_config(self) -> dict:
        db_entry: dict = {"serverUrl": self.database_url, "timeoutSeconds": 180}
        if self.database_token is not None:
            token = self.database_token.get()
            db_entry["headers"] = {"Authorization": f"Bearer {token}"}
        return {
            "mcpServers": {
                DATABASE_SERVER: db_entry,
                NAVIGATOR_SERVER: {"serverUrl": self.navigator_url, "timeoutSeconds": 120},
            }
        }

    def _agent_md(self) -> str:
        return (
            f"---\nname: {AGENT_NAME}\ndescription: cBioPortalChat benchmark agent\n---\n"
            f"{self.system_prompt}{AGENT_EXTRA_INSTRUCTION}\n"
        )

    def _write_transcript(
        self,
        model: str,
        question: str,
        started: float,
        turns: list[tuple[str, str, tuple[str, bool]]],
        body: str,
        status_label: str,
    ) -> str:
        if self.transcript_dir is None:
            return ""
        self.transcript_dir.mkdir(parents=True, exist_ok=True)
        name = hashlib.sha1(f"{model}:{question}:{started}".encode()).hexdigest()[:12] + ".txt"
        text = format_turns(turns, body, status_label)
        write_text(self.transcript_dir / name, f"Q ({model}): {question}\n\n{text}")
        return f"{self.transcript_dir.name}/{name}"

    async def ask(self, question: str, model: str, history: tuple[dict, ...] = ()) -> AgentReply:
        agy_model = agy_model_id(model, self.reasoning_effort)
        prompt = conversation_prompt(question, history) if history else question
        started = time.monotonic()
        started_at = time.time()

        try:
            mcp_cfg = self._mcp_config()
        except Exception as exc:  # noqa: BLE001
            return AgentReply(
                answer="",
                response_id=None,
                status=0,
                error=f"database MCP auth failed: {describe_error(exc)}",
                latency_s=time.monotonic() - started,
                started_at=started_at,
            )

        with tempfile.TemporaryDirectory(prefix="cbioportal-agy-") as tmp:
            root = Path(tmp)
            agent_dir = root / ".agents" / "agents" / AGENT_NAME
            agent_dir.mkdir(parents=True, exist_ok=True)
            write_text(agent_dir / "agent.md", self._agent_md())
            write_secret_json(root / ".agents" / "mcp_config.json", mcp_cfg)

            cmd = [
                "agy",
                "-p",
                prompt,
                "--agent",
                AGENT_NAME,
                "--model",
                agy_model,
                "--output-format",
                "stream-json",
                "--dangerously-skip-permissions",
                "--disable-slash-commands",
                "--settings",
                SESSION_SETTINGS,
            ]
            try:
                proc = await asyncio.create_subprocess_exec(
                    *cmd,
                    cwd=tmp,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                )
                stdout_b, stderr_b = await asyncio.wait_for(proc.communicate(), timeout=self.timeout_s)
            except TimeoutError:
                proc.kill()
                await proc.communicate()
                return AgentReply(
                    answer="",
                    response_id=None,
                    status=0,
                    error=f"agy timed out after {int(self.timeout_s)}s",
                    latency_s=time.monotonic() - started,
                    started_at=started_at,
                )
            except Exception as exc:  # noqa: BLE001
                return AgentReply(
                    answer="",
                    response_id=None,
                    status=0,
                    error=f"agy failed to start: {describe_error(exc)}",
                    latency_s=time.monotonic() - started,
                    started_at=started_at,
                )

        latency_s = time.monotonic() - started
        stdout = stdout_b.decode("utf-8", errors="replace")
        stderr = stderr_b.decode("utf-8", errors="replace").strip()
        parsed = parse_stream_json(stdout)
        res = parsed["result"]
        tool_calls = parsed["tool_calls"]
        turns = parsed["turns"]

        ok = proc.returncode == 0 and bool(res) and res.get("status") == "SUCCESS"
        if not ok:
            status_txt = (res or {}).get("status") or f"exit {proc.returncode}"
            err_detail = (res or {}).get("error") or stderr or parsed["fallback_text"] or stdout[-500:]
            err_msg = redact(f"agy {status_txt}: {str(err_detail).strip()[:500]}")
            url = self._write_transcript(model, question, started, turns, err_msg, "error")
            trace = TraceStats(
                trace_id=parsed["conversation_id"],
                url=url,
                llm_calls=parsed["llm_calls"],
                tool_calls=tool_calls,
                models=[agy_model],
                tool_rounds=parsed["tool_rounds"],
            ).to_dict()
            return AgentReply(
                answer="",
                response_id=parsed["conversation_id"] or None,
                status=0,
                error=err_msg,
                latency_s=latency_s,
                started_at=started_at,
                trace=trace,
            )

        answer = (res.get("response") or parsed["fallback_text"] or "").strip()
        usage = res.get("usage") or {}
        uncached_in = usage.get("input_tokens")
        cache_read = usage.get("cache_read_tokens") or 0
        prompt_tokens = (uncached_in + cache_read) if uncached_in is not None else None
        completion_tokens = usage.get("output_tokens")

        url = self._write_transcript(model, question, started, turns, answer, "success")
        trace = TraceStats(
            trace_id=parsed["conversation_id"],
            url=url,
            llm_calls=parsed["llm_calls"],
            tool_calls=tool_calls,
            models=[agy_model],
            tool_rounds=parsed["tool_rounds"],
        ).to_dict()

        return AgentReply(
            answer=answer,
            response_id=parsed["conversation_id"] or None,
            status=200,
            error=None,
            latency_s=float(res.get("duration_seconds") or latency_s),
            started_at=started_at,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            cache_read_tokens=cache_read if uncached_in is not None else None,
            cache_write_tokens=0 if uncached_in is not None else None,
            trace=trace,
        )

    async def aclose(self) -> None:
        for mcp in self.servers.values():
            await mcp.aclose()
