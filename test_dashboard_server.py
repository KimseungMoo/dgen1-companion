import json
import os
import tempfile
import threading
import time
import unittest
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import dashboard_server as ds


class ParserTests(unittest.TestCase):
    def test_normalize_agent_state(self):
        self.assertEqual(ds.normalize_agent_state("blocked"), "needs_input")
        self.assertEqual(ds.normalize_agent_state("waiting"), "needs_input")
        self.assertEqual(ds.normalize_agent_state("working"), "working")
        self.assertEqual(ds.normalize_agent_state("done"), "done")
        self.assertEqual(ds.normalize_agent_state("failed"), "error")

    def test_parse_orca_status_online(self):
        out = json.dumps({"ok": True, "result": {"runtime": {"state": "running", "reachable": True}}})
        res = ds.parse_orca_status(0, out, "")
        self.assertTrue(res["online"])
        self.assertEqual(res["runtimeState"], "running")

    def test_parse_bot_catalog_excludes_remote_v20(self):
        out = json.dumps({
            "ok": True,
            "result": {
                "bots": [
                    {"id": "1", "name": "업무비서", "specialty": "업무", "paused": False},
                    {"id": "2", "name": "onj", "specialty": "원격", "server": {"on": "onj-macbook-pro"}},
                ]
            },
        })
        res = ds.parse_bot_catalog(0, out, "")
        self.assertIn("업무비서", res["localBots"])
        self.assertNotIn("onj", res["localBots"])
        self.assertIn("onj", res["remoteBots"])

    def test_parse_agent_read_extracts_voice_and_tools(self):
        out = json.dumps({
            "ok": True,
            "result": {
                "state": "done",
                "kind": "chat",
                "agent": "antigravity",
                "entries": [
                    {"kind": "message", "role": "user", "text": "테스트 돌려줘"},
                    {"kind": "tool", "name": "run_command", "state": "completed"},
                    {
                        "kind": "message",
                        "role": "assistant",
                        "text": "테스트 통과했습니다.\n<!-- voice: 테스트가 모두 통과했습니다. -->",
                    },
                ],
            },
        })
        res = ds.parse_agent_read(0, out, "")
        self.assertTrue(res["ok"])
        self.assertEqual(res["lastPrompt"], "테스트 돌려줘")
        self.assertEqual(res["voiceSummary"], "테스트가 모두 통과했습니다.")
        self.assertNotIn("<!-- voice:", res["lastAssistantBody"])
        self.assertEqual(res["recentTools"][0]["label"], "명령 실행")


class SuggestionTests(unittest.TestCase):
    def test_numbered_options_extraction(self):
        msg = "다음 단계를 골라주세요.\n1. 의도 문서 저장\n2. 상세 스펙 설계\n3. 1 + 2 같이 진행"
        chips, needs_llm = ds.extract_rule_suggestions(msg, state="done", category="session")
        self.assertEqual(len(chips), 3)
        self.assertEqual(chips[0]["text"], "1번으로 진행해줘")
        self.assertEqual(chips[2]["text"], "3번으로 진행해줘")
        self.assertFalse(needs_llm)

    def test_recommended_bundle_extraction(self):
        msg = "1. 방식\n- A (권장): 하이브리드\n- B: 규칙만\n2. 전송\n- A (권장): 1.5초 취소\n- B: 즉시"
        chips, _ = ds.extract_rule_suggestions(msg, state="done", category="session")
        self.assertEqual(chips[0]["text"], "권장안으로 진행")

    def test_working_state_skips_llm(self):
        chips, needs_llm = ds.extract_rule_suggestions("진행 중", state="working", category="session")
        self.assertFalse(needs_llm)
        self.assertGreaterEqual(len(chips), 2)

    def test_freeform_bot_requests_llm_and_caches(self):
        calls = []

        def fake_runner(cmd, timeout=5.0, cwd=None):
            calls.append(cmd)
            return 0, '["바로 등록해줘", "내일 아침에 다시 알려줘", "보류할게"]', "", None

        engine = ds.SuggestionEngine(agy_bin="/fake/agy", cmd_runner=fake_runner)
        try:
            h, status, _ = engine.request_async("sess-1", "오늘 오후 3시에 회의가 잡혀 있습니다.", category="bot")
            self.assertEqual(status, "pending")
            for _ in range(30):
                st, items = engine.get_cached(h)
                if st == "ready":
                    break
                time.sleep(0.05)
            self.assertEqual(st, "ready")
            self.assertEqual(len(items), 3)
            self.assertEqual(items[0]["text"], "바로 등록해줘")
            # Cache hit avoids duplicate invocation
            h2, st2, items2 = engine.request_async("sess-1", "오늘 오후 3시에 회의가 잡혀 있습니다.", category="bot")
            self.assertEqual(h, h2)
            self.assertEqual(st2, "ready")
            self.assertEqual(len(calls), 1)
        finally:
            engine.shutdown()


class CollectorAndServerTests(unittest.TestCase):
    def _make_fake_runner(self):
        sent_cmds = []

        def runner(args, timeout=5.0, cwd=None):
            sent_cmds.append(list(args))
            joined = " ".join(args)
            if "status --json" in joined:
                return 0, json.dumps({"ok": True, "result": {"runtime": {"state": "running", "reachable": True}}}), "", None
            if "bot list --json" in joined:
                return 0, json.dumps({
                    "ok": True,
                    "result": {
                        "bots": [
                            {"id": "b1", "name": "업무비서", "specialty": "업무", "paused": False},
                            {"id": "b2", "name": "dGEN1", "specialty": None, "paused": False},
                        ]
                    },
                }), "", None
            if "bot chats --bot 업무비서" in joined:
                return 0, json.dumps({
                    "ok": True,
                    "result": {
                        "bot": "업무비서",
                        "chats": [
                            {
                                "id": "bot-eommu-sleeping",
                                "title": "Home",
                                "lastActivityAt": 1999999996000,
                                "lastAsked": "아침 브리핑",
                                "lastSaid": "오늘 일정 요약입니다.",
                                "closed": False,
                            },
                            {
                                "id": "bot-eommu-closed",
                                "title": "Old",
                                "lastActivityAt": 1999999995000,
                                "lastAsked": "옛날",
                                "lastSaid": "닫힘",
                                "closed": True,
                            },
                        ],
                    },
                }), "", None
            if "agent list --json" in joined:
                return 0, json.dumps({
                    "ok": True,
                    "result": {
                        "agents": [
                            {
                                "orcaSessionId": "sess-wait-1",
                                "kind": "chat",
                                "agent": "antigravity",
                                "state": "waiting",
                                "worktreeId": "r1::/repo/a",
                                "workspace": "main",
                                "repo": "repo-a",
                                "title": "API 설계 확인",
                                "lastAssistantMessage": "1. A안\n2. B안",
                                "updatedAt": 2000000000000,
                            },
                            {
                                "orcaSessionId": "sess-work-1",
                                "kind": "chat",
                                "agent": "antigravity",
                                "state": "working",
                                "worktreeId": "r2::/repo/b",
                                "workspace": "main",
                                "repo": "repo-b",
                                "title": "빌드 수정",
                                "lastAssistantMessage": "",
                                "updatedAt": 1999999999000,
                            },
                            {
                                "orcaSessionId": "bot-eommu-1",
                                "kind": "chat",
                                "agent": "antigravity",
                                "state": "done",
                                "worktreeId": "folder:eommu",
                                "workspace": "업무비서",
                                "repo": "",
                                "title": "업무비서",
                                "lastAssistantMessage": "오늘 브리핑 완료했습니다.",
                                "updatedAt": 1999999998000,
                            },
                            {
                                "orcaSessionId": "bot-dgen1-hidden",
                                "kind": "chat",
                                "agent": "antigravity",
                                "state": "done",
                                "worktreeId": "folder:dgen1",
                                "workspace": "dGEN1",
                                "repo": "",
                                "title": "dGEN1",
                                "lastAssistantMessage": "hidden",
                                "updatedAt": 1999999997000,
                            },
                        ]
                    },
                }), "", None
            if "worktree ps" in joined:
                return 0, json.dumps({
                    "ok": True,
                    "result": {
                        "worktrees": [
                            {
                                "worktreeId": "r1::/repo/a",
                                "repo": "repo-a",
                                "displayName": "main",
                                "branch": "refs/heads/feat/v2",
                                "path": "/repo/a",
                                "unread": True,
                                "agents": [{"orcaSessionId": "sess-wait-1", "prompt": "설계해줘"}],
                            },
                            {
                                "worktreeId": "folder:eommu",
                                "repo": "Bots",
                                "displayName": "업무비서",
                                "unread": True,
                                "agents": [{"orcaSessionId": "bot-eommu-1", "prompt": "오늘 할 일"}],
                            },
                        ]
                    },
                }), "", None
            if "agent read " in joined:
                return 0, json.dumps({
                    "ok": True,
                    "result": {
                        "state": "waiting",
                        "kind": "chat",
                        "agent": "antigravity",
                        "entries": [
                            {"kind": "message", "role": "user", "text": "설계해줘"},
                            {"kind": "message", "role": "assistant", "text": "선택해 주세요.\n1. 빠른 구현\n2. 상세 설계"},
                        ],
                    },
                }), "", None
            if "agent send " in joined:
                return 0, json.dumps({"ok": True, "result": {"accepted": True}}), "", None
            if "agent show " in joined:
                return 0, json.dumps({"ok": True, "result": {"terminalHandle": "term_abc"}}), "", None
            if "orchestration send" in joined:
                return 0, json.dumps({"ok": True, "result": {"id": "msg_1"}}), "", None
            return 0, "{}", "", None

        return runner, sent_cmds

    def test_http_endpoints_end_to_end(self):
        runner, sent_cmds = self._make_fake_runner()
        with tempfile.TemporaryDirectory() as td:
            status_path = Path(td) / ".last_status.json"
            collector = ds.StateCollector(
                orca_bin="/fake/orca",
                last_status_path=status_path,
                cache_ttl=0.0,
                cmd_runner=runner,
            )
            executor = ds.ActionExecutor(
                last_status_path=status_path,
                cmd_runner=runner,
                orca_bin="/fake/orca",
            )
            suggester = ds.SuggestionEngine(agy_bin="", cmd_runner=runner)
            server = ds.create_server("127.0.0.1", 0, collector, executor, suggester)
            port = server.server_address[1]
            t = threading.Thread(target=server.serve_forever, daemon=True)
            t.start()
            try:
                # 1. Overview separates sessions and bots, hides dGEN1, computes amber LED
                with urlopen(f"http://127.0.0.1:{port}/api/overview") as resp:
                    ov = json.loads(resp.read().decode("utf-8"))
                self.assertTrue(ov["orca"]["online"])
                self.assertEqual(len(ov["sessions"]), 2)
                self.assertEqual(ov["sessions"][0]["id"], "sess-wait-1")
                self.assertEqual(ov["sessions"][0]["state"], "needs_input")
                self.assertEqual(len(ov["bots"]), 2)
                bot_ids = [b["id"] for b in ov["bots"]]
                self.assertIn("bot-eommu-1", bot_ids)
                self.assertIn("bot-eommu-sleeping", bot_ids)
                self.assertNotIn("bot-eommu-closed", bot_ids)
                self.assertEqual(ov["bots"][0]["source"], "업무비서")
                self.assertEqual(ov["hardware"]["state"], "blocked")
                self.assertEqual(ov["topPriorityId"], "sess-wait-1")

                # 2. Item detail extracts numbered suggestions immediately
                with urlopen(f"http://127.0.0.1:{port}/api/item/sess-wait-1") as resp:
                    detail = json.loads(resp.read().decode("utf-8"))
                self.assertTrue(detail["ok"])
                self.assertEqual(detail["suggestions"][0]["text"], "1번으로 진행해줘")

                # 3. Reply sends via orca agent send and deduplicates clientRequestId
                body = json.dumps({
                    "sessionId": "sess-wait-1",
                    "kind": "chat",
                    "text": "1번으로 진행해줘",
                    "clientRequestId": "req-123",
                }).encode("utf-8")
                req1 = Request(
                    f"http://127.0.0.1:{port}/api/reply",
                    data=body,
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urlopen(req1) as resp:
                    r1 = json.loads(resp.read().decode("utf-8"))
                self.assertTrue(r1["ok"])
                self.assertFalse(r1.get("deduplicated", False))

                req2 = Request(
                    f"http://127.0.0.1:{port}/api/reply",
                    data=body,
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urlopen(req2) as resp:
                    r2 = json.loads(resp.read().decode("utf-8"))
                self.assertTrue(r2["ok"])
                self.assertTrue(r2["deduplicated"])
                agent_send_calls = [c for c in sent_cmds if len(c) >= 3 and c[1] == "agent" and c[2] == "send"]
                self.assertEqual(len(agent_send_calls), 1)

                # 4. Terminal session reply falls back to agent show -> orchestration send
                term_body = json.dumps({
                    "sessionId": "sess-term-1",
                    "kind": "terminal",
                    "text": "테스트 실행해줘",
                }).encode("utf-8")
                req_term = Request(
                    f"http://127.0.0.1:{port}/api/reply",
                    data=term_body,
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urlopen(req_term) as resp:
                    rt = json.loads(resp.read().decode("utf-8"))
                self.assertTrue(rt["ok"])
                self.assertEqual(rt["terminalHandle"], "term_abc")

                # 5. Invalid session id rejected with 400
                bad_body = json.dumps({"sessionId": "../bad", "text": "hi"}).encode("utf-8")
                req_bad = Request(
                    f"http://127.0.0.1:{port}/api/reply",
                    data=bad_body,
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with self.assertRaises(HTTPError) as ctx:
                    urlopen(req_bad)
                self.assertEqual(ctx.exception.code, 400)

                # 6. HTML page serves v2 UI
                with urlopen(f"http://127.0.0.1:{port}/") as resp:
                    html = resp.read().decode("utf-8")
                self.assertIn("추천 답변", html)
                self.assertIn("onRedKeyPress", html)

                # 7. Token auth protects GET /api/item/* as well as POST
                old_tok = os.environ.get("DGEN1_HUD_TOKEN")
                os.environ["DGEN1_HUD_TOKEN"] = "secret-token"
                try:
                    with self.assertRaises(HTTPError) as ctx_unauth:
                        urlopen(f"http://127.0.0.1:{port}/api/item/sess-wait-1")
                    self.assertEqual(ctx_unauth.exception.code, 401)
                    req_auth = Request(
                        f"http://127.0.0.1:{port}/api/item/sess-wait-1",
                        headers={"X-HUD-Token": "secret-token"},
                    )
                    with urlopen(req_auth) as resp:
                        self.assertEqual(resp.status, 200)
                finally:
                    if old_tok is None:
                        os.environ.pop("DGEN1_HUD_TOKEN", None)
                    else:
                        os.environ["DGEN1_HUD_TOKEN"] = old_tok
            finally:
                server.shutdown()
                server.server_close()
                suggester.shutdown()

    def test_hardware_unacked_needs_input_and_sync_key_changes(self):
        collector = ds.StateCollector(orca_bin="/fake/orca", cmd_runner=lambda *a, **k: (0, "{}", "", None))
        # Acknowledge at t=1000; older waiting item (t=900) is acked, newer waiting item (t=1100) still alerts
        collector._ack_until_ts = 1000.0
        sessions = [
            {
                "id": "old-wait",
                "state": "needs_input",
                "source": "repo-old",
                "title": "old",
                "preview": "old q",
                "worktreeId": "w1",
                "updatedAt": 900.0,
                "unread": True,
            },
            {
                "id": "new-wait",
                "state": "needs_input",
                "source": "repo-new",
                "title": "new",
                "preview": "new q",
                "worktreeId": "w2",
                "updatedAt": 1100.0,
                "unread": True,
            },
        ]
        hw, top_id = collector._compute_hardware_state(sessions, [])
        self.assertEqual(hw["state"], "blocked")
        self.assertEqual(hw["title"], "repo-new")
        self.assertEqual(top_id, "new-wait")

        # Working syncKey changes when preview changes for the same session
        w1 = [{
            "id": "w-1", "state": "working", "source": "repo-w", "title": "build",
            "preview": "step 1", "worktreeId": "w3", "updatedAt": 1200.0, "unread": False,
        }]
        hw1, _ = collector._compute_hardware_state(w1, [])
        w2 = [dict(w1[0], preview="step 2")]
        hw2, _ = collector._compute_hardware_state(w2, [])
        self.assertNotEqual(hw1["syncKey"], hw2["syncKey"])

        # Acknowledging LED suppresses current working set until resume_led or a different session set runs
        collector.acknowledge_led()
        hw_acked, _ = collector._compute_hardware_state(w2, [])
        self.assertEqual(hw_acked["ledMode"], "off")
        self.assertTrue(hw_acked["suppressed"])

        collector.resume_led()
        hw_resumed, _ = collector._compute_hardware_state(w2, [])
        self.assertEqual(hw_resumed["state"], "working")
        self.assertEqual(hw_resumed["ledMode"], "count")
        self.assertFalse(hw_resumed["suppressed"])

        collector.acknowledge_led()
        w3 = w2 + [{
            "id": "w-2", "state": "working", "source": "repo-w2", "title": "test",
            "preview": "running", "worktreeId": "w4", "updatedAt": 1250.0, "unread": False,
        }]
        hw_new, _ = collector._compute_hardware_state(w3, [])
        self.assertEqual(hw_new["state"], "working")
        self.assertEqual(hw_new["ledCount"], 2)


if __name__ == "__main__":
    unittest.main()
