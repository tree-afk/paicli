from __future__ import annotations

from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

INLINE_OUTPUT_CHARS = 4_000
MAX_PAGE_CHARS = 3_000


class ToolOutputStore:
    """Temporary command output owned by one agent execution."""

    def __init__(self) -> None:
        self._directory: TemporaryDirectory | None = None
        self._outputs: dict[str, dict[str, Path]] = {}

    def save(self, stdout: str, stderr: str) -> str:
        if self._directory is None:
            self._directory = TemporaryDirectory(prefix="paicli-tool-output-")
        output_id = f"out_{uuid4().hex}"
        root = Path(self._directory.name)
        paths = {}
        for stream, content in (("stdout", stdout), ("stderr", stderr)):
            path = root / f"{output_id}.{stream}"
            path.write_text(content, encoding="utf-8", newline="")
            paths[stream] = path
        self._outputs[output_id] = paths
        return output_id

    def read(self, output_id: str, stream: str, offset: int, limit: int) -> str:
        paths = self._outputs.get(output_id)
        if paths is None:
            raise ValueError("Unknown output ID for this task.")
        with paths[stream].open(encoding="utf-8", newline="") as handle:
            remaining = offset
            while remaining:
                chunk = handle.read(min(remaining, 8192))
                if not chunk:
                    return "(end of output)"
                remaining -= len(chunk)
            page = handle.read(limit)
            has_more = bool(handle.read(1))
        if not page:
            return "(end of output)"
        if has_more:
            return f"{page}\n[More {stream} available at offset {offset + len(page)}]"
        return page


def command_preview(stdout: str, stderr: str, *, failed: bool) -> str:
    if not stderr:
        return _head_and_tail(stdout, 3_000)
    if failed:
        error = stderr[-2_000:]
        if len(stderr) > len(error):
            error = "[Earlier stderr omitted]\n" + error
        return f"stderr:\n{error}\nstdout:\n{_head_and_tail(stdout, 900)}"
    return f"stdout:\n{_head_and_tail(stdout, 2_000)}\nstderr:\n{_head_and_tail(stderr, 900)}"


def _head_and_tail(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    half = limit // 2
    return f"{text[:half]}\n[Middle of output omitted]\n{text[-half:]}"
