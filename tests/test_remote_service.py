"""离线端到端：保留真实 SSH 协议、远端入口、监督者、Git 和账本，只替换 ssh 和 Codex。"""
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

import helpers
import agent_nodes
import agent_runner
import agent_service
import agent_ssh
import agent_usage


@unittest.skipIf(os.name == "nt", "假 SSH 客户端使用 POSIX 解释器脚本")
class RemoteServiceTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve()
        self.root = self.base / "controller"
        self.remote = self.base / "remote"
        self.remote.mkdir()
        self.repo = helpers.make_git_repo(self.base / "受控仓库 project")
        self.codex = helpers.make_fake_cli(self.base / "bin", "codex")
        self.respond()
        self.policy()
        self.register()
        # 先让远端真实执行，再按动作丢一次回执，避免把“请求未送达”当作断线测试。
        ssh = self.base / "ssh"
        ssh.write_text(
            f"#!{sys.executable}\n"
            "import json, os, subprocess, sys\n"
            "from pathlib import Path\n"
            f"base = Path({str(self.base)!r})\n"
            f"worker = {str(helpers.REPO_ROOT / 'agent_remote.py')!r}\n"
            "os.environ.update(HOME=str(base), CLI_AGENT_RUNNER_DATA_DIR=str(base / 'remote'),\n"
            "                  CODEX_BIN=str(base / 'bin' / 'codex'), CLI_AGENT_RUNNER_TIMEOUT='30')\n"
            "wire = sys.stdin.buffer.read()\n"
            "action = json.loads(wire)['action']\n"
            "with (base / 'requests').open('a') as out:\n"
            "    print(action, file=out)\n"
            "reply = subprocess.run([sys.executable, '-E', '-X', 'utf8', '-u', worker],\n"
            "                       input=wire, stdout=subprocess.PIPE, check=True)\n"
            "drop = base / ('drop-' + action)\n"
            "if drop.exists() and json.loads(reply.stdout)['ok']:\n"
            "    drop.unlink()\n"
            "    sys.exit(255)\n"
            "sys.stdout.buffer.write(reply.stdout)\n",
            encoding="utf-8")
        ssh.chmod(0o700)
        stub = patch.object(agent_ssh, "_SSH", str(ssh))
        stub.start()
        self.addCleanup(stub.stop)
        self.addCleanup(self.stop_jobs)

    def register(self, modes=("read", "write")):
        agent_nodes.manage(self.root, action="register", node="desk", modes=list(modes), allow_manage=True)

    def policy(self, **changes):
        cfg = dict(clis=["codex"], modes=["read", "write"], roots=[str(self.repo)])
        (self.remote / "remote-policy.json").write_text(json.dumps({**cfg, **changes}), encoding="utf-8")

    def stop_jobs(self):
        with patch.dict(os.environ, CLI_AGENT_RUNNER_DATA_DIR=str(self.remote)):
            for path in (self.remote / "jobs").glob("ag-*/job.json"):
                if not (path.parent / "result.json").exists():
                    agent_runner.cancel_job(path.parent.name)

    def respond(self, answer="已处理", sleep=0):
        helpers.set_behavior(self.codex, routes=[{"prefix": ["--version"], "stdout": "codex-cli 1.2.3"},
                                                {"prefix": ["debug", "models"], "stdout": json.dumps({
                                                    "models": [{"slug": "offline-model"}]})},
                                                {"prefix": ["login", "status"], "stderr": "Logged in using ChatGPT"}],
                             events=[{"type": "thread.started", "thread_id": "conversation-1"},
                                     {"type": "turn.started"},
                                     {"type": "item.completed", "item": {"type": "agent_message", "text": answer}},
                                     {"type": "turn.completed", "usage": {"input_tokens": 8, "output_tokens": 3}}],
                             sleep=sleep)

    def executions(self):
        return [c for c in helpers.read_calls(self.codex) if c["argv"][1] == "exec"]

    def call(self, **params):
        node, args = agent_service.route({"wait_sec": 10, **params})
        self.assertEqual(node, "desk")
        return agent_service.remote_job(self.root, node, args)

    def start(self, **changes):
        params = dict(node="desk", cli="codex", mode="read", cwd=str(self.repo), prompt="检查临时仓库")
        return self.call(**{**params, **changes})

    def test_quota_match_over_ssh_needs_confirmed_identity_and_keeps_separate_ledgers(self):
        def seed(root, digest):
            quota = {"windows": [{"name": "codex.primary", "used_percent": 18}], "_scope": digest}
            with (patch.object(agent_usage.probes, "enabled", return_value=True),
                  patch.object(agent_usage.probes, "probe", return_value=quota)):
                agent_usage.report(root, "codex", refresh=True)
        def report():
            result = agent_service.usage(self.root, {"node": "all", "cli": "codex"})
            self.assertNotIn("_scope", json.dumps(result))
            self.assertNotIn("a" * 64, json.dumps(result))
            self.assertNotIn("error", result["nodes"]["desk"])
            return result
        seed(self.root, "a"*64)
        seed(self.remote, "b"*64)
        agent_usage.manage(self.root, "codex", action="pause")
        agent_usage.record_attempt(self.remote, {"cli": "codex", "id": "job"}, 1, self.remote, {"total_tokens": 5})
        # 用量及重置时间相同也不能判为同一账号。
        split = report()
        self.assertEqual(split["accounts"], {})
        self.assertIn("quota", split["nodes"]["desk"]["entries"][0])
        seed(self.remote, "a"*64)
        grouped = report()
        group, = grouped["accounts"].values()
        self.assertEqual(group["grouped_by"], "identity")
        self.assertEqual(group["nodes"], ["local", "desk"])
        self.assertEqual(group["node"], "desk")
        local, remote = (grouped["nodes"][n]["entries"][0] for n in group["nodes"])
        self.assertEqual(local["quota_ref"], remote["quota_ref"])
        self.assertNotIn("quota", local)
        self.assertNotIn("quota", remote)
        self.assertTrue(local["policies"][0]["paused"])
        self.assertFalse(remote["policies"])
        self.assertEqual((local["usage"]["jobs"], remote["usage"]["jobs"]), (0, 1))
        with patch.dict(os.environ, CLI_AGENT_RUNNER_USAGE_GROUPS='{"codex":"team"}'):
            explicit = report()
            self.assertEqual(explicit["accounts"]["codex/team"]["nodes"], ["local"])
            self.assertIn("quota", explicit["nodes"]["desk"]["entries"][0])
        single = agent_service.usage(self.root, {"node": "desk", "cli": "codex"})
        self.assertNotIn("_scope", json.dumps(single))
        self.assertIn("quota", single["entries"][0])

    def test_inventory_only_reveals_authorized_remote_clis(self):
        report = agent_service.inventory(self.root, node="desk", refresh=True)["nodes"][0]
        self.assertEqual(report["clis"], ["codex"])
        self.assertFalse(report["stale"])
        self.assertTrue(report["inventory"]["codex"]["runnable"])
        self.assertEqual(report["inventory"]["codex"]["auth"], "logged_in")
        self.assertNotIn(str(self.repo), json.dumps(report))
        self.policy(clis=[])
        result = agent_service.inventory(self.root, node="desk", refresh=True)["nodes"][0]
        self.assertFalse(result["inventory"])
        self.assertEqual(self.executions(), [])

    def test_lost_receipt_reconciles_without_replaying_or_double_counting(self):
        (self.base / "drop-start").touch()
        with self.assertRaisesRegex(ValueError, "受理状态未知.*ticket-1"):
            self.start(request_id="ticket-1", wait_sec=0)
        self.assertEqual((self.base / "requests").read_text().splitlines(), ["hello", "start"])
        recovered = self.call(node="desk", request_id="ticket-1")
        self.assertEqual(recovered["state"], "done", recovered)
        self.assertEqual(self.start(request_id="ticket-1")["id"], recovered["id"])
        with self.assertRaises(ValueError):
            self.start(request_id="ticket-1", prompt="另一份任务")
        # 从另一个客户端直接复用相同 request_id，远端也必须核对摘要。
        with self.assertRaisesRegex(ValueError, "参数"):
            agent_ssh.call(self.root, "desk", "start", {"request_id": "ticket-1", "mode": "read",
                           "cwd": str(self.repo), "cli": "codex", "prompt": "另一份任务"}, 10)
        self.assertEqual(len(self.executions()), 1)
        usage = agent_service.usage(self.root, {"job": recovered["id"], "cli": "codex"})["entries"][0]["usage"]
        self.assertEqual((usage["jobs"], usage["attempts"], usage["metrics"]["tokens"]), (1, 1, 11))
        for folder in (self.root / "outbound", self.remote / "dispatch"):
            receipts = list(folder.glob("*.json"))
            self.assertEqual(len(receipts), 1)
            self.assertNotIn("检查临时仓库", json.dumps(json.loads(receipts[0].read_text()), ensure_ascii=False))

    def test_lost_wait_keeps_handle_and_can_be_queried_again(self):
        self.respond(sleep=.6)
        (self.base / "drop-status").touch()
        first = self.start()
        self.assertTrue(first["connection_error"])
        self.assertEqual(first["state"], "running")
        self.assertEqual(self.call(job=first["id"])["state"], "done")
        self.assertEqual(self.call(node="desk", request_id=first["request_id"])["id"], first["id"])
        self.assertEqual(len(self.executions()), 1)

    def test_concurrent_duplicate_starts_share_one_remote_job(self):
        with ThreadPoolExecutor(max_workers=2) as pool:
            requests = [pool.submit(self.start, request_id="concurrent", wait_sec=0) for _ in range(2)]
            ids = [request.result()["id"] for request in requests]
        self.assertEqual(ids[0], ids[1])
        self.assertEqual(self.call(job=ids[0])["state"], "done")
        self.assertEqual(len(self.executions()), 1)

    def test_unicode_pagination_reads_the_full_answer(self):
        answer = "甲🙂乙" * 22000 + "终"
        self.respond(answer)
        first = self.start()
        self.assertEqual(first["state"], "done")
        self.assertNotEqual(first["result"]["answer"], answer)
        head = self.call(job=first["id"], offset=0, limit=65536)["page"]
        self.assertEqual((head["offset"], head["next_offset"], head["total"]), (0, 65536, len(answer)))
        tail = self.call(job=first["id"], offset=head["next_offset"])["page"]
        self.assertIsNone(tail["next_offset"])
        self.assertEqual(head["text"] + tail["text"], answer)
        for opts in ({"offset": -1}, {"offset": 0, "limit": 65537}, {"offset": 0, "cancel": True}):
            with self.subTest(opts=opts), self.assertRaises(ValueError):
                self.call(job=first["id"], **opts)

    def test_handle_routing_and_node_replacement_do_not_cross_identities(self):
        first = self.start(request_id="route-one")
        identity = (self.remote / "node-id").read_text()
        job, session = first["id"], first["result"]["session_id"]
        self.assertTrue(job.startswith(f"rj:desk:{identity}:read:ag-"))
        self.assertEqual(session, f"rs:desk:{identity}:read:conversation-1")
        self.assertEqual(agent_service.route({"job": "ag-local"}), ("local", {"job": "ag-local"}))
        for bad in ({"job": job, "node": "another"}, {"session": session, "mode": "write"},
                    {"session": "conversation-1", "node": "desk"}, {"job": job, "node": "local"}):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                agent_service.route(bad)
        (self.remote / "node-id").write_text("f" * 32)
        agent_nodes.manage(self.root, action="remove", node="desk")
        self.register()
        for bad in ({"job": job}, {"node": "desk", "request_id": "route-one"},
                    {"cli": "codex", "session": session, "cwd": str(self.repo), "prompt": "继续"}):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                self.call(**bad)
        self.assertEqual(len(self.executions()), 1)

    def test_worktree_resume_uses_original_root_even_from_effective_path(self):
        first = self.start(mode="write", worktree=True)
        self.assertEqual(first["state"], "done", first)
        session = first["result"]["session_id"]
        tree = Path(first["job"]["cwd"])
        self.assertFalse(tree.is_relative_to(self.repo))
        with self.assertRaises(ValueError):
            self.start(cwd=str(tree))
        for path in (tree, self.repo):
            resumed = self.call(cli="codex", session=session, cwd=str(path), prompt="在原会话继续")
            self.assertEqual(resumed["state"], "done", resumed)
            self.assertNotEqual(resumed["id"], first["id"])
            self.assertEqual(resumed["result"]["session_id"], session)
            self.assertEqual(resumed["job"]["mode"], "write")
            self.assertEqual(resumed["job"]["cwd"], str(tree))
            self.assertEqual(self.executions()[-1]["argv"][1:3], ["exec", "resume"])
        self.policy(roots=[str(self.base / "unrelated")])
        with self.assertRaises(ValueError):
            self.call(cli="codex", session=session, cwd=str(tree), prompt="撤销原目录后继续")
        self.assertEqual(len(self.executions()), 3)

    def test_remote_management_requires_permission_and_enforces_pause(self):
        def manage(action):
            return agent_ssh.call(self.root, "desk", "manage", {"cli": "codex", "action": action}, 10)

        with self.assertRaises(ValueError):
            manage("pause")
        self.policy(allow_manage=True)
        self.assertTrue(manage("pause")["paused"])
        with self.assertRaisesRegex(ValueError, "暂停"):
            self.start()
        self.assertFalse(self.executions())
        self.assertFalse(manage("resume")["paused"])
        self.assertEqual(self.start()["state"], "done")
        self.assertEqual(len(self.executions()), 1)

    def test_lowered_local_or_remote_modes_forbid_reading_and_cancelling_previous_write(self):
        self.respond(sleep=25)
        first = self.start(mode="write", wait_sec=0, request_id="write-task")
        job = first["id"]
        self.assertEqual(first["state"], "running")
        for local in (True, False):
            agent_nodes.manage(self.root, action="remove", node="desk")
            self.register(["read"] if local else ["read", "write"])
            if not local:
                self.policy(modes=["read"])
            for opts in ({"job": job}, {"job": job, "offset": 0}, {"node": "desk", "request_id": "write-task"},
                         {"job": job.replace(":write:", ":read:"), "cancel": True}, {"job": job, "cancel": True}):
                with self.subTest(local=local, opts=opts), self.assertRaises(ValueError):
                    self.call(wait_sec=0, **opts)
            self.assertFalse((Path(first["directory"]) / "cancel").exists())
        self.policy()
        self.assertEqual(self.call(job=job, cancel=True)["state"], "cancelled")
