from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest
from typer.testing import CliRunner

from eval.runner import run_prompt
from paicli.agent import QueryEngine
from paicli.agent.routing import ROUTER_PROMPT, select_mode
from paicli.config import load_config
from paicli.entrypoints.cli import app
from paicli.runtime.api import RuntimeApiServer
from paicli.tools import ToolRegistry
from paicli.types import Message


class RoutingClient:
    model_name = "fake"
    provider_name = "fake"
    max_context_window = 100_000

    def __init__(self, decision: str):
        self.decision = decision
        self.calls = []

    def calculate_cost(self, usage, *, currency):
        return SimpleNamespace(to_dict=lambda: {"total": usage.total_tokens, "currency": currency})

    async def chat(self, messages, tools, *, system_prompt):
        self.calls.append((list(messages), tools, system_prompt))
        if system_prompt == ROUTER_PROMPT:
            yield {"type": "usage", "usage": {"input_tokens": 5, "output_tokens": 2}}
            if self.decision == "provider error":
                yield {"type": "error", "error": RuntimeError("offline")}
                return
            text = self.decision
        elif "你是 PaiCLI 的任务规划器" in system_prompt:
            text = '{"tasks":[{"id":"one","description":"execute","type":"ANALYSIS"}]}'
        elif "You are the Planner" in system_prompt:
            text = '{"steps":[{"id":"one","description":"execute","type":"ANALYSIS"}]}'
        elif "You are the Reviewer" in system_prompt:
            text = '{"approved":true}'
        else:
            text = "execution complete"
        yield {"type": "text_delta", "text": text}
        if system_prompt != ROUTER_PROMPT:
            yield {"type": "usage", "usage": {"input_tokens": 2, "output_tokens": 1}}
        yield {"type": "message_end", "stop_reason": "end_turn"}


@pytest.fixture
def config(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "home"))
    config = load_config(project_root=tmp_path)
    config.llm.api_key = "test"
    config.features.mcp = False
    config.features.memory = False
    return config


@pytest.mark.parametrize(("mode", "execution_tokens"), [("react", 3), ("plan", 6), ("team", 9)])
def test_sdk_auto_dispatches_and_accounts_for_routing(tmp_path, config, mode, execution_tokens):
    client = RoutingClient(json.dumps({"mode": mode, "reason": "matched task"}))
    engine = QueryEngine(
        llm_client=client, tool_registry=ToolRegistry(), config=config, cwd=str(tmp_path)
    )
    history = [Message(role="user", content="The parser fix is the remaining task.")]
    result = engine.ask_complete("Continue with the previous parser task", history, mode="auto")

    assert result.mode == mode
    assert "execution complete" in result.text
    assert result.total_tokens == execution_tokens + 7
    assert result.usage.total_tokens == result.total_tokens
    assert result.cost["usd"]["total"] == result.total_tokens
    assert client.calls[0][1] == []
    assert "parser fix" in client.calls[0][0][-1].content
    assert "parser fix" in " ".join(str(message.content) for message in client.calls[1][0])
    if mode == "team":
        worker_messages, _, _ = next(
            call for call in client.calls if "You are the Worker" in call[2]
        )
        assert "parser fix" in str(worker_messages[-1].content)


@pytest.mark.parametrize(
    "decision", ["bad JSON", '{"mode":"auto","reason":"retry"}', "provider error"]
)
def test_auto_eval_traces_react_fallback(tmp_path, config, decision):
    client = RoutingClient(decision)
    engine = QueryEngine(
        llm_client=client, tool_registry=ToolRegistry(), config=config, cwd=str(tmp_path)
    )

    trace = asyncio.run(run_prompt("inspect", engine, mode="auto"))

    assert trace.routing["mode"] == "react"
    assert trace.routing["fallback"] is True
    assert trace.routing["usage"]["total_tokens"] == 7
    assert trace.usage["total_tokens"] == 10


def test_route_timeout_falls_back():
    class SlowClient:
        async def chat(self, messages, tools, *, system_prompt):  # noqa: ARG002
            raise TimeoutError
            yield  # pragma: no cover - preserve async iterator shape

    mode, reason, fallback, _usage = asyncio.run(select_mode(SlowClient(), "task", ""))

    assert (mode, fallback) == ("react", True)
    assert "timed out" in reason


def test_cli_reports_auto_selection_and_explicit_mode_skips_router(tmp_path, monkeypatch, config):
    client = RoutingClient('{"mode":"react","reason":"direct task"}')
    monkeypatch.setattr("paicli.entrypoints.cli.create_llm_client", lambda _config: client)
    runner = CliRunner()
    args = ["--cwd", str(tmp_path), "--api-key", config.llm.api_key, "-p", "test", "--json"]

    auto = runner.invoke(app, [*args, "--mode", "auto"])
    fixed = runner.invoke(app, [*args, "--mode", "react"])

    assert auto.exit_code == fixed.exit_code == 0
    assert json.loads(auto.stdout)["selected_mode"] == "react"
    assert json.loads(auto.stdout)["total_tokens"] == 10
    assert json.loads(auto.stdout)["routing"]["fallback"] is False
    assert json.loads(fixed.stdout)["total_tokens"] == 3
    assert sum(prompt == ROUTER_PROMPT for _, _, prompt in client.calls) == 1


def test_runtime_stores_auto_turn_and_background_selection(tmp_path, monkeypatch, config):
    client = RoutingClient('{"mode":"react","reason":"direct task"}')
    monkeypatch.setattr("paicli.runtime.api.create_llm_client", lambda _config: client)
    server = RuntimeApiServer(cwd=str(tmp_path), config=config, api_key="test")
    thread = server._create_thread()
    server._append_thread_message(thread, "user", "prior turn")

    result = asyncio.run(server._run_turn(thread, "continue", mode="auto"))

    assert result["mode"] == "auto"
    assert result["selected_mode"] == "react"
    assert result["usage"]["total_tokens"] == 10
    assert "prior turn" in client.calls[0][0][-1].content
    with server._connect() as conn:
        assert conn.execute("select type from events where type='mode_selected'").fetchone()

    task_id = server.task_manager.add("background task", mode="auto")
    task = server.task_manager.claim_next("worker")
    assert task is not None and task.id == task_id
    text = asyncio.run(server._run_task(task))
    assert server.task_manager.complete(task_id, text, worker_id="worker")
    saved = server.task_manager.get(task_id)
    assert saved is not None
    assert (saved.mode, saved.selected_mode, saved.status) == ("auto", "react", "completed")


def test_reclaimed_auto_task_accepts_only_the_current_attempts_selection(tmp_path, config):
    manager = RuntimeApiServer(cwd=str(tmp_path), config=config, api_key="test").task_manager
    task_id = manager.add("resume work", mode="auto")
    first = manager.claim_next("old", lease_seconds=-1)
    assert first is not None
    assert manager.record_selected_mode(first, "team")

    current = manager.claim_next("new")
    assert current is not None and current.id == task_id
    assert current.selected_mode is None
    assert not manager.record_selected_mode(first, "react")
    assert manager.record_selected_mode(current, "plan")
    assert manager.cancel(task_id)
    assert not manager.record_selected_mode(current, "team")
