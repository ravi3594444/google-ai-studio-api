# google-ai-studio-api

Local **HTTP REST + SSE + Streamable HTTP MCP** API and Playwright CDP bridge for **Google AI Studio Build Mode** (`https://aistudio.google.com/apps`).

Designed so AI coding agents can:
- Queue work into a **new app session** (with model selection such as `neon`) or an **existing/normal session** (or active Chrome tab)
- **Import code via ZIP** or local folder (with Zip Slip, symlink, size, and secret-file exclusion guards) and **export resulting project ZIPs**
- Watch **live progress**, activity steps, files, console errors, screenshots, and **SSE event streams**
- **Inject follow-up or interrupting messages** (`queue`, `immediate`, `interrupt`)
- **Collaborate when Google AI Studio asks questions or shows prompts**: automatically detects clarifying questions, confirmation dialogs, choice chips, error-fix prompts, and API-key prompts — pauses cleanly in `awaiting_input` (or safely auto-approves non-destructive confirmation/fix dialogs with `on_prompt="auto_approve"`, never auto-approving API-key/billing prompts)
- **Run agent-written custom scripts** (`playbook` JSON workflows or bounded `python` SDK scripts) and allowlisted declarative browser actions (`POST /v1/sessions/:id/actions`)

## Architecture

- **Python 3.13 stdlib-only** API server, SQLite WAL state store, orchestrator, script engine, ZIP security helpers, SDK, and CLI (`aistudio_bridge/`)
- **Node.js `playwright-core` CDP driver** (`aistudio_bridge/driver/pw_driver.mjs`) connecting to your signed-in Chrome window over loopback `--remote-debugging-port`
- **Fail-closed safety:** Never extracts cookies/storage, never uses stealth hacks, and never attempts to solve or bypass Google sign-in or CAPTCHA/bot verification walls (`NEEDS_HUMAN_AUTH` / `BLOCKED_VERIFICATION`).

## Use From Another Project / Agent Harness

This repo is the single source of truth. Consumers (e.g. a software-factory agent harness) should **not** vendor the code — either:

```powershell
# A) Clone next to your project (consumers look for ~/google-ai-studio-api or $env:AISTUDIO_API_HOME)
git clone https://github.com/ravi3594444/google-ai-studio-api $env:USERPROFILE\google-ai-studio-api

# B) Or pip-install the client/server package (stdlib-only, no deps)
py -3 -m pip install git+https://github.com/ravi3594444/google-ai-studio-api
```

Agents only need the HTTP API (`http://127.0.0.1:8790`) or `aistudio_bridge.client.AistudioBridgeClient`.

## Quick Start (Windows PowerShell 5.1)

```powershell
# 1. Install Playwright driver dependency (uses your installed Chrome)
Set-Location aistudio_bridge\driver
npm install
Set-Location ..\..

# 2. Option A (Recommended — zero re-login): Use your already signed-in Chrome (Chrome 144+)
#    Open chrome://inspect/#remote-debugging in Chrome and turn ON
#    "Allow remote debugging for this browser instance", then click Allow when prompted.
#
#    Option B: Launch a dedicated CDP Chrome profile
.\scripts\start-chrome-cdp.ps1

# 3. Start the API server (defaults to --cdp-url auto, loopback 127.0.0.1:8790)
.\scripts\start-bridge.ps1

# 4. Run a live check against your open AI Studio tab
py -3 scripts\live_check.py --url http://127.0.0.1:8790
```

## REST API Endpoints

All `/v1/*` and `/mcp` routes require `Authorization: Bearer <token>` (auto-created at `~/.aistudio-bridge/token` or supplied via `AISTUDIO_BRIDGE_TOKEN`). Non-loopback `Origin` headers are rejected with `403`. `/health` is public.

| Method | Path | Purpose |
| :--- | :--- | :--- |
| `GET` | `/health` | Server health and session/job counts |
| `GET` | `/v1/browser/status` | Chrome CDP status, open tabs, auth state |
| `POST` | `/v1/browser/inspect` | Live DOM selector match report |
| `GET/POST` | `/v1/sessions` | List or register sessions |
| `GET` | `/v1/sessions/:id/progress` | Live phase, messages, activity, files, `pending_prompt` |
| `GET` | `/v1/sessions/:id/pending-prompt` | Current clarifying question / dialog / chips |
| `GET` | `/v1/sessions/:id/events` | SSE live event stream |
| `GET` | `/v1/sessions/:id/screenshot` | Viewport PNG screenshot |
| `POST` | `/v1/sessions/:id/messages` | Inject `queue` / `immediate` / `interrupt` message |
| `POST` | `/v1/sessions/:id/respond` | Answer AI Studio question or click dialog option |
| `POST` | `/v1/sessions/:id/actions` | Run allowlisted declarative browser actions |
| `POST` | `/v1/sessions/:id/stop` | Stop current generation |
| `POST` | `/v1/sessions/:id/import-zip` | Import ZIP (JSON or raw `application/zip`) |
| `POST` | `/v1/sessions/:id/export-zip` | Export project ZIP (optional safe extraction) |
| `GET` | `/v1/sessions/:id/download-zip` | Download last exported ZIP |
| `POST` | `/v1/uploads/zip` | Upload and validate a ZIP archive |
| `GET/POST` | `/v1/jobs` | List or queue jobs (`new_session`, `normal_session`, `import_zip`; `on_prompt`: `pause` / `auto_approve` / `ignore`) |
| `GET` | `/v1/jobs/:id` | Job detail, progress, `pending_prompt`, result |
| `GET` | `/v1/jobs/:id/events` | SSE stream (`?stop_on_prompt=true` optional) |
| `POST` | `/v1/jobs/:id/inject` | Inject message into a running job |
| `POST` | `/v1/jobs/:id/respond` | Answer job's `awaiting_input` prompt and resume |
| `POST` | `/v1/jobs/:id/cancel` | Cancel job |
| `POST` | `/v1/jobs/:id/resume` | Resume job paused in `awaiting_human` |
| `GET/POST` | `/v1/scripts` | List or save custom `playbook` / `python` scripts |
| `GET/DELETE` | `/v1/scripts/:name` | Read or delete a saved custom script |
| `POST` | `/v1/scripts/:name/run` | Execute a saved custom script |
| `POST` | `/mcp` | Streamable HTTP JSON-RPC 2.0 MCP server |

## MCP Tools (`POST /mcp`)

`aistudio_browser_status`, `aistudio_inspect_dom`, `aistudio_list_sessions`, `aistudio_queue_work`, `aistudio_import_zip`, `aistudio_export_zip`, `aistudio_get_progress`, `aistudio_get_pending_prompt`, `aistudio_respond_prompt`, `aistudio_inject_message`, `aistudio_stop_generation`, `aistudio_run_actions`, `aistudio_save_script`, `aistudio_list_scripts`, `aistudio_run_script`, `aistudio_list_jobs`, `aistudio_get_job`, `aistudio_resume_job`.

## Handling AI Studio Questions & Prompts

```python
from aistudio_bridge.client import AistudioBridgeClient

client = AistudioBridgeClient("http://127.0.0.1:8790")
queued = client.queue_new_session("Build a habit tracker", model="neon", export_zip=True)

def answer_prompt(pending, job):
    # Click an option chip/dialog button when present, otherwise reply in chat
    if pending.get("options"):
        return {"option_label": pending["options"][0]["label"]}
    return {"reply": "Use a clean dark-mode layout with localStorage persistence."}

final_job = client.collaborate(queued["job"]["job_id"], on_prompt=answer_prompt)
print(final_job["status"], final_job.get("result"))
```

## Custom Selectors Override

If Google updates the AI Studio Build Mode DOM, run `POST /v1/browser/inspect` and save selector overrides to `~/.aistudio-bridge/selectors.override.json`.

## Testing

```powershell
# Python stdlib tests with warnings as errors
python -W error -m unittest discover -s tests -p "test_*.py" -v

# Real Chrome Playwright fixture test
node aistudio_bridge/driver/test_driver_fixture.mjs
```

## License

MIT
