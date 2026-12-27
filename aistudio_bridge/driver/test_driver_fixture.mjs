import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import fs from "node:fs";
import http from "node:http";
import os from "node:os";
import path from "node:path";
import readline from "node:readline";
import { fileURLToPath } from "node:url";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const CHROME_PATH = "C:\\Program Files\\Google\\Chrome\\Application\\chrome.exe";
const SELECTORS_PATH = path.resolve(__dirname, "..", "selectors.json");

function createTinyZipBuffer() {
  // Minimal valid empty-ish ZIP with a single stored file "hello.txt" = "hi"
  const name = Buffer.from("hello.txt", "utf8");
  const data = Buffer.from("hi", "utf8");
  const crc = 0xd87f7e0c; // CRC32("hi")
  const localHeader = Buffer.alloc(30 + name.length);
  localHeader.writeUInt32LE(0x04034b50, 0);
  localHeader.writeUInt16LE(20, 4);
  localHeader.writeUInt16LE(0, 6);
  localHeader.writeUInt16LE(0, 8);
  localHeader.writeUInt16LE(0, 10);
  localHeader.writeUInt16LE(0, 12);
  localHeader.writeUInt32LE(crc, 14);
  localHeader.writeUInt32LE(data.length, 18);
  localHeader.writeUInt32LE(data.length, 22);
  localHeader.writeUInt16LE(name.length, 26);
  localHeader.writeUInt16LE(0, 28);
  name.copy(localHeader, 30);

  const centralHeader = Buffer.alloc(46 + name.length);
  centralHeader.writeUInt32LE(0x02014b50, 0);
  centralHeader.writeUInt16LE(20, 4);
  centralHeader.writeUInt16LE(20, 6);
  centralHeader.writeUInt16LE(0, 8);
  centralHeader.writeUInt16LE(0, 10);
  centralHeader.writeUInt16LE(0, 12);
  centralHeader.writeUInt16LE(0, 14);
  centralHeader.writeUInt32LE(crc, 16);
  centralHeader.writeUInt32LE(data.length, 20);
  centralHeader.writeUInt32LE(data.length, 24);
  centralHeader.writeUInt16LE(name.length, 28);
  centralHeader.writeUInt16LE(0, 30);
  centralHeader.writeUInt16LE(0, 32);
  centralHeader.writeUInt16LE(0, 34);
  centralHeader.writeUInt16LE(0, 36);
  centralHeader.writeUInt32LE(0, 38);
  centralHeader.writeUInt32LE(0, 42);
  name.copy(centralHeader, 46);

  const offset = localHeader.length + data.length;
  const eocd = Buffer.alloc(22);
  eocd.writeUInt32LE(0x06054b50, 0);
  eocd.writeUInt16LE(0, 4);
  eocd.writeUInt16LE(0, 6);
  eocd.writeUInt16LE(1, 8);
  eocd.writeUInt16LE(1, 10);
  eocd.writeUInt32LE(centralHeader.length, 12);
  eocd.writeUInt32LE(offset, 16);
  eocd.writeUInt16LE(0, 20);

  return Buffer.concat([localHeader, data, centralHeader, eocd]);
}

const TINY_ZIP = createTinyZipBuffer();

const FIXTURE_HTML = `<!doctype html>
<html>
<head><title>AI Studio Build Mode Fixture</title></head>
<body>
  <select aria-label="model selector" data-testid="model-selector">
    <option>Gemini Flash</option>
    <option>Gemini Neon</option>
  </select>
  <input type="file" accept=".zip" id="zip-input" />
  <div id="upload-status"></div>
  <textarea data-testid="prompt-input" placeholder="Describe the app to build"></textarea>
  <button data-testid="send-button" type="button">Build</button>
  <button data-testid="stop-button" type="button" style="display:none">Stop</button>
  <button data-testid="download-app" type="button">Download app</button>
  <div data-testid="generating-indicator" style="display:none">Generating...</div>
  <div data-testid="chat-messages"></div>
  <div id="activities"></div>
  <div id="files">
    <div data-testid="file-tree-item">package.json</div>
    <div data-testid="file-tree-item">src/App.tsx</div>
  </div>
  <div id="code-view" style="display:none">
    <pre data-testid="code-editor"><code>export default function App() { return "hello"; }</code></pre>
  </div>
  <button role="tab" data-testid="code-tab" type="button">Code</button>
  <button role="tab" data-testid="preview-tab" type="button">Preview</button>
  <div role="dialog" data-testid="prompt-dialog" style="display:none">
    <p>Before I build, please approve this implementation plan?</p>
    <button type="button" data-action="approve">Approve and build</button>
    <button type="button" data-action="cancel">Cancel</button>
  </div>
  <div id="chips" style="display:none">
    <button type="button" data-testid="quick-reply">Use Dark Mode</button>
  </div>
  <iframe data-testid="preview-iframe" title="App Preview" src="about:blank"></iframe>
  <script>
    const input = document.querySelector("[data-testid='prompt-input']");
    const sendBtn = document.querySelector("[data-testid='send-button']");
    const stopBtn = document.querySelector("[data-testid='stop-button']");
    const genEl = document.querySelector("[data-testid='generating-indicator']");
    const chatEl = document.querySelector("[data-testid='chat-messages']");
    const actEl = document.querySelector("#activities");
    const dlBtn = document.querySelector("[data-testid='download-app']");
    const zipInput = document.querySelector("#zip-input");
    const promptDialog = document.querySelector("[data-testid='prompt-dialog']");
    const chipsDiv = document.querySelector("#chips");
    const codeView = document.querySelector("#code-view");
    let timer = null;

    document.querySelector("[data-testid='code-tab']").addEventListener("click", () => {
      codeView.style.display = "block";
    });
    document.querySelector("[data-testid='preview-tab']").addEventListener("click", () => {
      codeView.style.display = "none";
    });
    promptDialog.querySelector("[data-action='approve']").addEventListener("click", () => {
      promptDialog.style.display = "none";
      chipsDiv.style.display = "none";
      const asst = document.createElement("div");
      asst.setAttribute("data-testid", "assistant-message");
      asst.textContent = "Approved and built plan!";
      chatEl.appendChild(asst);
    });

    zipInput.addEventListener("change", () => {
      const names = Array.from(zipInput.files || []).map((f) => f.name).join(", ");
      document.querySelector("#upload-status").textContent = "uploaded:" + names;
      const item = document.createElement("div");
      item.setAttribute("data-testid", "activity-item");
      item.textContent = "Uploaded " + names;
      actEl.appendChild(item);
    });

    sendBtn.addEventListener("click", () => {
      const text = input.value.trim();
      if (!text) return;
      input.value = "";
      if (!location.pathname.includes("/apps/fixture-uuid-001")) {
        history.pushState({}, "", "/apps/fixture-uuid-001");
      }
      const userDiv = document.createElement("div");
      userDiv.setAttribute("data-testid", "user-message");
      userDiv.textContent = text;
      chatEl.appendChild(userDiv);

      if (text.includes("ask-me")) {
        stopBtn.style.display = "none";
        genEl.style.display = "none";
        promptDialog.style.display = "block";
        chipsDiv.style.display = "block";
        const asst = document.createElement("div");
        asst.setAttribute("data-testid", "assistant-message");
        asst.textContent = "Which style should I use before I build?";
        chatEl.appendChild(asst);
        return;
      }

      stopBtn.style.display = "inline-block";
      genEl.style.display = "block";
      const act = document.createElement("div");
      act.setAttribute("data-testid", "activity-item");
      act.textContent = "Thinking on: " + text;
      actEl.appendChild(act);

      console.error("fixture-console-err-check");
      clearTimeout(timer);
      timer = setTimeout(() => {
        stopBtn.style.display = "none";
        genEl.style.display = "none";
        const asst = document.createElement("div");
        asst.setAttribute("data-testid", "assistant-message");
        asst.textContent = "Built: " + text;
        chatEl.appendChild(asst);
      }, 1500);
    });

    stopBtn.addEventListener("click", () => {
      clearTimeout(timer);
      stopBtn.style.display = "none";
      genEl.style.display = "none";
      const act = document.createElement("div");
      act.setAttribute("data-testid", "activity-item");
      act.textContent = "Stopped by user";
      actEl.appendChild(act);
    });

    dlBtn.addEventListener("click", () => {
      const a = document.createElement("a");
      a.href = "/export.zip";
      a.download = "fixture-app.zip";
      document.body.appendChild(a);
      a.click();
      a.remove();
    });
  </script>
</body>
</html>`;

async function waitForJson(url, timeoutMs = 10000) {
  const deadline = Date.now() + timeoutMs;
  while (Date.now() < deadline) {
    try {
      const res = await fetch(url);
      if (res.ok) {
        return await res.json();
      }
    } catch {
      // retry
    }
    await new Promise((r) => setTimeout(r, 150));
  }
  throw new Error(`Timed out waiting for ${url}`);
}

async function getFreePort() {
  return new Promise((resolve, reject) => {
    const s = http.createServer();
    s.listen(0, "127.0.0.1", () => {
      const addr = s.address();
      s.close(() => resolve(addr.port));
    });
    s.on("error", reject);
  });
}

class DriverRpc {
  constructor() {
    this.proc = spawn(process.execPath, [path.join(__dirname, "pw_driver.mjs")], {
      stdio: ["pipe", "pipe", "pipe"],
    });
    this.pending = new Map();
    this.nextId = 1;
    const rl = readline.createInterface({ input: this.proc.stdout });
    rl.on("line", (line) => {
      const msg = JSON.parse(line);
      const entry = this.pending.get(msg.id);
      if (entry) {
        this.pending.delete(msg.id);
        entry.resolve(msg);
      }
    });
  }
  call(method, params = {}) {
    const id = String(this.nextId++);
    return new Promise((resolve, reject) => {
      this.pending.set(id, { resolve, reject });
      this.proc.stdin.write(`${JSON.stringify({ id, method, params })}\n`);
    });
  }
  async close() {
    await this.call("close").catch(() => {});
    this.proc.kill();
  }
}

async function main() {
  assert.ok(fs.existsSync(CHROME_PATH), `Chrome not found at ${CHROME_PATH}`);
  const selectors = JSON.parse(fs.readFileSync(SELECTORS_PATH, "utf8"));
  const tempRoot = fs.mkdtempSync(path.join(os.tmpdir(), "aistudio-fixture-"));
  const profileDir = path.join(tempRoot, "chrome-profile");
  const cdpPort = await getFreePort();

  const server = http.createServer((req, res) => {
    if (req.url === "/export.zip") {
      res.writeHead(200, { "Content-Type": "application/zip", "Content-Disposition": 'attachment; filename="fixture-app.zip"' });
      res.end(TINY_ZIP);
      return;
    }
    if (req.url === "/auth-wall") {
      res.writeHead(200, { "Content-Type": "text/html" });
      res.end("<html><body><h1>Sign in to continue</h1><input type='password' /></body></html>");
      return;
    }
    if (req.url === "/captcha-wall") {
      res.writeHead(200, { "Content-Type": "text/html" });
      res.end("<html><body><h1>Verify you are human</h1></body></html>");
      return;
    }
    res.writeHead(200, { "Content-Type": "text/html" });
    res.end(FIXTURE_HTML);
  });

  await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));
  const fixturePort = server.address().port;
  const fixtureBase = `http://127.0.0.1:${fixturePort}`;

  const chrome = spawn(CHROME_PATH, [
    `--remote-debugging-port=${cdpPort}`,
    `--user-data-dir=${profileDir}`,
    "--headless=new",
    "--no-first-run",
    "--no-default-browser-check",
    "about:blank",
  ], { stdio: "ignore" });

  const rpc = new DriverRpc();
  try {
    await waitForJson(`http://127.0.0.1:${cdpPort}/json/version`);

    const init = await rpc.call("init", {
      mode: "cdp",
      cdp_url: `http://127.0.0.1:${cdpPort}`,
      selectors,
    });
    assert.equal(init.ok, true);
    console.log("[fixture] PASS init");

    const status = await rpc.call("browser_status");
    assert.equal(status.ok, true);
    assert.equal(status.result.connected, true);
    console.log("[fixture] PASS browser_status");

    const t0 = Date.now();
    const opened = await rpc.call("open_new_session", {
      base_url: `${fixtureBase}/apps`,
      prompt: "Build a dashboard",
      model: "Neon",
    });
    assert.equal(opened.ok, true, JSON.stringify(opened));
    assert.equal(opened.result.app_id, "fixture-uuid-001");
    assert.match(opened.result.model, /Neon/i);
    const appUrl = opened.result.app_url;
    console.log(`[fixture] PASS open_new_session + model=Neon (${Date.now() - t0}ms)`);

    const t1 = Date.now();
    const inspected = await rpc.call("inspect_dom", { app_url: appUrl });
    assert.equal(inspected.ok, true);
    assert.ok(inspected.result.matched_selectors.prompt_input);
    console.log(`[fixture] PASS inspect_dom (${Date.now() - t1}ms)`);

    const prog1 = await rpc.call("get_progress", { app_url: appUrl, include_files: true });
    assert.equal(prog1.ok, true);
    assert.equal(prog1.result.is_generating, true, JSON.stringify(prog1.result));
    assert.ok(prog1.result.files.length >= 2);
    console.log("[fixture] PASS get_progress (generating)");

    const stopped = await rpc.call("stop_generation", { app_url: appUrl });
    assert.equal(stopped.ok, true);
    assert.equal(stopped.result.stopped, true);
    console.log("[fixture] PASS stop_generation");

    const sent = await rpc.call("send_message", { app_url: appUrl, message: "Add dark mode", delivery: "queue" });
    assert.equal(sent.ok, true);
    await new Promise((r) => setTimeout(r, 1750));
    const prog2 = await rpc.call("get_progress", { app_url: appUrl, include_files: true });
    assert.equal(prog2.result.is_generating, false);
    assert.match(prog2.result.last_assistant_message, /Add dark mode/);
    console.log("[fixture] PASS send_message + idle completion");

    const sampleZip = path.join(tempRoot, "input.zip");
    fs.writeFileSync(sampleZip, TINY_ZIP);
    const imported = await rpc.call("import_zip", {
      zip_path: sampleZip,
      extracted_dir: tempRoot,
      app_url: appUrl,
      strategy: "auto",
      prompt: "",
    });
    assert.equal(imported.ok, true);
    assert.equal(imported.result.strategy_used, "native_zip");
    console.log("[fixture] PASS import_zip (native_zip)");

    const exportedPath = path.join(tempRoot, "exported.zip");
    const exported = await rpc.call("export_zip", { app_url: appUrl, output_path: exportedPath });
    assert.equal(exported.ok, true);
    assert.ok(fs.statSync(exportedPath).size === TINY_ZIP.length);
    console.log("[fixture] PASS export_zip");

    const shotPath = path.join(tempRoot, "shot.png");
    const shot = await rpc.call("screenshot", { app_url: appUrl, output_path: shotPath });
    assert.equal(shot.ok, true);
    assert.ok(fs.statSync(shotPath).size > 100);
    console.log("[fixture] PASS screenshot");

    const authWall = await rpc.call("attach_session", { app_url: `${fixtureBase}/auth-wall` });
    assert.equal(authWall.ok, false);
    assert.equal(authWall.error_code, "NEEDS_HUMAN_AUTH");
    console.log("[fixture] PASS fail-closed NEEDS_HUMAN_AUTH");

    const captchaWall = await rpc.call("attach_session", { app_url: `${fixtureBase}/captcha-wall` });
    assert.equal(captchaWall.ok, false);
    assert.equal(captchaWall.error_code, "BLOCKED_VERIFICATION");
    console.log("[fixture] PASS fail-closed BLOCKED_VERIFICATION");

    // Interactive prompt detection + respond_to_prompt + custom actions
    await rpc.call("send_message", { app_url: appUrl, message: "ask-me about theme", delivery: "queue" });
    const progPrompt = await rpc.call("get_progress", { app_url: appUrl, include_files: true });
    assert.equal(progPrompt.ok, true);
    assert.equal(progPrompt.result.phase, "awaiting_input");
    assert.equal(progPrompt.result.pending_prompt?.detected, true);
    assert.ok(progPrompt.result.pending_prompt?.options?.some((o) => o.label.includes("Approve and build")));
    console.log("[fixture] PASS detectPendingPrompt (dialog + chips)");

    const respPrompt = await rpc.call("respond_to_prompt", {
      app_url: appUrl,
      option_label: "Approve and build",
    });
    assert.equal(respPrompt.ok, true);
    assert.match(respPrompt.result.clicked_option, /Approve and build/);
    const progAfterResp = await rpc.call("get_progress", { app_url: appUrl, include_files: false });
    assert.equal(progAfterResp.result.pending_prompt, null);
    assert.match(progAfterResp.result.last_assistant_message, /Approved and built/);
    console.log("[fixture] PASS respond_to_prompt");

    const actionRes = await rpc.call("run_actions", {
      app_url: appUrl,
      screenshot_dir: tempRoot,
      actions: [
        { action: "switch_tab", tab: "code" },
        { action: "extract_text", selector: "[data-testid='code-editor']", save_as: "code_text" },
        { action: "read_file", filename: "App.tsx", save_as: "app_file" },
        { action: "screenshot", name: "custom-shot" },
      ],
    });
    assert.equal(actionRes.ok, true, JSON.stringify(actionRes));
    assert.match(actionRes.result.extracted.code_text, /function App/);
    assert.equal(actionRes.result.screenshots.length, 1);
    console.log("[fixture] PASS run_actions (switch_tab, extract_text, read_file, screenshot)");

    // Test Chrome 144+ DevToolsActivePort auto-connect + tab privacy isolation + stale error.
    const dtpInfo = await waitForJson(`http://127.0.0.1:${cdpPort}/json/version`);
    const wsPath = new URL(dtpInfo.webSocketDebuggerUrl).pathname;
    const liveDtpFile = path.join(tempRoot, "DevToolsActivePort");
    fs.writeFileSync(liveDtpFile, `${cdpPort}\n${wsPath}\n`, "utf8");

    const rpcAuto = new DriverRpc();
    try {
      await rpcAuto.call("init", {
        mode: "cdp",
        cdp_url: "auto",
        devtools_active_port_path: liveDtpFile,
        selectors,
      });
      const autoStatus = await rpcAuto.call("browser_status");
      assert.equal(autoStatus.ok, true, JSON.stringify(autoStatus));
      assert.equal(autoStatus.result.connected, true);
      assert.ok(autoStatus.result.other_tabs_count >= 1, `Expected about:blank counted in other_tabs_count, got ${JSON.stringify(autoStatus.result)}`);
      assert.ok(autoStatus.result.tabs.every((t) => !String(t.url).startsWith("data:")));
      console.log("[fixture] PASS auto-connect via DevToolsActivePort + tab privacy isolation");
    } finally {
      await rpcAuto.close();
    }

    const staleDtpFile = path.join(tempRoot, "StaleDevToolsActivePort");
    fs.writeFileSync(staleDtpFile, `1\n/devtools/browser/stale\n`, "utf8");
    const rpcStale = new DriverRpc();
    try {
      await rpcStale.call("init", {
        mode: "cdp",
        cdp_url: "auto",
        devtools_active_port_path: staleDtpFile,
        selectors,
      });
      // Only test stale fallback directly when port 9222 is not open on the host.
      const port9222Res = await fetch("http://127.0.0.1:9222/json/version").then(() => true).catch(() => false);
      if (!port9222Res) {
        const staleRes = await rpcStale.call("browser_status");
        assert.equal(staleRes.ok, false);
        assert.equal(staleRes.error_code, "CHROME_DEBUGGING_NOT_ENABLED");
        console.log("[fixture] PASS stale DevToolsActivePort error");
      } else {
        console.log("[fixture] SKIP stale DevToolsActivePort error (host port 9222 is open)");
      }
    } finally {
      await rpcStale.close();
    }

    console.log("[fixture] ALL CHECKS PASSED");
  } finally {
    await rpc.close();
    chrome.kill();
    server.close();
    for (let i = 0; i < 6; i += 1) {
      try {
        fs.rmSync(tempRoot, { recursive: true, force: true });
        break;
      } catch {
        await new Promise((r) => setTimeout(r, 250));
      }
    }
  }
}

main().catch((err) => {
  console.error("[fixture] FAIL:", err);
  process.exit(1);
});
