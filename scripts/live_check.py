"""Live connectivity & collaboration check for google-ai-studio-api."""

from __future__ import annotations

import argparse
import datetime as dt
import json
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from aistudio_bridge.client import AistudioBridgeClient, BridgeClientError  # noqa: E402


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Verify live Google AI Studio Build Mode bridge connectivity.")
    parser.add_argument("--url", default="http://127.0.0.1:8790")
    parser.add_argument("--token", default=None)
    parser.add_argument("--out-dir", default=str(Path.home() / ".aistudio-bridge" / "live-check"))
    parser.add_argument("--run-live-collab", action="store_true", help="Queue a tiny live build, collaborate on prompts, and test custom scripts")
    args = parser.parse_args(argv)

    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    client = AistudioBridgeClient(base_url=args.url, token=args.token, timeout=30.0)

    report: dict[str, object] = {
        "timestamp_utc": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "bridge_url": args.url,
    }

    health = client.health()
    report["health"] = health
    print(f"[live-check] health ok={health.get('ok')}")

    status = client.browser_status()
    report["browser_status"] = status
    auth_state = status.get("auth_state", "unknown")
    print(f"[live-check] browser connected={status.get('connected')} auth_state={auth_state} tabs={len(status.get('tabs', []))}")

    try:
        dom = client.inspect_dom()
        report["inspect_dom"] = dom
        dom_auth = dom.get("auth_state", auth_state)
        print(f"[live-check] inspect_dom url={dom.get('url')} auth_state={dom_auth} matched={list((dom.get('matched_selectors') or {}).keys())}")
        if dom_auth != "ok":
            auth_state = dom_auth
    except BridgeClientError as exc:
        report["inspect_dom_error"] = {"status": exc.status, "message": str(exc), "payload": exc.payload}
        if isinstance(exc.payload, dict) and exc.payload.get("auth_state"):
            auth_state = str(exc.payload["auth_state"])

    if auth_state != "ok":
        report["result"] = f"FAIL_CLOSED_{auth_state.upper()}"
        report["action_required"] = "Sign in or complete verification manually in the visible Chrome window, then re-run scripts/live_check.py."
        report_path = out_dir / "live-check-report.json"
        report_path.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8", newline="\n")
        print(f"[live-check] HALTED fail-closed ({auth_state}). Report saved to {report_path}")
        return 2

    if args.run_live_collab:
        queued = client.queue_new_session(
            "Build a minimal single-page counter app with dark mode toggle and reset button.",
            model="neon",
            alias="live-check-counter",
            export_zip=False,
        )
        job_id = queued["job"]["job_id"]
        print(f"[live-check] queued live job={job_id}")

        def _answer(pending: dict, _job: dict) -> dict:
            print(f"[live-check] AI Studio prompt detected kind={pending.get('kind')} message={str(pending.get('message', ''))[:120]}")
            if pending.get("options"):
                chosen = pending["options"][0]["label"]
                print(f"[live-check] clicking option={chosen}")
                return {"option_label": chosen}
            return {"reply": "Proceed with the simplest React implementation and dark mode enabled by default."}

        final = client.collaborate(job_id, on_prompt=_answer, poll_interval=2.0, timeout=180.0, max_turns=5)
        report["live_job"] = final
        ses_id = final.get("session_id")
        if ses_id:
            shot = client.screenshot(ses_id, out_dir / "live-session.png")
            report["screenshot"] = str(shot)
            actions_res = client.run_actions(ses_id, [{"action": "inspect", "save_as": "dom_after"}])
            report["actions_result"] = actions_res
            client.save_script(
                "live-health-sdk",
                "python",
                "import json, os\nfrom aistudio_bridge.client import AistudioBridgeClient\nc = AistudioBridgeClient(os.environ['AISTUDIO_BRIDGE_URL'], os.environ['AISTUDIO_BRIDGE_TOKEN'])\nprint(json.dumps(c.health()))\n",
                description="Live SDK verification script",
            )
            report["script_result"] = client.run_script("live-health-sdk")

    report["result"] = "PASS"
    report_path = out_dir / "live-check-report.json"
    report_path.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8", newline="\n")
    print(f"[live-check] PASS. Report saved to {report_path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
