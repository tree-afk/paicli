import asyncio
import json
import os
import sys
from pathlib import Path

import pytest

from paicli.agent import QueryEngine
from paicli.config import PaiCliConfig
from paicli.tools import ToolRegistry, get_builtin_tools

TARGET = "test_value.py::test_value"
RUN = ("bash", {"command": f"python -m pytest -q {TARGET}"})
EDIT = ("write_file", {"path": "value.py", "content": "value = 200\n"})
CLAIM = "Everything passed."


class ScriptedClient:
    model_name = provider_name = "scripted"
    max_context_window = 16000

    def __init__(self, actions):
        self.actions = iter(actions)
        self.calls = 0

    async def chat(self, messages, tools, *, system_prompt):
        self.calls += 1
        action = next(self.actions)
        if isinstance(action, str):
            yield {"type": "text_delta", "text": action}
            yield {"type": "message_end", "stop_reason": "end_turn"}
        else:
            name, payload = action
            yield {
                "type": "tool_call_delta",
                "tool_call": {
                    "index": 0,
                    "id": str(self.calls),
                    "function": {"name": name, "arguments": json.dumps(payload)},
                },
            }
            yield {"type": "message_end", "stop_reason": "tool_use"}


@pytest.fixture
def run_task(tmp_path, monkeypatch):
    workspace = tmp_path / "repo"
    workspace.mkdir()
    (workspace / "value.py").write_text("value = 1\n", encoding="utf-8")
    (workspace / "test_value.py").write_text(
        "from value import value\n\ndef test_value():\n    assert value == 1\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setenv("PATH", str(Path(sys.executable).parent) + os.pathsep + os.environ["PATH"])
    monkeypatch.setenv("PYTHONDONTWRITEBYTECODE", "1")
    config = PaiCliConfig()
    config.llm.api_key = "unused"
    config.policy.hitl_mode = "never"
    config.policy.audit_log_path = str(tmp_path / "audit.jsonl")
    config.features.memory = config.features.skill = False
    registry = ToolRegistry()
    registry.register_all(get_builtin_tools())

    def run(actions, *, message=f"检查实现\n验证目标：{TARGET}", budget=None):
        engine = QueryEngine(
            llm_client=ScriptedClient(actions),
            tool_registry=registry,
            config=config,
            cwd=str(workspace),
            max_turns=budget or len(actions),
        )

        async def collect():
            return [event async for event in engine.ask(message, mode="react")]

        events = asyncio.run(collect())
        output = "".join(event["text"] for event in events if event["type"] == "text_delta")
        return events[-1], output

    return run


def test_current_target_passes(run_task):
    done, output = run_task([RUN, "Completed."])
    assert done["verification"]["status"] == "passed"
    assert TARGET in output and "1 项通过" in output
    assert done["messages"][-1].content == output


@pytest.mark.parametrize(
    "edit",
    [
        EDIT,
        ("execute_command", {"command": '''python -c "open('new.py', 'w').write('x = 1')"'''}),
    ],
)
def test_edit_after_pass_withholds_stale_claim(run_task, edit):
    done, output = run_task([RUN, edit, CLAIM, CLAIM])
    assert done["verification"]["status"] == "stale"
    assert "最终版本尚未验证" in output and CLAIM not in output
    assert not any(CLAIM in str(message.content) for message in done["messages"])
    assert done["total_turns"] == 4


def test_reminder_can_obtain_fresh_evidence(run_task):
    done, output = run_task([RUN, EDIT, CLAIM, RUN, CLAIM])
    assert done["verification"]["status"] == "failed"
    assert CLAIM not in output
    assert "失败" in output


def test_rerun_on_changed_but_passing_version(run_task):
    edit = ("write_file", {"path": "value.py", "content": "value = 1 + 0\n"})
    done, output = run_task([RUN, edit, CLAIM, RUN, "Checked."])
    assert done["verification"]["status"] == "passed"
    assert done["total_turns"] == 5
    assert CLAIM not in output
    assert "1 项通过" in output


def test_unrelated_test_cannot_satisfy_target(run_task):
    done, output = run_task(
        [
            ("write_file", {"path": "test_other.py", "content": "def test_other(): pass\n"}),
            ("bash", {"command": "python -m pytest -q test_other.py"}),
            CLAIM,
        ]
    )
    assert done["verification"]["status"] == "unverified"
    assert CLAIM not in output


def test_skipped_case_is_not_passed(run_task):
    done, _ = run_task(
        [
            (
                "write_file",
                {
                    "path": "test_value.py",
                    "content": 'import pytest\ndef test_value(): pytest.skip("unavailable")\n',
                },
            ),
            RUN,
        ]
    )
    assert done["verification"]["status"] == "unverified"


def test_normal_request_still_streams(run_task):
    done, output = run_task(["hello"], message="Hello")
    assert output == "hello"
    assert "verification" not in done
