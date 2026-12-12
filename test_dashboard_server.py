#!/usr/bin/env python3
"""Unit tests for dGEN1 Orca mini-dashboard server and dgen1_status.py."""
import json
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest import mock
from urllib.error import HTTPError
from urllib.request import Request, urlopen

sys.path.insert(0, str(Path(__file__).resolve().parent))

import dashboard_server
import dgen1_status


class TestParsers(unittest.TestCase):
    def test_parse_orca_status_online(self):
        out = json.dumps(
            {
                "id": "local",
                "ok": True,
                "result": {
                    "runtime": {"state": "running", "reachable": True},
                    "app": {"running": True, "version": "1.9.0"},
                },
            }
        )
        res = dashboard_server.parse_orca_status(0, out, "")
        self.assertTrue(res["online"])
        self.assertEqual(res["runtimeState"], "running")
        self.assertTrue(res["reachable"])
        self.assertTrue(res["appRunning"])
        self.assertEqual(res["appVersion"], "1.9.0")
        self.assertIsNone(res["error"])

    def test_parse_orca_status_error_envelope(self):
        out = json.dumps(
            {
                "ok": False,
                "error": {"code": "runtime_unavailable", "message": "Orca is not running"},
            }
        )
        res = dashboard_server.parse_orca_status(1, out, "")
        self.assertFalse(res["online"])
        self.assertEqual(res["error"], "Orca is not running")

    def test_parse_worktree_list_filters_and_sorts_top_4(self):
        out = json.dumps(
            {
                "ok": True,
                "result": {
                    "worktrees": [
                        {
                            "displayName": "archived-wt",
                            "branch": "old",
                            "workspaceStatus": "idle",
                            "isUnread": True,
                            "archived": True,
                            "lastActivityAt": "2026-12-06T12:59:00Z",
                            "path": "/tmp/archived",
                        },
                        {
                            "displayName": "read-newest",
                            "branch": "feat/a",
                            "workspaceStatus": "ready",
                            "isUnread": False,
                            "lastActivityAt": "2026-12-06T12:50:00Z",
                            "path": "/tmp/a",
                        },
                        {
                            "displayName": "unread-older",
                            "branch": "feat/b",
                            "workspaceStatus": "working",
                            "isUnread": True,
                            "lastActivityAt": "2026-12-06T12:10:00Z",
                            "path": "/tmp/b",
                        },
                        {
                            "displayName": "unread-newer",
                            "branch": "feat/c",
                            "workspaceStatus": "blocked",
                            "isUnread": True,
                            "lastActivityAt": "2026-12-06T12:40:00Z",
                            "path": "/tmp/c",
                        },
                        {
                            "displayName": "read-mid",
                            "branch": "feat/d",
                            "workspaceStatus": "idle",
                            "isUnread": False,
                            "lastActivityAt": "2026-12-06T12:20:00Z",
                            "path": "/tmp/d",
                        },
                        {
                            "displayName": "read-oldest",
                            "branch": "feat/e",
                            "workspaceStatus": "idle",
                            "isUnread": False,
                            "lastActivityAt": "2026-12-06T11:00:00Z",
                            "path": "/tmp/e",
                        },
                    ]
                },
            }
        )
        res = dashboard_server.parse_worktree_list(0, out, "")
        self.assertIsNone(res["error"])
        self.assertEqual(res["total"], 5)
        names = [item["displayName"] for item in res["items"]]
        self.assertEqual(names, ["unread-newer", "unread-older", "read-newest", "read-mid"])
        self.assertEqual(res["items"][0]["branch"], "feat/c")
        self.assertTrue(res["items"][0]["isUnread"])

    def test_parse_inbox_counts_and_top_2(self):
        out = json.dumps(
            {
                "ok": True,
                "result": {
                    "messages": [
                        {
                            "subject": "Old handled",
                            "from": "bot:a",
                            "type": "info",
                            "handled": True,
                            "priority": "low",
                            "createdAt": "2026-12-06T10:00:00Z",
                        },
                        {
                            "subject": "Urgent review",
                            "from": "bot:eommu",
                            "type": "question",
                            "handled": False,
                            "priority": "high",
                            "createdAt": "2026-12-06T12:30:00Z",
                        },
                        {
                            "subject": "Daily summary",
                            "from": "bot:gagye",
                            "type": "report",
                            "handled": False,
                            "priority": "normal",
                            "createdAt": "2026-12-06T12:00:00Z",
                        },
                    ]
                },
            }
        )
        res = dashboard_server.parse_inbox(0, out, "")
        self.assertIsNone(res["error"])
        self.assertEqual(res["totalCount"], 3)
        self.assertEqual(res["unreadCount"], 2)
        self.assertEqual(len(res["items"]), 2)
        self.assertEqual(res["items"][0]["subject"], "Urgent review")
        self.assertEqual(res["items"][0]["from"], "bot:eommu")
        self.assertFalse(res["items"][0]["handled"])
        self.assertEqual(res["items"][1]["subject"], "Daily summary")

    def test_parse_automations(self):
        out = json.dumps(
            {
                "ok": True,
                "result": {
                    "automations": [
                        {"id": "1", "enabled": True},
                        {"id": "2", "enabled": False},
                        {"id": "3", "status": "scheduled"},
                        {"id": "4", "status": "paused", "paused": True},
                    ]
                },
            }
        )
        res = dashboard_server.parse_automations(0, out, "")
        self.assertIsNone(res["error"])
        self.assertEqual(res["total"], 4)
        self.assertEqual(res["enabled"], 2)

    def test_parse_bot_list_text(self):
        out = "NAME        STATUS\n----------  ------\neommu       ready\ngagye       ready\nnotify      ready\n"
        res = dashboard_server.parse_bot_list(0, out, "")
        self.assertIsNone(res["error"])
        self.assertEqual(res["count"], 3)


class TestCollectorAndHTTP(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.status_file = Path(self.tmpdir.name) / ".last_status.json"
        self.status_file.write_text(
            json.dumps(
                {
                    "state": "working",
                    "title": "Running tests",
                    "subtitle": "dgen1-companion",
                    "updated_at": 1700000000.0,
                }
            ),
            encoding="utf-8",
        )
        self.call_count = 0

        def fake_runner(args, timeout):
            self.call_count += 1
            joined = " ".join(args[1:])
            if joined == "status --json":
                return (
                    0,
                    json.dumps(
                        {
                            "ok": True,
                            "result": {
                                "runtime": {"state": "running", "reachable": True},
                                "app": {"running": True, "version": "2.0.0"},
                            },
                        }
                    ),
                    "",
                    None,
                )
            if joined == "worktree list --json":
                return (
                    0,
                    json.dumps(
                        {
                            "ok": True,
                            "result": [
                                {
                                    "displayName": "dgen1-companion",
                                    "branch": "main",
                                    "workspaceStatus": "working",
                                    "isUnread": True,
                                    "lastActivityAt": "2026-12-06T12:00:00Z",
                                    "path": "/Users/sunmoo/Projects/dgen1-companion",
                                }
                            ],
                        }
                    ),
                    "",
                    None,
                )
            if joined == "orchestration inbox --json":
                return (0, json.dumps({"ok": True, "result": []}), "", None)
            if joined == "automations list --json":
                return (-1, "", "", "timeout after 4s")
            if joined == "bot list":
                return (0, "eommu\ngagye\n", "", None)
            return (0, "", "", None)

        self.collector = dashboard_server.StateCollector(
            orca_bin="orca",
            last_status_path=self.status_file,
            cache_ttl=10.0,
            cmd_timeout=4.0,
            cmd_runner=fake_runner,
        )

        self.action_calls = []

        def fake_action_runner(args, timeout):
            self.action_calls.append(args)
            return (0, "", "", None)

        self.executor = dashboard_server.ActionExecutor(
            last_status_path=self.status_file,
            cmd_runner=fake_action_runner,
        )
        self.server = dashboard_server.create_server(
            host="127.0.0.1",
            port=0,
            collector=self.collector,
            action_executor=self.executor,
        )
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)
        self.tmpdir.cleanup()

    def test_collector_partial_failure_and_ttl_cache(self):
        state1 = self.collector.get_state()
        self.assertTrue(state1["orca"]["online"])
        self.assertEqual(state1["agent"]["state"], "working")
        self.assertEqual(state1["bots"]["count"], 2)
        self.assertTrue(state1["partial"])
        self.assertEqual(len(state1["errors"]), 1)
        self.assertIn("automations", state1["errors"][0])

        calls_after_first = self.call_count
        state2 = self.collector.get_state()
        self.assertEqual(self.call_count, calls_after_first)
        self.assertEqual(state1["timestamp"], state2["timestamp"])

        self.collector.get_state(force=True)
        self.assertGreater(self.call_count, calls_after_first)

    def test_get_root_html(self):
        with urlopen(f"http://127.0.0.1:{self.port}/") as resp:
            self.assertEqual(resp.status, 200)
            self.assertIn("text/html", resp.headers.get("Content-Type", ""))
            body = resp.read().decode("utf-8")
            self.assertIn("<title>Orca</title>", body)
            self.assertTrue(dashboard_server.is_allowed_client_ip("127.0.0.1"))
            self.assertTrue(dashboard_server.is_allowed_client_ip("192.168.0.228"))
            self.assertTrue(dashboard_server.is_allowed_client_ip("100.90.188.79"))
            self.assertFalse(dashboard_server.is_allowed_client_ip("8.8.8.8"))
            self.assertIn("/api/state", body)
            self.assertIn("/api/action", body)
            self.assertIn("Clear LED", body)
            self.assertIn("Focus Orca", body)
            self.assertIn("Refresh", body)

    def test_get_api_state(self):
        with urlopen(f"http://127.0.0.1:{self.port}/api/state") as resp:
            self.assertEqual(resp.status, 200)
            data = json.loads(resp.read().decode("utf-8"))
            self.assertTrue(data["orca"]["online"])
            self.assertEqual(data["worktrees"]["total"], 1)
            self.assertEqual(data["agent"]["title"], "Running tests")

    def test_post_action_clear(self):
        req = Request(
            f"http://127.0.0.1:{self.port}/api/action",
            data=json.dumps({"action": "clear"}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urlopen(req) as resp:
            self.assertEqual(resp.status, 200)
            data = json.loads(resp.read().decode("utf-8"))
            self.assertTrue(data["ok"])
            self.assertEqual(data["action"], "clear")

        saved = json.loads(self.status_file.read_text(encoding="utf-8"))
        self.assertEqual(saved["state"], "clear")
        self.assertEqual(len(self.action_calls), 1)
        self.assertEqual(self.action_calls[0][-1], "clear")

    def test_post_action_focus_orca(self):
        req = Request(
            f"http://127.0.0.1:{self.port}/api/action",
            data=json.dumps({"action": "focus_orca"}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urlopen(req) as resp:
            self.assertEqual(resp.status, 200)
            data = json.loads(resp.read().decode("utf-8"))
            self.assertTrue(data["ok"])
            self.assertEqual(data["action"], "focus_orca")
        self.assertEqual(self.action_calls[-1], ["open", "-a", "Orca"])

    def test_post_action_unknown_rejected_400(self):
        req = Request(
            f"http://127.0.0.1:{self.port}/api/action",
            data=json.dumps({"action": "reboot"}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with self.assertRaises(HTTPError) as ctx:
            urlopen(req)
        self.assertEqual(ctx.exception.code, 400)


class TestDgen1StatusLastFile(unittest.TestCase):
    def test_send_status_writes_last_status_even_without_device(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            target = Path(tmpdir) / ".last_status.json"
            with mock.patch.object(dgen1_status, "LAST_STATUS_PATH", target), mock.patch.object(
                dgen1_status, "pick_device", return_value=None
            ):
                ok = dgen1_status.send_status("done", "Task complete", "All checks green")
                self.assertFalse(ok)
                self.assertTrue(target.exists())
                payload = json.loads(target.read_text(encoding="utf-8"))
                self.assertEqual(payload["state"], "done")
                self.assertEqual(payload["title"], "Task complete")
                self.assertEqual(payload["subtitle"], "All checks green")
                self.assertIsInstance(payload["updated_at"], float)

    def test_write_oserror_does_not_break_adb_broadcast(self):
        with mock.patch.object(
            dgen1_status, "LAST_STATUS_PATH", Path("/nonexistent_root_dir_xyz/file.json")
        ), mock.patch.object(dgen1_status, "pick_device", return_value="dG1408294YZL"), mock.patch.object(
            dgen1_status.subprocess, "run"
        ) as mock_run:
            ok = dgen1_status.send_status("working", "Title", "Sub")
            self.assertTrue(ok)
            mock_run.assert_called_once()


if __name__ == "__main__":
    unittest.main()
