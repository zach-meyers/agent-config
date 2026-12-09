#!/usr/bin/env python3
"""Tests for bulk_read.py. The worker is a stub script, never a real model."""

from __future__ import annotations

import io
import json
import os
import stat
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import bulk_read  # noqa: E402

STUB = """#!/usr/bin/env python3
import os, sys
log = os.environ["STUB_LOG"]
mode = os.environ.get("STUB_MODE", "ok")
args = sys.argv[1:]
open(log, "a").write(repr({"args": args, "active": os.environ.get("BULK_READ_ACTIVE"), "cwd": os.getcwd()}) + "\\n")
stdin = sys.stdin.read()
open(log + ".stdin", "w").write(stdin)
if mode == "unknown-flag" and "--tools" in args:
    sys.stderr.write("error: unknown option '--tools'\\n"); sys.exit(1)
if mode == "fail":
    sys.stderr.write("boom\\n"); sys.exit(1)
if mode == "empty":
    sys.exit(0)
print("stub answer")
"""


def make_file(directory: Path, name: str, lines: int, *, trailing_newline: bool = True) -> Path:
    path = directory / name
    body = "\n".join(f"line {i}" for i in range(lines))
    path.write_text(body + ("\n" if trailing_newline else ""))
    return path


class HookTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.addCleanup(self.tmp.cleanup)
        stub = self.dir / "claude"
        stub.write_text(STUB)
        stub.chmod(stub.stat().st_mode | stat.S_IXUSR)
        env = {bulk_read.CLAUDE_BIN_ENV: str(stub), "STUB_LOG": str(self.dir / "log")}
        patcher = mock.patch.dict(os.environ, env)
        patcher.start()
        self.addCleanup(patcher.stop)
        for name in (bulk_read.ACTIVE_ENV, bulk_read.DISABLE_ENV):
            os.environ.pop(name, None)

    def payload(self, path: Path | str, **tool_input: object) -> dict:
        return {
            "tool_name": "Read",
            "tool_input": {"file_path": str(path), **tool_input},
            "cwd": str(self.dir),
        }

    def test_blocks_large_whole_file_read(self) -> None:
        path = make_file(self.dir, "big.md", 441)
        reason = bulk_read.decide(self.payload(path))
        self.assertIsNotNone(reason)
        self.assertIn("441 lines", reason)
        self.assertIn("bulk_read.py", reason)
        self.assertIn(str(path), reason)
        self.assertIn("offset and limit", reason)

    def test_threshold_is_strictly_greater_than_350_newlines(self) -> None:
        self.assertIsNone(bulk_read.decide(self.payload(make_file(self.dir, "a.md", 350))))
        self.assertIsNotNone(bulk_read.decide(self.payload(make_file(self.dir, "b.md", 351))))

    def test_ranged_reads_pass(self) -> None:
        path = make_file(self.dir, "big.md", 500)
        self.assertIsNone(bulk_read.decide(self.payload(path, offset=1, limit=100)))
        self.assertIsNone(bulk_read.decide(self.payload(path, limit=100)))
        self.assertIsNone(bulk_read.decide(self.payload(path, offset=0)))

    def test_exempt_extensions_pass_case_insensitively(self) -> None:
        for name in ("a.png", "a.PNG", "a.jpg", "a.JPEG", "a.gif", "a.webp", "a.PDF"):
            path = make_file(self.dir, name, 500)
            self.assertIsNone(bulk_read.decide(self.payload(path)), name)

    def test_pdf_pages_parameter_passes(self) -> None:
        path = make_file(self.dir, "big.txt", 500)
        self.assertIsNone(bulk_read.decide(self.payload(path, pages="1-3")))

    def test_binary_file_passes(self) -> None:
        path = self.dir / "blob.bin"
        path.write_bytes(b"\0" + b"\n" * 1000)
        self.assertIsNone(bulk_read.decide(self.payload(path)))

    def test_missing_directory_and_unreadable_pass(self) -> None:
        self.assertIsNone(bulk_read.decide(self.payload(self.dir / "nope.md")))
        self.assertIsNone(bulk_read.decide(self.payload(self.dir)))
        locked = make_file(self.dir, "locked.md", 500)
        locked.chmod(0)
        self.addCleanup(locked.chmod, 0o644)
        if os.geteuid() != 0:
            self.assertIsNone(bulk_read.decide(self.payload(locked)))

    def test_relative_path_resolves_against_payload_cwd(self) -> None:
        make_file(self.dir, "rel.md", 500)
        self.assertIsNotNone(bulk_read.decide(self.payload("rel.md")))

    def test_symlink_is_followed(self) -> None:
        target = make_file(self.dir, "target.md", 500)
        link = self.dir / "link.md"
        link.symlink_to(target)
        self.assertIsNotNone(bulk_read.decide(self.payload(link)))

    def test_file_without_trailing_newline_counts_newline_bytes(self) -> None:
        path = make_file(self.dir, "nonl.md", 352, trailing_newline=False)  # 351 newlines
        self.assertIsNotNone(bulk_read.decide(self.payload(path)))
        path = make_file(self.dir, "nonl2.md", 351, trailing_newline=False)  # 350 newlines
        self.assertIsNone(bulk_read.decide(self.payload(path)))

    def test_other_tools_and_malformed_payloads_pass(self) -> None:
        path = make_file(self.dir, "big.md", 500)
        self.assertIsNone(bulk_read.decide({"tool_name": "Bash", "tool_input": {"command": "ls"}}))
        self.assertIsNone(bulk_read.decide({"tool_name": "Read", "tool_input": "x"}))
        self.assertIsNone(bulk_read.decide({"tool_name": "Read", "tool_input": {}}))
        self.assertIsNone(bulk_read.decide({"tool_name": "Read", "tool_input": {"file_path": 7}}))
        self.assertIsNone(bulk_read.decide({"tool_name": "Read", "tool_input": {"file_path": ""}}))
        self.assertIsNotNone(bulk_read.decide(self.payload(path)))

    def test_worker_env_and_disable_switch_pass(self) -> None:
        path = make_file(self.dir, "big.md", 500)
        with mock.patch.dict(os.environ, {bulk_read.ACTIVE_ENV: "1"}):
            self.assertIsNone(bulk_read.decide(self.payload(path)))
        with mock.patch.dict(os.environ, {bulk_read.DISABLE_ENV: "1"}):
            self.assertIsNone(bulk_read.decide(self.payload(path)))

    def test_fails_open_without_worker(self) -> None:
        path = make_file(self.dir, "big.md", 500)
        with mock.patch.dict(os.environ, {bulk_read.CLAUDE_BIN_ENV: str(self.dir / "missing")}):
            self.assertIsNone(bulk_read.decide(self.payload(path)))

    def test_path_with_spaces_is_shell_quoted(self) -> None:
        sub = self.dir / "my docs"
        sub.mkdir()
        path = make_file(sub, "big file.md", 500)
        reason = bulk_read.decide(self.payload(path))
        self.assertIn("'" + str(path) + "'", reason)

    def run_hook(self, stdin: str) -> tuple[int, str]:
        out = io.StringIO()
        with mock.patch.object(sys, "stdin", io.StringIO(stdin)), redirect_stdout(out):
            code = bulk_read.cmd_hook(mock.Mock())
        return code, out.getvalue()

    def test_hook_emits_claude_deny_json(self) -> None:
        path = make_file(self.dir, "big.md", 500)
        code, out = self.run_hook(json.dumps(self.payload(path)))
        self.assertEqual(code, 0)
        decision = json.loads(out)["hookSpecificOutput"]
        self.assertEqual(decision["hookEventName"], "PreToolUse")
        self.assertEqual(decision["permissionDecision"], "deny")
        self.assertIn("500 lines", decision["permissionDecisionReason"])

    def test_hook_is_silent_and_exits_zero_on_garbage(self) -> None:
        for stdin in ("", "not json", "[]", "null"):
            code, out = self.run_hook(stdin)
            self.assertEqual((code, out), (0, ""), stdin)


class ReadTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.addCleanup(self.tmp.cleanup)
        stub = self.dir / "claude"
        stub.write_text(STUB)
        stub.chmod(stub.stat().st_mode | stat.S_IXUSR)
        self.log = self.dir / "log"
        env = {bulk_read.CLAUDE_BIN_ENV: str(stub), "STUB_LOG": str(self.log)}
        patcher = mock.patch.dict(os.environ, env)
        patcher.start()
        self.addCleanup(patcher.stop)
        os.environ.pop(bulk_read.ACTIVE_ENV, None)
        os.environ.pop("STUB_MODE", None)

    def read(self, *argv: str) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = bulk_read.main(["read", *argv])
        return code, out.getvalue(), err.getvalue()

    def calls(self) -> list[dict]:
        return [eval(line) for line in self.log.read_text().splitlines()]  # noqa: S307 - own stub output

    def test_happy_path_sends_numbered_file_and_question_on_stdin(self) -> None:
        path = make_file(self.dir, "doc.md", 3)
        code, out, _ = self.read("--question", "what is line 2?", str(path))
        self.assertEqual((code, out.strip()), (0, "stub answer"))
        stdin = Path(str(self.log) + ".stdin").read_text()
        self.assertIn('<file path="%s" lines="3">' % path, stdin)
        self.assertIn("     2\tline 1", stdin)
        self.assertTrue(stdin.rstrip().endswith("Question: what is line 2?"))
        call = self.calls()[0]
        self.assertEqual(call["active"], "1")
        self.assertNotEqual(Path(call["cwd"]).resolve(), Path.cwd().resolve())
        for flag in ("-p", "--model", "claude-haiku-5-5", "--tools", "--no-session-persistence"):
            self.assertIn(flag, call["args"])

    def test_multiple_files_get_separate_blocks(self) -> None:
        a, b = make_file(self.dir, "a.md", 2), make_file(self.dir, "b.md", 2)
        code, _, _ = self.read("--question", "q", str(a), str(b))
        self.assertEqual(code, 0)
        stdin = Path(str(self.log) + ".stdin").read_text()
        self.assertEqual(stdin.count("<file path="), 2)

    def test_missing_question_and_paths_are_usage_errors(self) -> None:
        path = make_file(self.dir, "doc.md", 2)
        code, _, err = self.read(str(path))
        self.assertEqual(code, 2)
        self.assertIn("--question", err)
        code, _, err = self.read("--question", "q")
        self.assertEqual(code, 2)
        self.assertIn("no file paths", err)
        code, _, _ = self.read("--question", "   ", str(path))
        self.assertEqual(code, 2)

    def test_missing_directory_and_binary_inputs_fail_cleanly(self) -> None:
        (self.dir / "sub").mkdir()
        blob = self.dir / "blob.bin"
        blob.write_bytes(b"\0abc")
        for target, needle in (
            (self.dir / "none.md", "no such file"),
            (self.dir / "sub", "not a regular file"),
            (blob, "binary"),
        ):
            code, _, err = self.read("--question", "q", str(target))
            self.assertEqual(code, 2, target)
            self.assertIn(needle, err)
        self.assertFalse(self.log.exists())  # the worker was never called

    def test_oversize_input_is_refused_before_calling_the_worker(self) -> None:
        path = make_file(self.dir, "doc.md", 200)
        code, _, err = self.read("--question", "q", "--max-chars", "100", str(path))
        self.assertEqual(code, 2)
        self.assertIn("limit", err)
        self.assertFalse(self.log.exists())

    def test_empty_file_is_allowed(self) -> None:
        path = self.dir / "empty.md"
        path.write_text("")
        code, out, _ = self.read("--question", "q", str(path))
        self.assertEqual((code, out.strip()), (0, "stub answer"))

    def test_invalid_utf8_is_replaced_not_fatal(self) -> None:
        path = self.dir / "latin.md"
        path.write_bytes(b"caf\xe9\nok\n")
        code, _, _ = self.read("--question", "q", str(path))
        self.assertEqual(code, 0)

    def test_worker_failure_and_empty_answer_are_reported(self) -> None:
        path = make_file(self.dir, "doc.md", 2)
        for mode, needle in (("fail", "worker failed"), ("empty", "empty answer")):
            with mock.patch.dict(os.environ, {"STUB_MODE": mode}):
                code, _, err = self.read("--question", "q", str(path))
            self.assertEqual(code, 3, mode)
            self.assertIn(needle, err)

    def test_unknown_flag_retries_with_minimal_flags_and_inlines_system_prompt(self) -> None:
        path = make_file(self.dir, "doc.md", 2)
        with mock.patch.dict(os.environ, {"STUB_MODE": "unknown-flag"}):
            code, out, _ = self.read("--question", "q", str(path))
        self.assertEqual((code, out.strip()), (0, "stub answer"))
        first, second = self.calls()
        self.assertIn("--tools", first["args"])
        self.assertEqual(second["args"], ["-p", "--model", "claude-haiku-5-5"])
        self.assertIn(bulk_read.WORKER_SYSTEM_PROMPT, Path(str(self.log) + ".stdin").read_text())

    def test_missing_worker_binary_is_reported(self) -> None:
        path = make_file(self.dir, "doc.md", 2)
        with mock.patch.dict(os.environ, {bulk_read.CLAUDE_BIN_ENV: str(self.dir / "missing")}):
            code, _, err = self.read("--question", "q", str(path))
        self.assertEqual(code, 3)
        self.assertIn("claude CLI not found", err)

    def test_model_override(self) -> None:
        path = make_file(self.dir, "doc.md", 2)
        self.read("--question", "q", "--model", "claude-sonnet-5-5", str(path))
        self.assertIn("claude-sonnet-5-5", self.calls()[0]["args"])


if __name__ == "__main__":
    unittest.main()
