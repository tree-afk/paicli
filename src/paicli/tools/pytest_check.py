"""Per-request evidence for an explicitly selected local pytest target."""

from __future__ import annotations

import asyncio
import hashlib
import os
import re
import shlex
import shutil
import stat
import tempfile
from dataclasses import dataclass
from pathlib import Path
from xml.etree import ElementTree


def _raise_walk_error(error: OSError) -> None:
    raise error


def _workspace_digest(root: Path) -> bytes | None:
    """Include untracked files and dirty contents. Fail closed on unreadable inputs."""
    digest = hashlib.sha256()
    ignored = {".git", ".venv", "__pycache__", ".pytest_cache", ".ruff_cache"}
    try:
        for directory, dirs, files in os.walk(root, onerror=_raise_walk_error):
            dirs[:] = sorted(set(dirs) - ignored)
            for name in [*dirs, *sorted(files)]:
                path = Path(directory, name)
                mode = path.lstat().st_mode
                if stat.S_ISDIR(mode):
                    continue
                if not stat.S_ISREG(mode):
                    return None
                digest.update(os.fsencode(path.relative_to(root)) + b"\0")
                digest.update(mode.to_bytes(4, "big"))
                with path.open("rb") as stream:
                    digest.update(hashlib.file_digest(stream, "sha256").digest())
    except OSError:
        return None
    return digest.digest()


@dataclass
class PytestCheck:
    root: Path
    target: str
    status: str = "unverified"
    detail: str = "没有指定目标的有效 pytest 执行记录。"
    tested_digest: bytes | None = None

    @classmethod
    def from_request(cls, message: str, cwd: str) -> PytestCheck | None:
        match = re.search(r"(?im)(?<!\S)(?:验证目标|verify-pytest)[：:][ \t]*(\S[^\r\n]*)", message)
        return cls(Path(cwd).resolve(), match[1].strip()) if match else None

    def command_args(self, command: str) -> list[str] | None:
        # Only a direct invocation can attest to the process exit code (no pipes or chains).
        try:
            args = shlex.split(command, posix=os.name != "nt")
        except ValueError:
            return None
        if not args or args[-1].strip('"') != self.target:
            return None
        for prefix in (["pytest"], ["python", "-m", "pytest"], ["python3", "-m", "pytest"]):
            if args[: len(prefix)] == prefix and all(
                arg in ("-q", "-v") for arg in args[len(prefix) : -1]
            ):
                return [*args[:-1], self.target]
        return None

    async def run(self, args: list[str], timeout: float) -> tuple[bytes, bytes, int]:
        self.status, self.detail = "unverified", "本次 pytest 未正常完成。"
        self.tested_digest = None
        file = Path(self.target.split("::", 1)[0])
        if file.suffix != ".py" or not (self.root / file).resolve().is_relative_to(self.root):
            raise ValueError("验证目标必须是工作区内的 pytest 文件或用例。")
        before = await asyncio.to_thread(_workspace_digest, self.root)
        with tempfile.TemporaryDirectory(prefix="paicli-pytest-") as temp:
            report = Path(temp, "result.xml")
            proc = await asyncio.create_subprocess_exec(
                shutil.which(args[0]) or args[0],
                *args[1:-1],
                "--rootdir=.",
                "-o",
                "junit_family=legacy",
                f"--junitxml={report}",
                "--",
                self.target,
                cwd=self.root,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            try:
                stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout)
            finally:
                if proc.returncode is None:
                    proc.kill()
                    await proc.wait()
            code = proc.returncode
            self.status, self.detail = self._read_result(report, code)
            self.tested_digest = before
        return stdout, stderr, code

    def _read_result(self, report: Path, code: int) -> tuple[str, str]:
        try:
            cases = ElementTree.parse(report).findall(".//testcase")
        except (OSError, ElementTree.ParseError):
            return "unverified", f"没有可读的本次 pytest 报告（退出码 {code}）。"
        if any(case.find(tag) is not None for case in cases for tag in ("failure", "error")):
            return "failed", f"pytest 报告包含失败或错误（退出码 {code}）。"
        if code or not cases or any(case.find("skipped") is not None for case in cases):
            return "unverified", f"退出码 {code}，目标未全部执行并通过。"
        target_file, *nodes = self.target.split("::")
        for case in cases:
            file = case.get("file", "")
            if not file or (self.root / file).resolve() != (self.root / target_file).resolve():
                return "unverified", "报告中的测试文件与指定目标不符。"
            # Pytest selects the requested node; validate the reported case for function targets.
            if nodes:
                name = case.get("name", "")
                classes = "." + case.get("classname", "")
                owners = nodes[:-1]
                if nodes[-1] not in (name, name.partition("[")[0]):
                    owners = nodes  # A class selector can collect multiple methods.
                if owners and not classes.endswith("." + ".".join(owners)):
                    return "unverified", "报告中的用例与指定目标不符。"
        return "passed", f"{len(cases)} 项通过。"

    async def verdict(self) -> dict[str, str]:
        status, detail = self.status, self.detail
        if status in ("passed", "failed"):
            if self.tested_digest is None:
                status, detail = "unverified", "无法核对测试时的工作区内容。"
            else:
                current = await asyncio.to_thread(_workspace_digest, self.root)
                if current is None:
                    status, detail = "unverified", "无法读取最终工作区进行核对。"
                elif current != self.tested_digest:
                    status, detail = "stale", "测试运行后工作区内容有变化，最终版本尚未验证。"
        return {"target": self.target, "status": status, "detail": detail}
