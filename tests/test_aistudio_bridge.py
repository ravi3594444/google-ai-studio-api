"""Standalone stdlib unit & integration tests for google-ai-studio-api."""

from __future__ import annotations

import json
import tempfile
import time
import unittest
import urllib.error
import urllib.request
import zipfile
from pathlib import Path
from typing import Any

from aistudio_bridge.client import AistudioBridgeClient
from aistudio_bridge.driver_client import FakeBrowserDriver
from aistudio_bridge.server import AistudioBridgeServer
from aistudio_bridge.zip_utils import (
    ZipSecurityError,
    pack_directory_to_zip,
    safe_extract_zip,
    sha256_file,
    validate_zip_file,
)


class GoogleAIStudioApiTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.data_dir = self.root / "bridge-data"
        self.driver = FakeBrowserDriver(ticks_per_turn=2)
        self.token = "test-bridge-token-001"
        self.server = AistudioBridgeServer(
            host="127.0.0.1",
            port=0,
            data_dir=self.data_dir,
            driver=self.driver,
            token=self.token,
            poll_interval_sec=0.02,
            min_settle_sec=0.02,
            idle_quiescence_sec=0.02,
            job_timeout_sec=10.0,
        )
        self.server.start()
        self.client = AistudioBridgeClient(base_url=self.server.base_url, token=self.token, timeout=10.0)

    def tearDown(self) -> None:
        self.server.stop()
        self._tmp.cleanup()

    def _raw_http(
        self,
        method: str,
        path: str,
        body: bytes | None = None,
        headers: dict[str, str] | None = None,
    ) -> tuple[int, dict[str, str], bytes]:
        req = urllib.request.Request(
            f"{self.server.base_url}{path}",
            data=body,
            headers=headers or {},
            method=method,
        )
        try:
            with urllib.request.urlopen(req, timeout=10.0) as resp:
                return resp.status, dict(resp.headers.items()), resp.read()
        except urllib.error.HTTPError as exc:
            data = exc.read()
            exc.close()
            return exc.code, dict(exc.headers.items()), data

    def test_zip_utils_pack_skip_secrets_zip_slip_and_extract(self) -> None:
        src = self.root / "sample-proj"
        (src / "src").mkdir(parents=True)
        (src / "node_modules" / "pkg").mkdir(parents=True)
        (src / ".git").mkdir(parents=True)
        (src / "src" / "index.ts").write_text("export const ok = true;\n", encoding="utf-8")
        (src / ".env.example").write_text("KEY=placeholder\n", encoding="utf-8")
        (src / ".env").write_text("SECRET=must_skip\n", encoding="utf-8")
        (src / ".dev.vars").write_text("LOCAL=must_skip\n", encoding="utf-8")
        (src / "node_modules" / "pkg" / "index.js").write_text("skip\n", encoding="utf-8")
        (src / ".git" / "config").write_text("skip\n", encoding="utf-8")

        out_zip = self.root / "packed.zip"
        meta = pack_directory_to_zip(src, out_zip)
        self.assertEqual(meta["files"], [".env.example", "src/index.ts"])
        self.assertEqual(meta["sha256"], sha256_file(out_zip))

        dest = self.root / "extracted"
        ext_meta = safe_extract_zip(out_zip, dest)
        self.assertEqual(ext_meta["extracted_count"], 2)

        evil_zip = self.root / "evil.zip"
        with zipfile.ZipFile(evil_zip, "w") as zf:
            zf.writestr("../escape.txt", "boom")
        with self.assertRaises(ZipSecurityError):
            validate_zip_file(evil_zip)

    def test_auth_and_csrf_origin_protection(self) -> None:
        code, _, raw = self._raw_http("GET", "/health")
        self.assertEqual(code, 200)
        self.assertTrue(json.loads(raw.decode("utf-8"))["ok"])

        code, _, _ = self._raw_http("GET", "/v1/sessions")
        self.assertEqual(code, 401)

        code, _, _ = self._raw_http(
            "GET",
            "/v1/sessions",
            headers={"Authorization": f"Bearer {self.token}", "Origin": "https://evil.example"},
        )
        self.assertEqual(code, 403)

    def test_queue_new_normal_import_export_and_sse(self) -> None:
        q = self.client.queue_new_session("Build pricing app", model="neon", alias="pricing", export_zip=True)
        done = self.client.wait_for_job(q["job"]["job_id"], poll_interval=0.02, timeout=5.0)
        self.assertEqual(done["status"], "completed")

        code, headers, raw = self._raw_http(
            "GET",
            f"/v1/jobs/{done['job_id']}/events?timeout_sec=5",
            headers={"Authorization": f"Bearer {self.token}"},
        )
        self.assertEqual(code, 200)
        self.assertIn("text/event-stream", headers.get("Content-Type", ""))
        self.assertIn("event: completed", raw.decode("utf-8"))

        proj = self.root / "imp"
        proj.mkdir()
        (proj / "App.tsx").write_text("export default () => null;\n", encoding="utf-8")
        q_imp = self.client.import_zip(source_dir=str(proj), prompt="Add header", export_zip=True)
        done_imp = self.client.wait_for_job(q_imp["job"]["job_id"], poll_interval=0.02, timeout=5.0)
        self.assertEqual(done_imp["status"], "completed")

    def test_inject_queue_interrupt_and_idle_followup(self) -> None:
        self.driver.ticks_per_turn = 6
        self.server.orchestrator.poll_interval_sec = 0.03
        q = self.client.queue_new_session("Build dashboard")
        job_id = q["job"]["job_id"]
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            if self.client.get_job(job_id)["job"].get("app_url"):
                break
            time.sleep(0.01)

        self.client.inject_message(job_id=job_id, message="Add export button", delivery="queue")
        self.client.inject_message(job_id=job_id, message="Switch to dark theme", delivery="interrupt")
        done = self.client.wait_for_job(job_id, poll_interval=0.02, timeout=6.0)
        self.assertEqual(done["status"], "completed")
        self.assertTrue(any(name == "stop_generation" for name, _ in self.driver.calls))

        inj_idle = self.client.inject_message(session_id=done["session_id"], message="Add shortcuts", wait=True, timeout_sec=5.0)
        self.assertTrue(inj_idle["created_followup_job"])
        self.assertEqual(inj_idle["job"]["status"], "completed")

    def test_prompt_collaboration_auto_approve_and_api_key_guard(self) -> None:
        url1 = "https://aistudio.google.com/apps/p-1"
        self.driver.queue_simulated_prompt(
            url1,
            {
                "detected": True,
                "prompt_id": "prm_q1",
                "kind": "clarifying_question",
                "message": "Theme?",
                "options": [{"index": 0, "label": "Dark", "kind": "choice_chip"}],
                "requires_reply": True,
            },
        )
        q1 = self.client.queue_job(mode="normal_session", app_url=url1, prompt="Build UI", on_prompt="pause")
        done1 = self.client.collaborate(
            q1["job"]["job_id"],
            on_prompt=lambda p, _j: {"option_label": p["options"][0]["label"]},
            poll_interval=0.02,
            timeout=5.0,
        )
        self.assertEqual(done1["status"], "completed")

        url2 = "https://aistudio.google.com/apps/p-2"
        self.driver.queue_simulated_prompt(
            url2,
            {
                "detected": True,
                "prompt_id": "prm_auto_1",
                "kind": "confirmation_dialog",
                "message": "Proceed?",
                "options": [{"index": 0, "label": "Approve and build", "kind": "dialog_button"}],
                "requires_reply": False,
            },
        )
        q2 = self.client.queue_job(mode="normal_session", app_url=url2, prompt="Build app", on_prompt="auto_approve")
        self.assertEqual(self.client.wait_for_job(q2["job"]["job_id"], poll_interval=0.02, timeout=5.0)["status"], "completed")

        url3 = "https://aistudio.google.com/apps/p-3"
        self.driver.queue_simulated_prompt(
            url3,
            {
                "detected": True,
                "prompt_id": "prm_api_1",
                "kind": "api_key_prompt",
                "message": "Enter API key",
                "options": [{"index": 0, "label": "Confirm", "kind": "dialog_button"}],
                "requires_reply": True,
            },
        )
        q3 = self.client.queue_job(mode="normal_session", app_url=url3, prompt="Add AI", on_prompt="auto_approve")
        self.assertEqual(
            self.client.wait_for_job(q3["job"]["job_id"], poll_interval=0.02, timeout=5.0, stop_on_input=True)["status"],
            "awaiting_input",
        )

    def test_custom_actions_scripts_mcp_and_fail_closed_auth(self) -> None:
        self.driver.set_auth_wall("needs_human_auth")
        q_auth = self.client.queue_new_session("Behind auth")
        self.assertEqual(self.client.wait_for_job(q_auth["job"]["job_id"], poll_interval=0.02, timeout=5.0)["status"], "awaiting_human")
        self.driver.set_auth_wall("ok")
        self.client.resume_job(q_auth["job"]["job_id"])
        done = self.client.wait_for_job(q_auth["job"]["job_id"], poll_interval=0.02, timeout=5.0)
        self.assertEqual(done["status"], "completed")

        act = self.client.run_actions(done["session_id"], [{"action": "inspect", "save_as": "dom"}])
        self.assertTrue(act["ok"])

        self.client.save_script(
            "pb",
            "playbook",
            {
                "steps": [
                    {"action": "queue_new", "prompt": "PB {{name}}"},
                    {"action": "wait_job", "job_id": "{{steps.0.job_id}}", "timeout_sec": 5},
                ]
            },
        )
        self.assertTrue(self.client.run_script("pb", args={"name": "demo"})["ok"])

        self.client.save_script(
            "py-ok",
            "python",
            "import json, os\nfrom aistudio_bridge.client import AistudioBridgeClient\nc=AistudioBridgeClient(os.environ['AISTUDIO_BRIDGE_URL'], os.environ['AISTUDIO_BRIDGE_TOKEN'])\nprint(json.dumps(c.health()))\n",
        )
        self.assertTrue(self.client.run_script("py-ok")["ok"])

        body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}).encode("utf-8")
        code, _, raw = self._raw_http(
            "POST",
            "/mcp",
            body=body,
            headers={"Authorization": f"Bearer {self.token}", "Content-Type": "application/json"},
        )
        self.assertEqual(code, 200)
        names = {t["name"] for t in json.loads(raw.decode("utf-8"))["result"]["tools"]}
        self.assertIn("aistudio_respond_prompt", names)
        self.assertIn("aistudio_run_script", names)


if __name__ == "__main__":
    unittest.main()
