from __future__ import annotations

import asyncio
from typing import Any

import pytest

from paicli.agent import QueryEngine
from paicli.agent.query import query
from paicli.config import load_config
from paicli.skill import SkillContextBuffer, SkillRegistry
from paicli.tools import ToolRegistry, get_builtin_tools
from paicli.types import Message


class FakeClient:
    model_name = "fake-model"
    provider_name = "fake-provider"
    max_context_window = 1000

    def __init__(self):
        self.calls = 0

    async def chat(self, messages, tools, *, system_prompt):  # noqa: ARG002
        self.calls += 1
        if self.calls == 1:
            yield {
                "type": "tool_call_delta",
                "tool_call": {
                    "index": 0,
                    "id": "call_1",
                    "function": {"name": "read_file", "arguments": '{"path":"note.txt"}'},
                },
            }
            yield {"type": "message_end", "stop_reason": "tool_use"}
        else:
            tool_messages = [message for message in messages if message.role == "tool"]
            assert tool_messages
            assert "1: hello" in tool_messages[-1].content
            yield {"type": "text_delta", "text": "done"}
            yield {"type": "message_end", "stop_reason": "end_turn"}


class SkillLoadingClient:
    model_name = "fake-model"
    provider_name = "fake-provider"
    max_context_window = 1000

    def __init__(self, request_text: str, should_load: bool):
        self.request_text = request_text
        self.should_load = should_load
        self.calls = 0

    async def chat(self, messages, tools, *, system_prompt):
        self.calls += 1
        if self.calls == 1:
            assert messages[-1].content == self.request_text
            assert "- demo-skill: Use for the demo workflow" in system_prompt
            assert "disabled-demo" not in system_prompt
            assert "Apply the demo workflow now." not in system_prompt
            assert any(tool["function"]["name"] == "load_skill" for tool in tools)
            if not self.should_load:
                yield {"type": "text_delta", "text": "answered directly"}
                yield {"type": "message_end", "stop_reason": "end_turn"}
                return
            yield {
                "type": "tool_call_delta",
                "tool_call": {
                    "index": 0,
                    "id": "load_1",
                    "function": {"name": "load_skill", "arguments": '{"name":"demo-skill"}'},
                },
            }
            yield {"type": "message_end", "stop_reason": "tool_use"}
            return

        tool_messages = [message for message in messages if message.role == "tool"]
        assert tool_messages
        assert "## Loaded Skill: demo-skill" in str(tool_messages[-1].content)
        assert "Apply the demo workflow now." in str(tool_messages[-1].content)
        yield {"type": "text_delta", "text": "skill applied"}
        yield {"type": "message_end", "stop_reason": "end_turn"}


class UsageAndCompressionClient:
    model_name = "fake-model"
    provider_name = "fake-provider"
    max_context_window = 800

    def __init__(self):
        self.saw_summary = False

    async def chat(self, messages, tools, *, system_prompt):  # noqa: ARG002
        self.saw_summary = any(
            "conversation-summary" in str(message.content) for message in messages
        )
        yield {"type": "text_delta", "text": "compressed"}
        yield {"type": "message_end", "stop_reason": "end_turn"}
        yield {
            "type": "usage",
            "usage": {
                "input_tokens": 120,
                "output_tokens": 8,
                "prompt_cache_hit_tokens": 20,
                "prompt_cache_miss_tokens": 100,
            },
        }


def test_query_engine_executes_tool_and_replays_result(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    (tmp_path / "note.txt").write_text("hello\n", encoding="utf-8")
    config = load_config(project_root=tmp_path)
    registry = ToolRegistry()
    registry.register_all(get_builtin_tools())
    engine = QueryEngine(
        llm_client=FakeClient(),
        tool_registry=registry,
        config=config,
        cwd=str(tmp_path),
    )

    async def run() -> Any:
        return await engine.ask_complete_async("read note")

    result = asyncio.run(run())
    assert result.text == "done"
    assert result.turns == 2


@pytest.mark.parametrize("entry", ["agent", "worker"])
@pytest.mark.parametrize(
    ("request_text", "should_load"),
    [
        ("请处理这个工作流", True),
        ("Use demo-skill for this task", True),
        ("What is two plus two?", False),
    ],
)
def test_model_can_choose_whether_to_load_an_advertised_skill(
    tmp_path, monkeypatch, entry, request_text, should_load
):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "home"))
    skills = SkillRegistry(tmp_path)
    skills.create(
        "demo-skill",
        description="Use for the demo workflow",
        body="Apply the demo workflow now.",
        tags=["demo"],
    )
    skills.create("disabled-demo", description="Disabled skill", body="Disabled instructions.")
    assert skills.disable("disabled-demo")
    config = load_config(project_root=tmp_path)
    config.llm.api_key = "test"
    registry = ToolRegistry()
    registry.register_all(get_builtin_tools())
    client = SkillLoadingClient(request_text, should_load)

    async def run():
        if entry == "agent":
            engine = QueryEngine(
                llm_client=client, tool_registry=registry, config=config, cwd=str(tmp_path)
            )
            return [event async for event in engine.ask(request_text)]
        return [
            event
            async for event in query(
                llm_client=client,
                tool_registry=registry,
                system_prompt="Worker",
                user_message=request_text,
                history=[],
                cwd=str(tmp_path),
                config=config,
                skill_context_buffer=SkillContextBuffer(),
            )
        ]

    events = asyncio.run(run())
    assert client.calls == (2 if should_load else 1)
    assert [event["text"] for event in events if event["type"] == "text_delta"] == [
        "skill applied" if should_load else "answered directly"
    ]


def test_query_integrates_context_compression_and_detailed_usage(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    config = load_config(project_root=tmp_path)
    config.llm.max_tokens = 100
    config.memory.compression_reserve_tokens = 20
    config.memory.compression_threshold = 0.6
    client = UsageAndCompressionClient()
    engine = QueryEngine(
        llm_client=client,
        tool_registry=ToolRegistry(),
        config=config,
        cwd=str(tmp_path),
    )
    history = []
    for index in range(8):
        history.extend(
            [
                Message(role="user", content=f"old request {index} " + "x" * 220),
                Message(role="assistant", content=f"old answer {index} " + "y" * 220),
            ]
        )

    result = asyncio.run(engine.ask_complete_async("new request", history=history))

    assert result.text == "compressed"
    assert client.saw_summary
    assert result.total_tokens == 128
    assert result.usage.cache_hit_tokens == 20
    assert result.usage.cache_miss_tokens == 100


class EndlessToolClient:
    model_name = "fake-model"
    provider_name = "fake-provider"
    max_context_window = 1000

    async def chat(self, messages, tools, *, system_prompt):  # noqa: ARG002
        yield {
            "type": "tool_call_delta",
            "tool_call": {
                "index": 0,
                "id": "call_1",
                "function": {"name": "read_file", "arguments": '{"path":"note.txt"}'},
            },
        }
        yield {"type": "message_end", "stop_reason": "tool_use"}


def test_query_engine_honors_max_turns(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    (tmp_path / "note.txt").write_text("hello\n", encoding="utf-8")
    config = load_config(project_root=tmp_path)
    config.llm.api_key = "test"
    registry = ToolRegistry()
    registry.register_all(get_builtin_tools())
    engine = QueryEngine(
        llm_client=EndlessToolClient(),
        tool_registry=registry,
        config=config,
        cwd=str(tmp_path),
        max_turns=2,
    )

    result = asyncio.run(engine.ask_complete_async("loop"))

    assert result.turns == 2
