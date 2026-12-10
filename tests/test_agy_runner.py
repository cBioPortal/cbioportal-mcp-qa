"""Unit tests for the local Antigravity CLI (`agy`) benchmark runner."""

import json

import pytest

from cbioportal_mcp_qa import agy_cli, cli, report


def test_agy_model_id():
    assert agy_cli.agy_model_id("gemini-4-neon", None) == "gemini-4-neon-medium"
    assert agy_cli.agy_model_id("gemini-4-neon", "low") == "gemini-4-neon-low"
    assert agy_cli.agy_model_id("gemini-4-neon", "high") == "gemini-4-neon-high"
    with pytest.raises(ValueError):
        agy_cli.agy_model_id("haiku", "medium")


def test_cli_models_and_effort_for_agy():
    assert cli._models(None, "beta", "agy") == ["gemini-4-neon"]
    assert cli._models("gemini-4-neon", "beta", "agy") == ["gemini-4-neon"]
    assert cli._session_efforts("agy", None, ["gemini-4-neon"]) == {"gemini-4-neon": "medium"}
    assert cli._session_efforts("agy", "high", ["gemini-4-neon"]) == {"gemini-4-neon": "high"}


def test_parse_stream_json_extracts_mcp_calls_and_usage():
    events = [
        {"event": "init", "conversation_id": "conv-123", "init": {"model": "gemini-4-neon-medium"}},
        {
            "event": "step_update",
            "step_update": {"step_type": "agent_response", "state": "DONE", "usage": {"input_tokens": 100}},
        },
        {
            "event": "step_update",
            "step_update": {
                "step_type": "tool",
                "tool_name": "read_file",
                "state": "DONE",
                "tool_info": {"parameters": {"Path": "/tmp/schema.json"}, "output": "{}"},
            },
        },
        {
            "event": "step_update",
            "step_update": {
                "step_type": "tool",
                "tool_name": "call_mcp_tool",
                "state": "DONE",
                "tool_info": {
                    "parameters": {
                        "ServerName": "cbioportal-database",
                        "ToolName": "run_select_query",
                        "Arguments": {"query": "SELECT count() FROM study"},
                    },
                    "output": '{"rows": [[556]]}',
                },
            },
        },
        {
            "event": "step_update",
            "step_update": {
                "step_type": "tool",
                "tool_name": "call_mcp_tool",
                "state": "ERROR",
                "tool_info": {
                    "parameters": {
                        "ServerName": "cbioportal-navigator",
                        "ToolName": "navigate_to_study_view",
                        "Arguments": {"studyIds": ["bad"]},
                    },
                    "error": {"type": "TOOL_ERROR", "message": "unknown study"},
                },
            },
        },
        {
            "event": "step_update",
            "step_update": {"step_type": "agent_response", "state": "DONE", "text_delta": "556 studies."},
        },
        {
            "event": "result",
            "result": {
                "conversation_id": "conv-123",
                "status": "SUCCESS",
                "response": "There are 556 studies.",
                "duration_seconds": 12.5,
                "usage": {"input_tokens": 1000, "output_tokens": 200, "cache_read_tokens": 4000},
            },
        },
    ]
    parsed = agy_cli.parse_stream_json("\n".join(json.dumps(e) for e in events))
    assert parsed["conversation_id"] == "conv-123"
    assert parsed["llm_calls"] == 2
    assert parsed["tool_rounds"] == 1
    assert len(parsed["tool_calls"]) == 2
    assert parsed["tool_calls"][0].name == "run_select_query"
    assert parsed["tool_calls"][0].ok is True
    assert parsed["tool_calls"][1].name == "navigate_to_study_view"
    assert parsed["tool_calls"][1].ok is False
    assert parsed["tool_calls"][1].error == "unknown study"
    assert parsed["result"]["response"] == "There are 556 studies."


def test_run_setup_formats_agy_runner():
    setup = report.run_setup({"runner": "agy", "versions": {"agy": "1.5.27"}})
    assert setup["runner"] == "Antigravity CLI 1.5.27"
    setup_no_ver = report.run_setup({"runner": "agy", "versions": {}})
    assert setup_no_ver["runner"] == "Antigravity CLI"
