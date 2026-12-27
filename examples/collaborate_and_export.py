"""Example: Multi-turn collaboration with Google AI Studio Build Mode + ZIP export."""

from __future__ import annotations

from pathlib import Path

from aistudio_bridge.client import AistudioBridgeClient


def main() -> None:
    client = AistudioBridgeClient("http://127.0.0.1:8790")
    queued = client.queue_new_session(
        "Build a clean SaaS pricing calculator with monthly/annual toggle.",
        model="neon",
        alias="pricing-demo",
        export_zip=True,
    )
    job_id = queued["job"]["job_id"]

    def handle_prompt(pending: dict, _job: dict) -> dict:
        print(f"[AI Studio asked ({pending.get('kind')})] {pending.get('message')}")
        options = pending.get("options") or []
        if options:
            return {"option_label": options[0]["label"]}
        return {"reply": "Use a dark slate theme and three tiers: Starter, Pro, Enterprise."}

    final = client.collaborate(job_id, on_prompt=handle_prompt, poll_interval=1.5, timeout=300.0)
    print("Final status:", final["status"])
    if final.get("status") == "completed" and final.get("session_id"):
        out_zip = client.download_zip(final["session_id"], Path("exported-app.zip"))
        print("Downloaded ZIP:", out_zip)


if __name__ == "__main__":
    main()
