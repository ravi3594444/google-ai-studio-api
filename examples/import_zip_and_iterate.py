"""Example: Import a local codebase folder into AI Studio Build Mode and iterate."""

from __future__ import annotations

import sys

from aistudio_bridge.client import AistudioBridgeClient


def main() -> None:
    if len(sys.argv) < 2:
        raise SystemExit("Usage: python examples/import_zip_and_iterate.py <path-to-folder>")
    source_dir = sys.argv[1]
    client = AistudioBridgeClient("http://127.0.0.1:8790")
    queued = client.import_zip(
        source_dir=source_dir,
        prompt="Refactor the navigation bar for mobile responsiveness.",
        export_zip=True,
    )
    final = client.wait_for_job(queued["job"]["job_id"], poll_interval=1.5, timeout=300.0)
    print("Status:", final["status"], "Session:", final.get("session_id"))


if __name__ == "__main__":
    main()
