import crypto from "node:crypto";
import fs from "node:fs";
import net from "node:net";
import os from "node:os";
import path from "node:path";
import readline from "node:readline";
import { chromium } from "playwright-core";

let config = {
  mode: "cdp",
  cdp_url: "auto",
  devtools_active_port_path: "",
  user_data_dir: "",
  chrome_path: "C:\\Program Files\\Google\\Chrome\\Application\\chrome.exe",
  headless: false,
  selectors: { base_url: "https://aistudio.google.com/apps", selectors: {} },
};

let browser = null;
let context = null;
let resolvedCdpEndpoint = null;
const consoleErrorBuffers = new WeakMap();
const attachedPages = new WeakSet();

function logDiag(msg) {
  process.stderr.write(`[pw_driver] ${msg}\n`);
}

function sendResponse(obj) {
  process.stdout.write(`${JSON.stringify(obj)}\n`);
}

function attachPageListeners(page) {
  if (attachedPages.has(page)) {
    return;
  }
  attachedPages.add(page);
  const errors = [];
  consoleErrorBuffers.set(page, errors);
  const pushErr = (entry) => {
    errors.push(entry);
    if (errors.length > 50) {
      errors.shift();
    }
  };
  page.on("console", (msg) => {
    if (msg.type() === "error") {
      pushErr({ type: "console.error", text: msg.text(), ts: new Date().toISOString() });
    }
  });
  page.on("pageerror", (err) => {
    pushErr({ type: "pageerror", text: String(err), ts: new Date().toISOString() });
  });
}

function getConsoleErrors(page) {
  return consoleErrorBuffers.get(page) ?? [];
}

function selectorList(name) {
  const map = config.selectors?.selectors ?? {};
  const list = map[name];
  return Array.isArray(list) ? list : [];
}

function isTcpPortOpen(host, port, timeoutMs = 400) {
  return new Promise((resolve) => {
    const socket = net.createConnection({ host, port });
    let done = false;
    const finish = (ok) => {
      if (done) return;
      done = true;
      socket.removeAllListeners();
      socket.destroy();
      resolve(ok);
    };
    socket.setTimeout(timeoutMs);
    socket.once("connect", () => finish(true));
    socket.once("timeout", () => finish(false));
    socket.once("error", () => finish(false));
  });
}

function defaultDevToolsActivePortPaths() {
  if (config.devtools_active_port_path) {
    return [config.devtools_active_port_path];
  }
  const home = os.homedir();
  if (process.platform === "win32") {
    const localAppData = process.env.LOCALAPPDATA || path.join(home, "AppData", "Local");
    return [
      path.join(localAppData, "Google", "Chrome", "User Data", "DevToolsActivePort"),
    ];
  }
  if (process.platform === "darwin") {
    return [
      path.join(home, "Library", "Application Support", "Google", "Chrome", "DevToolsActivePort"),
    ];
  }
  return [
    path.join(home, ".config", "google-chrome", "DevToolsActivePort"),
    path.join(home, ".config", "chromium", "DevToolsActivePort"),
  ];
}

async function resolveCdpEndpoint(cdpUrl) {
  const raw = String(cdpUrl || "auto").trim();
  if (raw && raw.toLowerCase() !== "auto") {
    return raw;
  }

  // Prefer explicit local CDP port 9222 if running (e.g. dedicated profile script).
  if (await isTcpPortOpen("127.0.0.1", 9222, 350)) {
    return "http://127.0.0.1:9222";
  }

  // Chrome 144+ official auto-connect via chrome://inspect/#remote-debugging DevToolsActivePort.
  for (const dtpPath of defaultDevToolsActivePortPaths()) {
    try {
      if (!fs.existsSync(dtpPath)) continue;
      const lines = fs.readFileSync(dtpPath, "utf8").split(/\r?\n/).map((l) => l.trim()).filter(Boolean);
      const port = Number(lines[0]);
      const wsPath = lines[1] || "/devtools/browser";
      if (!Number.isInteger(port) || port < 1 || port > 65535) continue;
      if (await isTcpPortOpen("127.0.0.1", port, 400)) {
        return `ws://127.0.0.1:${port}${wsPath.startsWith("/") ? wsPath : "/" + wsPath}`;
      }
    } catch {
      // Ignore unreadable candidates and continue.
    }
  }

  const err = new Error(
    "No active Chrome remote debugging port found. Open chrome://inspect/#remote-debugging in your signed-in Chrome and turn ON 'Allow remote debugging for this browser instance' (or run scripts/start-chrome-cdp.ps1)."
  );
  err.error_code = "CHROME_DEBUGGING_NOT_ENABLED";
  throw err;
}

function isManagedTabUrl(urlStr) {
  try {
    const parsed = new URL(urlStr);
    const host = (parsed.hostname || "").toLowerCase();
    if (host === "aistudio.google.com" || host.endsWith(".aistudio.google.com")) {
      return true;
    }
    if (host === "accounts.google.com") {
      const full = urlStr.toLowerCase();
      return full.includes("aistudio.google.com") || full.includes("ltmpl=aistudio");
    }
    if (host === "127.0.0.1" || host === "localhost") {
      return true;
    }
    return false;
  } catch {
    return false;
  }
}

async function ensureConnected() {
  if (context) {
    return context;
  }
  if (config.mode === "cdp") {
    resolvedCdpEndpoint = await resolveCdpEndpoint(config.cdp_url);
    browser = await chromium.connectOverCDP(resolvedCdpEndpoint, { timeout: 60000 });
    const contexts = browser.contexts();
    if (contexts.length > 0) {
      context = contexts[0];
    } else {
      context = await browser.newContext({ acceptDownloads: true });
    }
    for (const p of context.pages()) {
      if (isManagedTabUrl(p.url())) {
        attachPageListeners(p);
      }
    }
    context.on("page", (p) => {
      if (isManagedTabUrl(p.url())) {
        attachPageListeners(p);
      }
    });
    return context;
  }

  if (config.mode === "persistent") {
    context = await chromium.launchPersistentContext(config.user_data_dir, {
      executablePath: config.chrome_path || undefined,
      headless: Boolean(config.headless),
      acceptDownloads: true,
    });
    for (const p of context.pages()) {
      attachPageListeners(p);
    }
    context.on("page", (p) => attachPageListeners(p));
    return context;
  }

  throw new Error(`Unsupported driver mode: ${config.mode}`);
}

async function detectAuthOrVerificationWall(page) {
  const url = page.url() || "";
  const lowerUrl = url.toLowerCase();
  if (
    lowerUrl.includes("accounts.google.com") ||
    lowerUrl.includes("/signin") ||
    lowerUrl.includes("servicelogin") ||
    lowerUrl.includes("/auth-wall")
  ) {
    return "needs_human_auth";
  }
  if (
    lowerUrl.includes("/sorry/index") ||
    lowerUrl.includes("/challenge") ||
    lowerUrl.includes("/captcha-wall")
  ) {
    return "blocked_verification";
  }

  const checkResult = await page.evaluate(() => {
    const captchaFrame = document.querySelector(
      'iframe[src*="recaptcha"], iframe[src*="turnstile"], iframe[src*="hcaptcha"]'
    );
    if (captchaFrame) {
      return "blocked_verification";
    }
    const bodyText = (document.body?.innerText || "").toLowerCase();
    if (
      bodyText.includes("verify you are human") ||
      bodyText.includes("unusual traffic") ||
      bodyText.includes("complete the captcha") ||
      bodyText.includes("i'm not a robot")
    ) {
      return "blocked_verification";
    }
    const passwordInput = document.querySelector('input[type="password"]');
    if (passwordInput && (bodyText.includes("sign in") || bodyText.includes("google"))) {
      return "needs_human_auth";
    }
    if (
      bodyText.includes("sign in to continue") ||
      bodyText.includes("verify it's you")
    ) {
      return "needs_human_auth";
    }
    return "ok";
  }).catch(() => "ok");

  return checkResult;
}

function throwForAuthWall(authState, pageUrl) {
  if (authState === "needs_human_auth") {
    const err = new Error(`Google sign-in required on ${pageUrl}; sign in manually in Chrome and resume.`);
    err.error_code = "NEEDS_HUMAN_AUTH";
    err.auth_state = "needs_human_auth";
    throw err;
  }
  if (authState === "blocked_verification") {
    const err = new Error(`Verification/CAPTCHA wall detected on ${pageUrl}; complete manually in Chrome and resume.`);
    err.error_code = "BLOCKED_VERIFICATION";
    err.auth_state = "blocked_verification";
    throw err;
  }
}

async function findFirstVisible(page, selectors, timeoutMs = 4000) {
  const deadline = Date.now() + timeoutMs;
  do {
    for (const sel of selectors) {
      try {
        const loc = page.locator(sel).first();
        if ((await loc.count()) > 0 && (await loc.isVisible())) {
          return { selector: sel, locator: loc };
        }
      } catch {
        // Continue to next selector fallback.
      }
    }
    if (timeoutMs <= 0) {
      break;
    }
    await page.waitForTimeout(150);
  } while (Date.now() <= deadline);
  return null;
}

async function findFirstExisting(page, selectors) {
  for (const sel of selectors) {
    try {
      const loc = page.locator(sel).first();
      if ((await loc.count()) > 0) {
        return { selector: sel, locator: loc };
      }
    } catch {
      // Ignore invalid selector candidate.
    }
  }
  return null;
}

function extractAppId(url) {
  const pat = config.selectors?.app_url_pattern || "/apps/([A-Za-z0-9._-]+)";
  try {
    const re = new RegExp(pat);
    const m = re.exec(url);
    return m ? m[1] : null;
  } catch {
    return null;
  }
}

async function findOrOpenPage(appUrl, attachActiveTab = false) {
  const ctx = await ensureConnected();
  const pages = ctx.pages().filter((p) => !p.isClosed());
  const managedPages = pages.filter((p) => isManagedTabUrl(p.url()));

  if (appUrl) {
    const exact = managedPages.find((p) => p.url() === appUrl || p.url().startsWith(appUrl));
    if (exact) {
      attachPageListeners(exact);
      return exact;
    }
  }
  if (attachActiveTab && managedPages.length > 0) {
    const active = managedPages[managedPages.length - 1];
    attachPageListeners(active);
    return active;
  }
  if (appUrl) {
    const page = await ctx.newPage();
    attachPageListeners(page);
    await page.goto(appUrl, { waitUntil: "domcontentloaded", timeout: 30000 });
    return page;
  }
  if (managedPages.length > 0) {
    const page = managedPages[0];
    attachPageListeners(page);
    return page;
  }
  const page = await ctx.newPage();
  attachPageListeners(page);
  const fallbackBase = config.selectors?.base_url || "https://aistudio.google.com/apps";
  await page.goto(fallbackBase, { waitUntil: "domcontentloaded", timeout: 30000 });
  return page;
}

async function selectModelIfRequested(page, model) {
  if (!model) {
    return null;
  }
  const selFound = await findFirstVisible(page, selectorList("model_selector"), 2500);
  if (!selFound) {
    return null;
  }
  const tagName = await selFound.locator.evaluate((el) => el.tagName.toLowerCase()).catch(() => "");
  if (tagName === "select") {
    const options = await selFound.locator.locator("option").allTextContents();
    const target = options.find((opt) => opt.toLowerCase().includes(model.toLowerCase()));
    if (target) {
      await selFound.locator.selectOption({ label: target });
      return target;
    }
    return null;
  }
  await selFound.locator.click();
  await page.waitForTimeout(200);
  const templates = selectorList("model_option_template").map((tpl) => tpl.replaceAll("{model}", model));
  const optFound = await findFirstVisible(page, templates, 2500);
  if (optFound) {
    const chosen = (await optFound.locator.textContent())?.trim() || model;
    await optFound.locator.click();
    return chosen;
  }
  await page.keyboard.press("Escape").catch(() => {});
  return null;
}

async function fillAndSendPrompt(page, prompt, attachments = [], delivery = "queue") {
  if (delivery === "interrupt") {
    const stopFound = await findFirstVisible(page, selectorList("stop_button"), 1200);
    if (stopFound) {
      await stopFound.locator.click().catch(() => {});
      await page.waitForTimeout(300);
    }
  }

  if (Array.isArray(attachments) && attachments.length > 0) {
    const fileInput = await findFirstExisting(page, selectorList("file_input"));
    if (fileInput) {
      await fileInput.locator.setInputFiles(attachments);
      await page.waitForTimeout(250);
    }
  }

  const inputFound = await findFirstVisible(page, selectorList("prompt_input"), 6000);
  if (!inputFound) {
    throw new Error("Could not locate prompt input element on page.");
  }

  const isEditable = await inputFound.locator.evaluate(
    (el) => el.tagName.toLowerCase() === "div" && el.getAttribute("contenteditable") === "true"
  );
  if (isEditable) {
    await inputFound.locator.click();
    await inputFound.locator.fill(prompt);
  } else {
    await inputFound.locator.fill(prompt);
    await inputFound.locator.dispatchEvent("input");
    await inputFound.locator.dispatchEvent("change");
  }

  const sendFound = await findFirstVisible(page, selectorList("send_button"), 3000);
  if (sendFound) {
    await sendFound.locator.click();
  } else {
    await inputFound.locator.press("Control+Enter");
  }
  return { sent: true, input_selector: inputFound.selector, send_selector: sendFound?.selector ?? "Ctrl+Enter" };
}

function listFilesRecursive(rootDir) {
  const out = [];
  if (!rootDir || !fs.existsSync(rootDir)) {
    return out;
  }
  const walk = (dir) => {
    for (const entry of fs.readdirSync(dir, { withFileTypes: true })) {
      const full = path.join(dir, entry.name);
      if (entry.isDirectory()) {
        walk(full);
      } else if (entry.isFile()) {
        out.push(full);
      }
    }
  };
  walk(rootDir);
  return out.sort();
}

function isAllowedActionOrigin(urlStr) {
  try {
    const parsed = new URL(urlStr);
    const host = (parsed.hostname || "").toLowerCase();
    return (
      host === "aistudio.google.com" ||
      host.endsWith(".aistudio.google.com") ||
      host === "127.0.0.1" ||
      host === "localhost"
    );
  } catch {
    return false;
  }
}

async function detectPendingPrompt(page, lastAssistantText, errors, isGenerating) {
  if (isGenerating) {
    return null;
  }
  const dialogSels = selectorList("prompt_dialog");
  const optionSels = selectorList("prompt_options");
  const raw = await page.evaluate(
    ({ dialogSelsArg, optionSelsArg }) => {
      const isVisible = (el) => {
        if (!el) return false;
        const style = window.getComputedStyle(el);
        if (style.display === "none" || style.visibility === "hidden" || Number(style.opacity) === 0) {
          return false;
        }
        const rect = el.getBoundingClientRect();
        return rect.width > 0 && rect.height > 0;
      };

      const excludedLabels = new Set(["build", "send", "stop", "cancel generation", "download app", "download zip", "download", "add files", "code", "preview"]);
      const actionKeywordRe = /\b(approve|proceed|continue|start building|apply|accept|auto-fix|fix with ai|fix error|confirm|allow|yes|no|skip|cancel|retry)\b/i;

      let dialogText = "";
      const options = [];
      const seenLabels = new Set();

      const pushOption = (label, kind) => {
        const cleaned = (label || "").replace(/\s+/g, " ").trim();
        if (!cleaned || cleaned.length > 100) return;
        const lower = cleaned.toLowerCase();
        if (seenLabels.has(lower)) return;
        seenLabels.add(lower);
        options.push({ index: options.length, label: cleaned, kind });
      };

      for (const sel of dialogSelsArg) {
        for (const el of document.querySelectorAll(sel)) {
          if (!isVisible(el)) continue;
          const text = (el.innerText || "").trim();
          if (text && text.length > dialogText.length) {
            dialogText = text.slice(0, 1200);
          }
          for (const btn of el.querySelectorAll("button, [role='button']")) {
            if (!isVisible(btn)) continue;
            const lbl = btn.innerText || btn.getAttribute("aria-label") || "";
            pushOption(lbl, "dialog_button");
          }
        }
      }

      for (const sel of optionSelsArg) {
        for (const el of document.querySelectorAll(sel)) {
          if (!isVisible(el)) continue;
          const lbl = el.innerText || el.getAttribute("aria-label") || "";
          if (excludedLabels.has(lbl.trim().toLowerCase())) continue;
          pushOption(lbl, "choice_chip");
        }
      }

      if (options.length === 0) {
        for (const btn of document.querySelectorAll("button")) {
          if (!isVisible(btn)) continue;
          const lbl = (btn.innerText || btn.getAttribute("aria-label") || "").trim();
          if (!lbl || excludedLabels.has(lbl.toLowerCase())) continue;
          if (actionKeywordRe.test(lbl)) {
            pushOption(lbl, "action_button");
          }
        }
      }

      return { dialogText, options: options.slice(0, 12) };
    },
    { dialogSelsArg: dialogSels, optionSelsArg: optionSels }
  ).catch(() => ({ dialogText: "", options: [] }));

  const textForCheck = `${raw.dialogText}\n${lastAssistantText || ""}`.trim();
  const hasApiKeySignal = /\b(api[\s_-]?key|secret key|gemini_api_key|enter your key|billing|payment method|environment variable)\b/i.test(textForCheck);
  const hasErrorFixSignal =
    (Array.isArray(errors) && errors.length > 0) &&
    raw.options.some((o) => /\b(auto-fix|fix with ai|fix error|fix)\b/i.test(o.label));
  const questionRe = /(?:before i (?:build|start|proceed)|would you like me to|which (?:option|approach|stack|style|one)|do you want me to|shall i proceed|please confirm|let me know (?:if|which|how)|clarif(?:y|ying) question|choose (?:an option|between)|select (?:one|an option))/i;
  const trimmedAssistant = (lastAssistantText || "").trim();
  const looksLikeQuestion =
    trimmedAssistant.endsWith("?") ||
    questionRe.test(trimmedAssistant) ||
    (/(?:^|\n)\s*1[.)]\s+.+(?:\n|\r\n)\s*2[.)]\s+/.test(trimmedAssistant) && trimmedAssistant.includes("?"));

  let kind = null;
  let message = "";
  if (hasApiKeySignal && (raw.dialogText || raw.options.length > 0 || looksLikeQuestion)) {
    kind = "api_key_prompt";
    message = raw.dialogText || trimmedAssistant;
  } else if (hasErrorFixSignal) {
    kind = "error_fix_prompt";
    message = String(errors[0] || raw.dialogText || trimmedAssistant);
  } else if (raw.dialogText && raw.options.some((o) => o.kind === "dialog_button")) {
    kind = "confirmation_dialog";
    message = raw.dialogText;
  } else if (raw.options.some((o) => o.kind === "choice_chip")) {
    kind = "choice_chips";
    message = trimmedAssistant || "Choose an option to continue";
  } else if (looksLikeQuestion) {
    kind = "clarifying_question";
    message = trimmedAssistant;
  }

  if (!kind) {
    return null;
  }

  const hashInput = `${kind}|${message.slice(0, 300)}|${raw.options.map((o) => o.label).join(",")}`;
  const promptId = `prm_${crypto.createHash("sha256").update(hashInput).digest("hex").slice(0, 12)}`;
  return {
    detected: true,
    prompt_id: promptId,
    kind,
    message: message.slice(0, 1500),
    options: raw.options,
    requires_reply: raw.options.length === 0 || kind === "clarifying_question" || kind === "api_key_prompt",
  };
}

async function clickPromptOption(page, optionLabel, optionIndex) {
  const dialogSels = selectorList("prompt_dialog");
  const optionSels = selectorList("prompt_options");
  const containers = [...dialogSels, ...optionSels, "button", "[role='button']"];

  const matches = await page.evaluate(
    ({ dialogSelsArg, optionSelsArg }) => {
      const isVisible = (el) => {
        if (!el) return false;
        const style = window.getComputedStyle(el);
        if (style.display === "none" || style.visibility === "hidden" || Number(style.opacity) === 0) return false;
        const rect = el.getBoundingClientRect();
        return rect.width > 0 && rect.height > 0;
      };
      const out = [];
      const pushEl = (el) => {
        if (!isVisible(el)) return;
        const label = (el.innerText || el.getAttribute("aria-label") || "").replace(/\s+/g, " ").trim();
        if (!label || out.some((x) => x.label.toLowerCase() === label.toLowerCase())) return;
        out.push({ label });
      };
      for (const sel of dialogSelsArg) {
        for (const d of document.querySelectorAll(sel)) {
          if (!isVisible(d)) continue;
          for (const b of d.querySelectorAll("button, [role='button']")) pushEl(b);
        }
      }
      for (const sel of optionSelsArg) {
        for (const c of document.querySelectorAll(sel)) pushEl(c);
      }
      return out;
    },
    { dialogSelsArg: dialogSels, optionSelsArg: optionSels }
  ).catch(() => []);

  let targetLabel = optionLabel || null;
  if (!targetLabel && typeof optionIndex === "number" && optionIndex >= 0 && optionIndex < matches.length) {
    targetLabel = matches[optionIndex].label;
  }
  if (!targetLabel) {
    throw new Error("Could not resolve prompt option to click.");
  }

  // Prefer clicking inside visible dialogs/options first, then fallback to page-level button text.
  for (const prefix of [...dialogSels, ...optionSels]) {
    const loc = page.locator(prefix).filter({ hasText: targetLabel }).first();
    if ((await loc.count().catch(() => 0)) > 0 && (await loc.isVisible().catch(() => false))) {
      const innerBtn = loc.locator("button, [role='button']").filter({ hasText: targetLabel }).first();
      if ((await innerBtn.count().catch(() => 0)) > 0 && (await innerBtn.isVisible().catch(() => false))) {
        await innerBtn.click();
        return targetLabel;
      }
      await loc.click();
      return targetLabel;
    }
  }
  const btnLoc = page.getByRole("button", { name: targetLabel, exact: false }).first();
  if ((await btnLoc.count().catch(() => 0)) > 0 && (await btnLoc.isVisible().catch(() => false))) {
    await btnLoc.click();
    return targetLabel;
  }
  const textLoc = page.getByText(targetLabel, { exact: false }).first();
  await textLoc.click({ timeout: 4000 });
  void containers;
  return targetLabel;
}

const handlers = {
  async init(params) {
    config = { ...config, ...params };
    return { initialized: true, mode: config.mode };
  },

  async browser_status() {
    const ctx = await ensureConnected();
    const pages = ctx.pages().filter((p) => !p.isClosed());
    const tabs = [];
    let otherTabsCount = 0;
    let authState = "ok";
    for (let i = 0; i < pages.length; i += 1) {
      const p = pages[i];
      const url = p.url();
      if (!isManagedTabUrl(url)) {
        otherTabsCount += 1;
        continue;
      }
      const title = await p.title().catch(() => "");
      const pageAuth = await detectAuthOrVerificationWall(p);
      if (pageAuth !== "ok" && authState === "ok") {
        authState = pageAuth;
      }
      tabs.push({ page_id: `tab_${i}`, url, title, auth_state: pageAuth });
    }
    return {
      connected: true,
      mode: config.mode,
      cdp_url: config.mode === "cdp" ? (resolvedCdpEndpoint || config.cdp_url) : null,
      auth_state: authState,
      tabs,
      other_tabs_count: otherTabsCount,
      active_tab: tabs.length > 0 ? tabs[tabs.length - 1] : null,
    };
  },

  async inspect_dom(params) {
    const page = await findOrOpenPage(params.app_url || null, !params.app_url);
    const authState = await detectAuthOrVerificationWall(page);
    const matched = {};
    const selMap = config.selectors?.selectors ?? {};
    for (const [name, list] of Object.entries(selMap)) {
      if (!Array.isArray(list)) {
        continue;
      }
      const found = await findFirstVisible(page, list, 0);
      if (found) {
        matched[name] = found.selector;
      }
    }
    const buttons = await page.evaluate(() =>
      Array.from(document.querySelectorAll("button"))
        .map((b) => (b.innerText || b.getAttribute("aria-label") || "").trim())
        .filter(Boolean)
        .slice(0, 40)
    );
    const fileInputs = await page.locator("input[type='file']").count();
    return {
      url: page.url(),
      title: await page.title().catch(() => ""),
      auth_state: authState,
      matched_selectors: matched,
      buttons,
      file_inputs: fileInputs,
    };
  },

  async open_new_session(params) {
    const ctx = await ensureConnected();
    const page = await ctx.newPage();
    attachPageListeners(page);
    const baseUrl = params.base_url || config.selectors?.base_url || "https://aistudio.google.com/apps";
    await page.goto(baseUrl, { waitUntil: "domcontentloaded", timeout: 30000 });
    await page.waitForTimeout(300);

    const authState = await detectAuthOrVerificationWall(page);
    throwForAuthWall(authState, page.url());

    const startUrl = page.url();
    const chosenModel = await selectModelIfRequested(page, params.model || null);
    await fillAndSendPrompt(page, params.prompt || "", [], "queue");

    const waitDeadline = Date.now() + 8000;
    while (Date.now() < waitDeadline) {
      if (extractAppId(page.url()) || page.url() !== startUrl) {
        break;
      }
      await page.waitForTimeout(200);
    }

    const postAuth = await detectAuthOrVerificationWall(page);
    throwForAuthWall(postAuth, page.url());

    const finalUrl = page.url();
    return {
      app_url: finalUrl,
      app_id: extractAppId(finalUrl),
      page_id: `tab_${ctx.pages().indexOf(page)}`,
      title: await page.title().catch(() => ""),
      model: chosenModel || params.model || null,
      platform: params.platform || "web",
      auth_state: "ok",
    };
  },

  async attach_session(params) {
    const page = await findOrOpenPage(params.app_url || null, Boolean(params.attach_active_tab));
    await page.waitForTimeout(150);
    const authState = await detectAuthOrVerificationWall(page);
    throwForAuthWall(authState, page.url());
    const url = page.url();
    const ctx = await ensureConnected();
    return {
      app_url: url,
      app_id: extractAppId(url),
      page_id: `tab_${ctx.pages().indexOf(page)}`,
      title: await page.title().catch(() => ""),
      auth_state: "ok",
    };
  },

  async import_zip(params) {
    const targetUrl = params.create_new || !params.app_url
      ? (config.selectors?.base_url || "https://aistudio.google.com/apps")
      : params.app_url;
    const page = await findOrOpenPage(targetUrl, false);
    if (page.url() !== targetUrl) {
      await page.goto(targetUrl, { waitUntil: "domcontentloaded", timeout: 30000 });
    }
    await page.waitForTimeout(250);

    const authState = await detectAuthOrVerificationWall(page);
    throwForAuthWall(authState, page.url());

    if (params.model) {
      await selectModelIfRequested(page, params.model);
    }

    const strategy = params.strategy || "auto";
    const zipPath = params.zip_path;
    const extractedFiles = listFilesRecursive(params.extracted_dir);
    let strategyUsed = "prompt_bundle";
    let filesUploaded = [];
    let promptSubmitted = false;

    const tryNativeFileInput = async (filesToUpload) => {
      const existingInput = await findFirstExisting(page, selectorList("file_input"));
      if (existingInput) {
        await existingInput.locator.setInputFiles(filesToUpload);
        await page.waitForTimeout(300);
        return true;
      }
      const trigger = await findFirstVisible(page, selectorList("attach_button"), 2000);
      if (trigger) {
        const fcPromise = page.waitForEvent("filechooser", { timeout: 2500 }).catch(() => null);
        await trigger.locator.click();
        const zipTrigger = await findFirstVisible(page, selectorList("import_zip_trigger"), 1200);
        if (zipTrigger) {
          await zipTrigger.locator.click().catch(() => {});
        }
        const fc = await fcPromise;
        if (fc) {
          await fc.setFiles(filesToUpload);
          await page.waitForTimeout(300);
          return true;
        }
        const afterInput = await findFirstExisting(page, selectorList("file_input"));
        if (afterInput) {
          await afterInput.locator.setInputFiles(filesToUpload);
          await page.waitForTimeout(300);
          return true;
        }
      }
      return false;
    };

    if ((strategy === "auto" || strategy === "native_zip") && zipPath && fs.existsSync(zipPath)) {
      const ok = await tryNativeFileInput([zipPath]);
      if (ok) {
        strategyUsed = "native_zip";
        filesUploaded = [path.basename(zipPath)];
      }
    }

    if (strategyUsed !== "native_zip" && (strategy === "auto" || strategy === "multi_file") && extractedFiles.length > 0) {
      const ok = await tryNativeFileInput(extractedFiles.slice(0, 100));
      if (ok) {
        strategyUsed = "multi_file";
        filesUploaded = extractedFiles.map((f) => path.relative(params.extracted_dir, f).replaceAll("\\", "/"));
      }
    }

    if (params.prompt) {
      await fillAndSendPrompt(page, params.prompt, [], "queue");
      promptSubmitted = true;
    }

    const finalUrl = page.url();
    const ctx = await ensureConnected();
    return {
      app_url: finalUrl,
      app_id: extractAppId(finalUrl),
      page_id: `tab_${ctx.pages().indexOf(page)}`,
      title: await page.title().catch(() => ""),
      strategy_used: strategyUsed,
      files_uploaded: filesUploaded,
      prompt_submitted: promptSubmitted,
      auth_state: "ok",
    };
  },

  async send_message(params) {
    const page = await findOrOpenPage(params.app_url, true);
    const authState = await detectAuthOrVerificationWall(page);
    throwForAuthWall(authState, page.url());
    const out = await fillAndSendPrompt(
      page,
      params.message || "",
      params.attachments || [],
      params.delivery || "queue"
    );
    return { ok: true, app_url: page.url(), ...out };
  },

  async stop_generation(params) {
    const page = await findOrOpenPage(params.app_url, true);
    const stopFound = await findFirstVisible(page, selectorList("stop_button"), 2000);
    if (stopFound) {
      await stopFound.locator.click();
      return { ok: true, stopped: true, selector: stopFound.selector };
    }
    return { ok: true, stopped: false };
  },

  async get_progress(params) {
    const page = await findOrOpenPage(params.app_url, true);
    const authState = await detectAuthOrVerificationWall(page);
    if (authState !== "ok") {
      return {
        app_url: page.url(),
        auth_state: authState,
        is_generating: false,
        composer_enabled: false,
        phase: "awaiting_human",
        messages: [],
        last_assistant_message: "",
        activity: [],
        errors: [],
        console_errors: getConsoleErrors(page),
        preview_ready: false,
        files: [],
      };
    }

    const stopFound = await findFirstVisible(page, selectorList("stop_button"), 120);
    const genFound = await findFirstVisible(page, selectorList("generating_indicator"), 120);
    const inputFound = await findFirstVisible(page, selectorList("prompt_input"), 200);
    const composerEnabled = inputFound
      ? await inputFound.locator.isEnabled().catch(() => true)
      : false;
    const isGenerating = Boolean(stopFound || genFound);

    const scrapeList = async (name) => {
      const sels = selectorList(name);
      for (const sel of sels) {
        const items = await page.locator(sel).allInnerTexts().catch(() => []);
        const cleaned = items.map((t) => t.trim()).filter(Boolean);
        if (cleaned.length > 0) {
          return cleaned;
        }
      }
      return [];
    };

    const assistantTexts = await scrapeList("assistant_message");
    const userTexts = await scrapeList("user_message");
    const activity = await scrapeList("activity_item");
    const errors = await scrapeList("error_banner");
    const files = params.include_files ? await scrapeList("file_tree_item") : [];
    const previewFound = await findFirstExisting(page, selectorList("preview_iframe"));

    const messages = [];
    for (const text of userTexts) {
      messages.push({ role: "user", text });
    }
    for (const text of assistantTexts) {
      messages.push({ role: "assistant", text });
    }

    const pendingPrompt = await detectPendingPrompt(
      page,
      assistantTexts.length > 0 ? assistantTexts[assistantTexts.length - 1] : "",
      errors,
      isGenerating
    );

    return {
      app_url: page.url(),
      auth_state: "ok",
      is_generating: isGenerating,
      composer_enabled: composerEnabled,
      phase: pendingPrompt ? "awaiting_input" : (isGenerating ? "generating" : "idle"),
      messages,
      last_assistant_message: assistantTexts.length > 0 ? assistantTexts[assistantTexts.length - 1] : "",
      activity,
      errors,
      console_errors: getConsoleErrors(page),
      preview_ready: Boolean(previewFound) && !isGenerating,
      files,
      pending_prompt: pendingPrompt,
    };
  },

  async export_zip(params) {
    const page = await findOrOpenPage(params.app_url, true);
    const authState = await detectAuthOrVerificationWall(page);
    throwForAuthWall(authState, page.url());

    const downloadPromise = page.waitForEvent("download", { timeout: 15000 });
    let btn = await findFirstVisible(page, selectorList("download_button"), 2500);
    if (!btn) {
      const overflow = await findFirstVisible(page, selectorList("overflow_menu"), 2000);
      if (overflow) {
        await overflow.locator.click();
        await page.waitForTimeout(200);
        btn = await findFirstVisible(page, selectorList("download_button"), 2500);
      }
    }
    if (!btn) {
      throw new Error("Could not locate Download/Export ZIP button on page.");
    }
    await btn.locator.click();
    const download = await downloadPromise;
    const outPath = params.output_path;
    fs.mkdirSync(path.dirname(outPath), { recursive: true });
    await download.saveAs(outPath);
    const stat = fs.statSync(outPath);
    return { ok: true, output_path: outPath, bytes: stat.size, suggested_filename: download.suggestedFilename() };
  },

  async screenshot(params) {
    const page = await findOrOpenPage(params.app_url, true);
    const outPath = params.output_path;
    fs.mkdirSync(path.dirname(outPath), { recursive: true });
    await page.screenshot({ path: outPath, fullPage: false });
    const stat = fs.statSync(outPath);
    return { ok: true, output_path: outPath, bytes: stat.size };
  },

  async respond_to_prompt(params) {
    const page = await findOrOpenPage(params.app_url, true);
    const authState = await detectAuthOrVerificationWall(page);
    throwForAuthWall(authState, page.url());

    let clickedOption = null;
    if (params.option_label || (typeof params.option_index === "number" && params.option_index >= 0)) {
      clickedOption = await clickPromptOption(page, params.option_label || null, params.option_index);
      await page.waitForTimeout(200);
    }

    let replySent = false;
    if (params.reply && String(params.reply).trim()) {
      await fillAndSendPrompt(page, String(params.reply), params.attachments || [], "queue");
      replySent = true;
    }

    if (!clickedOption && !replySent) {
      throw new Error("respond_to_prompt requires option_label, option_index, or reply.");
    }

    return { ok: true, app_url: page.url(), clicked_option: clickedOption, reply_sent: replySent, auth_state: "ok" };
  },

  async run_actions(params) {
    const page = await findOrOpenPage(params.app_url, true);
    if (!isAllowedActionOrigin(page.url())) {
      throw new Error(`Disallowed origin for custom actions: ${page.url()}`);
    }
    const authState = await detectAuthOrVerificationWall(page);
    throwForAuthWall(authState, page.url());

    const actions = Array.isArray(params.actions) ? params.actions.slice(0, 50) : [];
    const extracted = {};
    const screenshots = [];
    let stepsExecuted = 0;

    for (let i = 0; i < actions.length; i += 1) {
      const step = actions[i] || {};
      const act = String(step.action || "").trim();
      const saveAs = step.save_as || `step_${i}`;

      if (act === "click") {
        await page.locator(String(step.selector)).first().click({ timeout: 5000 });
      } else if (act === "click_text") {
        const text = String(step.text || "");
        if (step.role) {
          await page.getByRole(String(step.role), { name: text, exact: false }).first().click({ timeout: 5000 });
        } else {
          await page.getByText(text, { exact: false }).first().click({ timeout: 5000 });
        }
      } else if (act === "fill") {
        await page.locator(String(step.selector)).first().fill(String(step.text || ""), { timeout: 5000 });
      } else if (act === "press") {
        if (step.selector) {
          await page.locator(String(step.selector)).first().press(String(step.key));
        } else {
          await page.keyboard.press(String(step.key));
        }
      } else if (act === "select_option") {
        const opt = step.label !== undefined ? { label: String(step.label) } : { value: String(step.value || "") };
        await page.locator(String(step.selector)).first().selectOption(opt, { timeout: 5000 });
      } else if (act === "wait_for") {
        const waitMs = Math.max(100, Math.min(15000, Number(step.timeout_ms || 5000)));
        await page.locator(String(step.selector)).first().waitFor({
          state: step.state || "visible",
          timeout: waitMs,
        });
      } else if (act === "sleep") {
        const ms = Math.max(0, Math.min(10000, Number(step.ms || 250)));
        await page.waitForTimeout(ms);
      } else if (act === "extract_text") {
        const loc = page.locator(String(step.selector));
        if (step.all) {
          extracted[saveAs] = (await loc.allInnerTexts()).map((t) => t.trim());
        } else {
          extracted[saveAs] = ((await loc.first().innerText({ timeout: 5000 })) || "").trim();
        }
      } else if (act === "extract_attr") {
        extracted[saveAs] = await page.locator(String(step.selector)).first().getAttribute(String(step.attr), { timeout: 5000 });
      } else if (act === "switch_tab") {
        const tabKey = String(step.tab || "").toLowerCase() === "code" ? "code_tab" : "preview_tab";
        const found = await findFirstVisible(page, selectorList(tabKey), 3000);
        if (!found) {
          throw new Error(`Could not locate tab selector for '${tabKey}'`);
        }
        await found.locator.click();
        await page.waitForTimeout(200);
      } else if (act === "read_file") {
        const filename = String(step.filename || "");
        const codeTab = await findFirstVisible(page, selectorList("code_tab"), 1500);
        if (codeTab) {
          await codeTab.locator.click().catch(() => {});
          await page.waitForTimeout(150);
        }
        const treeItem = page.locator(selectorList("file_tree_item").join(", ")).filter({ hasText: filename }).first();
        if ((await treeItem.count().catch(() => 0)) > 0) {
          await treeItem.click().catch(() => {});
          await page.waitForTimeout(200);
        }
        const ed = await findFirstVisible(page, selectorList("code_editor"), 2000);
        extracted[saveAs] = ed ? ((await ed.locator.innerText().catch(() => "")) || "") : "";
      } else if (act === "screenshot") {
        const baseDir = params.screenshot_dir || os.tmpdir();
        const safeName = String(step.name || `action-${i}`).replace(/[^A-Za-z0-9._-]/g, "-");
        const outPath = path.join(baseDir, safeName.endsWith(".png") ? safeName : `${safeName}.png`);
        fs.mkdirSync(path.dirname(outPath), { recursive: true });
        await page.screenshot({ path: outPath, fullPage: false });
        screenshots.push(outPath);
      } else if (act === "inspect") {
        extracted[saveAs] = await handlers.inspect_dom({ app_url: page.url() });
      } else {
        throw new Error(`Unsupported action '${act}' at step ${i}`);
      }

      stepsExecuted += 1;
      const postAuth = await detectAuthOrVerificationWall(page);
      throwForAuthWall(postAuth, page.url());
    }

    return {
      ok: true,
      app_url: page.url(),
      steps_executed: stepsExecuted,
      extracted,
      screenshots,
      auth_state: "ok",
    };
  },

  async close() {
    if (config.mode === "persistent" && context) {
      await context.close().catch(() => {});
    } else if (config.mode === "cdp" && browser) {
      // Never close the operator's Chrome window in CDP mode.
      await browser.close().catch(() => {});
    }
    context = null;
    browser = null;
    return { closed: true };
  },
};

const rl = readline.createInterface({ input: process.stdin, crlfDelay: Infinity });
let chain = Promise.resolve();

rl.on("line", (line) => {
  const trimmed = line.trim();
  if (!trimmed) {
    return;
  }
  chain = chain.then(async () => {
    let req;
    try {
      req = JSON.parse(trimmed);
    } catch (err) {
      sendResponse({ id: null, ok: false, error: `Invalid JSON: ${String(err)}`, error_code: "BAD_JSON" });
      return;
    }
    const id = req.id ?? null;
    const method = req.method;
    const params = req.params ?? {};
    const handler = handlers[method];
    if (!handler) {
      sendResponse({ id, ok: false, error: `Unknown method: ${method}`, error_code: "UNKNOWN_METHOD" });
      return;
    }
    try {
      const result = await handler(params);
      sendResponse({ id, ok: true, result });
      if (method === "close") {
        rl.close();
      }
    } catch (err) {
      sendResponse({
        id,
        ok: false,
        error: err?.message ? String(err.message) : String(err),
        error_code: err?.error_code || "DRIVER_ERROR",
        auth_state: err?.auth_state || "unknown",
      });
    }
  }).catch((err) => {
    logDiag(`Unhandled chain error: ${String(err)}`);
  });
});

process.on("SIGTERM", () => {
  handlers.close().finally(() => process.exit(0));
});
