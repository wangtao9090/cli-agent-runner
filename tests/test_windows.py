"""通用管道和启动协议在所有系统验证，Win32 内核作业在 Windows 验证。"""
from contextlib import ExitStack, nullcontext
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

import agent_windows as windows
from agent_types import LaunchSpec, Request


class WindowsJobTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="runner 任务 ")
        self.addCleanup(temp.cleanup)
        self.directory = Path(temp.name)
        self.attempt = self.directory / "attempt-1"
        self.attempt.mkdir()

    def test_gate_refuses_an_unregistered_launcher(self):
        result = subprocess.run([sys.executable, "-I", "-S", "-c", windows._GATE,
                                 sys.executable, "-c", "print('started')"],
                                capture_output=True, input=b"\0\0\0\0", timeout=10)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(result.stdout, b"")

    def test_gate_and_concurrent_pipes_preserve_input_and_redact_both_streams(self):
        secret = "runner-test-opaque"
        payload = "这是一份大任务书\r\n".encode() * 20000
        fake = r"""
import json, sys
sys.stderr.buffer.write(b'a' * 150000 + b'\r\nrunner-test-opaque')
sys.stderr.buffer.flush()
event = {'usage': {'input_tokens': 13}, 'account': {'email': 'private@example.invalid'},
         'text': 'runner-test-opaque'}
sys.stdout.buffer.write(json.dumps(event, indent=2).replace('\n', '\r\n').encode() + b'\r\n')
sys.stdout.buffer.flush()
print(len(sys.stdin.buffer.read()), flush=True)
sys.stdout.buffer.write(b'{"account":{"email":"private@example.invalid"')
"""
        python = getattr(sys, "_base_executable", None) or sys.executable
        command = [python, "-I", "-S", "-c", windows._GATE, sys.executable, "-c", fake]
        with subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as proc:
            deadline = time.monotonic() + 10
            code, state = windows._drive(proc, self.attempt, windows.Redactor({"API_KEY": secret}), payload,
                                         lambda: "timeout" if time.monotonic() > deadline else None, proc.kill)
        self.assertEqual((code, state), (0, None))
        lines = (self.attempt / "events.jsonl").read_text(encoding="utf-8").splitlines()
        self.assertEqual(json.loads(lines[0]), {"usage": {"input_tokens": 13}, "text": "[已隐藏]"})
        self.assertEqual(int(lines[1]), len(payload))
        self.assertIn("未闭合", lines[2])
        self.assertIn("[已隐藏]", (self.attempt / "stderr.log").read_text(encoding="utf-8"))
        for path in self.attempt.iterdir():
            self.assertNotIn(secret.encode(), path.read_bytes())
            self.assertNotIn(b"private@example.invalid", path.read_bytes())

    def test_full_stdin_and_output_without_newline_cannot_block_timeout_or_cancel(self):
        script = "import sys,time;sys.stdout.buffer.write(b'x'*300000);sys.stdout.buffer.flush();time.sleep(30)"
        for state in ("timeout", "cancelled"):
            with self.subTest(state=state), subprocess.Popen(
                    [sys.executable, "-c", script], stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE, stderr=subprocess.PIPE) as proc:
                start = time.monotonic()
                result = windows._drive(proc, self.attempt, windows.Redactor({}), b"y" * 1000000,
                                        lambda: state if time.monotonic() - start > .25 else None, proc.kill)
                self.assertEqual(result[1], state)
                self.assertLess(time.monotonic() - start, 5)

    def test_identity_rejects_malformed_record_wrong_job_and_reused_pid(self):
        file = self.directory / "supervisor.json"
        kernel = Mock()
        with patch.object(windows, "_kernel", kernel, create=True), \
                patch.object(windows, "_process", side_effect=lambda *args: nullcontext(42)), \
                patch.object(windows, "_created", return_value=10), \
                patch.object(windows, "_running", side_effect=lambda *args: len(args) == 1):
            for record in (None, {}, {"job_id": self.directory.name, "pid": True, "created": 10},
                           {"job_id": "other", "pid": 500, "created": 10},
                           {"job_id": self.directory.name, "pid": 500, "created": 11}):
                file.write_text(json.dumps(record), encoding="utf-8")
                self.assertFalse(windows.alive(self.directory))
                self.assertFalse(windows.terminate(self.directory))
                kernel.TerminateProcess.assert_not_called()
            file.write_text(json.dumps({"job_id": self.directory.name, "pid": 500, "created": 10}),
                            encoding="utf-8")
            self.assertTrue(windows.alive(self.directory))
            self.assertTrue(windows.terminate(self.directory))
            kernel.TerminateProcess.assert_called_once_with(42, 1)

    def test_breakaway_denial_is_not_retried_as_attached_worker(self):
        with patch.multiple(subprocess, DETACHED_PROCESS=8, CREATE_NEW_PROCESS_GROUP=512,
                            CREATE_BREAKAWAY_FROM_JOB=0x01000000, create=True), \
                patch.object(subprocess, "Popen", side_effect=PermissionError) as spawn:
            with self.assertRaisesRegex(ValueError, "独立监督者"):
                windows.launch(self.directory, {"prompt": "机密任务"}, {})
            spawn.assert_called_once()
            self.assertEqual(spawn.call_args.kwargs["creationflags"], 8 | 512 | 0x01000000)
            self.assertNotIn("机密任务", repr(spawn.call_args.args))

    def test_no_job_payload_is_sent_if_launcher_still_belongs_to_host(self):
        class Pipe(io.BytesIO):
            def close(self):
                self.before_close = self.getvalue()
                super().close()

        def assigned(process, job, output):
            output._obj.value = True
            return 1

        proc = Mock(pid=500, stdin=Pipe())
        kernel = Mock()
        kernel.IsProcessInJob.side_effect = assigned
        with patch.multiple(subprocess, DETACHED_PROCESS=8, CREATE_NEW_PROCESS_GROUP=512,
                            CREATE_BREAKAWAY_FROM_JOB=0x01000000, create=True), \
                patch.object(subprocess, "Popen", return_value=proc), \
                patch.object(windows, "_process", return_value=nullcontext(42)), \
                patch.object(windows, "_kernel", kernel, create=True):
            with self.assertRaisesRegex(ValueError, "宿主 Job Object"):
                windows.launch(self.directory, {"prompt": "机密任务"}, {})
            self.assertEqual(proc.stdin.before_close, b"")
            proc.kill.assert_called_once()

    def test_rejects_batch_files_before_starting_a_process(self):
        request = Request("codex", "任务", self.directory, "read")
        for name in ("fake.cmd", "cli.BAT"):
            spec = LaunchSpec([name, "exec"], b"hello", (), {})
            with self.assertRaisesRegex(ValueError, "原生可执行文件"):
                windows.execute(self.directory, self.attempt, spec, request, lambda: None, set())

    @unittest.skipUnless(os.name == "nt", "Windows 原生 PATH 搜索")
    def test_version_and_dispatch_use_same_exe_even_if_cmd_is_first(self):
        import agent_probes
        from agent_adapters.common import executable
        from agent_types import AdapterError
        from contextlib import chdir
        shim = self.directory / "npm"
        native = self.directory / "native"
        shim.mkdir()
        native.mkdir()
        (self.directory / "codex.exe").touch()
        (shim / "codex.cmd").touch()
        binary = native / "codex.exe"
        binary.touch()
        env = {"PATH": os.pathsep.join((".", str(shim), str(native))), "CODEX_BIN": ""}
        with chdir(self.directory), patch.dict(os.environ, env):
            self.assertEqual(agent_probes.cli_binary("codex"), str(binary))
            self.assertEqual(executable("codex", "CODEX_BIN"), str(binary))
            os.environ["CODEX_BIN"] = str(shim / "codex.cmd")
            self.assertIsNone(agent_probes.cli_binary("codex"))
            with self.assertRaises(AdapterError):
                executable("codex", "CODEX_BIN")

    def test_success_with_unicode_pipe_and_no_unredacted_output_file(self):
        script = (
            "import json, os, sys;"
            "assert '-o' not in sys.argv;"
            "print(json.dumps({'text': sys.stdin.buffer.read().decode('utf-8'), 'usage': {'input_tokens': 5}}));"
            "print(os.environ['RUNNER_TEST_SECRET'], file=sys.stderr)"
        )
        raw_file = self.attempt / "last_message.txt"
        spec = LaunchSpec([sys.executable, "-c", script, "-o", str(raw_file)],
                          "测试文本".encode(), (), {"RUNNER_TEST_SECRET": "opaque-secret"})
        request = Request("codex", "任务", self.directory, "read")
        deadline = time.monotonic() + 10
        with ExitStack() as stack:
            if os.name != "nt":
                # 仅替代内核作业，仍启动真实解释器并走完整的授权和管道路径。
                stack.enter_context(patch.object(windows, "_kernel", Mock(), create=True))
                stack.enter_context(patch.object(subprocess, "CREATE_NO_WINDOW", 0, create=True))
            status = windows.execute(self.directory, self.attempt, spec, request,
                                     lambda: "timeout" if time.monotonic() > deadline else None, set())
        self.assertEqual(status, (0, None))
        self.assertFalse(raw_file.exists())
        event = json.loads((self.attempt / "events.jsonl").read_text(encoding="utf-8"))
        self.assertEqual(event, {"text": "测试文本", "usage": {"input_tokens": 5}})
        self.assertEqual((self.attempt / "stderr.log").read_text(encoding="utf-8").strip(), "[已隐藏]")

    @unittest.skipUnless(os.name == "nt", "Windows 原生 Job Object")
    def test_native_cancel_kills_child_and_grandchild(self):
        # 用独立进程组模拟从 CLI 启动的长时间运行命令。
        grandchild = (
            "from pathlib import Path;import time;Path('ready').touch();"
            "time.sleep(1.5);Path('leaked').touch()"
        )
        cli = (
            "import subprocess, sys, time;"
            "subprocess.Popen([sys.executable, '-c', sys.argv[1]], "
            "creationflags=subprocess.CREATE_NEW_PROCESS_GROUP);time.sleep(15)"
        )
        spec = LaunchSpec([sys.executable, "-c", cli, grandchild], b"", (), {})
        request = Request("codex", "任务", self.directory, "read")
        deadline = time.monotonic() + 10

        def stop():
            if (self.directory / "ready").exists():
                return "cancelled"
            if time.monotonic() >= deadline:
                return "timeout"

        _, state = windows.execute(self.directory, self.attempt, spec, request, stop, set())
        self.assertEqual(state, "cancelled")
        time.sleep(1.6)
        self.assertFalse((self.directory / "leaked").exists())

    @unittest.skipUnless(os.name == "nt", "Windows 原生进程身份")
    def test_native_supervisor_termination(self):
        with subprocess.Popen([sys.executable, "-c", "import time; time.sleep(10)"]) as proc:
            try:
                with windows._process(proc.pid) as handle:
                    record = {"job_id": self.directory.name, "pid": proc.pid, "created": windows._created(handle)}
                windows.core._write_json_atomic(self.directory / "supervisor.json", record)
                self.assertTrue(windows.alive(self.directory))
                self.assertTrue(windows.terminate(self.directory))
                self.assertFalse(windows.alive(self.directory))
                self.assertFalse(windows.terminate(self.directory))
            finally:
                proc.kill()
