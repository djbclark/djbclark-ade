import { createInterface } from "node:readline";
import {
  createQuestionOnlyViewerClient,
  formatViewerPanel,
} from "./question-only-viewer-client.mts";

/**
 * MINIMAL READ-ONLY CLI ADAPTER FOR THE DISPOSABLE QUESTION-ONLY VIEWER.
 *
 * Connects only to a loopback (127.0.0.1) or private Unix-socket disposable
 * fixture endpoint using disposable fixture credentials from environment
 * variables (ADE_QOV_PRINCIPAL, ADE_QOV_SECRET, ADE_QOV_SCOPE). Never echoes
 * secrets, never connects to installed Paseo, and exposes no answer route.
 */

function usage(): never {
  process.stderr.write(
    [
      "Usage: node question-only-viewer-cli.mts (--url http://127.0.0.1:<port> | --socket <path>) [--once]",
      "Disposable fixture credentials (env only, never real credentials):",
      "  ADE_QOV_PRINCIPAL=<disposable-principal>",
      "  ADE_QOV_SECRET=<disposable-secret>",
      "  ADE_QOV_SCOPE=<disposable-scope>",
    ].join("\n") + "\n",
  );
  process.exit(2);
}

const args = process.argv.slice(2);
let baseUrl: string | undefined;
let socketPath: string | undefined;
let once = false;

for (let i = 0; i < args.length; i++) {
  const arg = args[i];
  if (arg === "--url" && i + 1 < args.length) {
    baseUrl = args[++i];
  } else if (arg === "--socket" && i + 1 < args.length) {
    socketPath = args[++i];
  } else if (arg === "--once") {
    once = true;
  } else {
    usage();
  }
}

if ((baseUrl && socketPath) || (!baseUrl && !socketPath)) {
  usage();
}

const principalId = process.env.ADE_QOV_PRINCIPAL ?? "";
const secret = process.env.ADE_QOV_SECRET ?? "";
const scopeId = process.env.ADE_QOV_SCOPE ?? "";

if (!principalId || !secret || !scopeId) {
  process.stderr.write("Missing disposable fixture env vars: ADE_QOV_PRINCIPAL, ADE_QOV_SECRET, ADE_QOV_SCOPE\n");
  process.exit(2);
}

let notice = "";
const viewer = createQuestionOnlyViewerClient({
  baseUrl,
  socketPath,
  onInvalidate() {
    notice = "View invalidated; fresh sign-in and complete snapshot required.";
  },
});

const credentials = { principalId, secret, scopeId };

function render(): void {
  process.stdout.write(formatViewerPanel(viewer.panel()) + "\n");
  if (notice) {
    process.stdout.write(`Notice: ${notice}\n`);
    notice = "";
  }
}

const initialPanel = await viewer.connectAndSnapshot(credentials);
render();

if (once) {
  await viewer.signOutAndDisconnect();
  viewer.close();
  process.exit(initialPanel.kind === "unknown" ? 1 : 0);
}

const menu = "Commands: r Refresh | c Reconnect (fresh sign-in) | x Disconnect | d <text> Save local draft (card 1) | q Quit";
process.stdout.write(`\n${menu}\n`);

const rl = createInterface({ input: process.stdin, output: process.stdout, historySize: 0 });
let commandQueue = Promise.resolve();
let closing = false;

async function handleLine(line: string): Promise<void> {
  if (closing) return;
  const trimmed = line.trim();
  if (trimmed === "q") {
    closing = true;
    rl.close();
    return;
  }
  if (trimmed === "r") {
    await viewer.refresh();
  } else if (trimmed === "c") {
    await viewer.connectAndSnapshot(credentials);
  } else if (trimmed === "x") {
    await viewer.signOutAndDisconnect();
  } else if (trimmed.startsWith("d ")) {
    const saved = viewer.saveDraft(0, trimmed.slice(2));
    notice = saved
      ? "Local draft saved in viewer memory only (not transmitted, not an answer)."
      : "Draft rejected: no verified card lease active.";
  } else if (trimmed.length > 0) {
    notice = "Unknown read-only command. No answer or approval commands exist.";
  }
  render();
  process.stdout.write(`\n${menu}\n`);
}

rl.on("line", (line) => {
  commandQueue = commandQueue.then(() => handleLine(line));
});

rl.on("close", () => {
  closing = true;
  void commandQueue.finally(async () => {
    await viewer.signOutAndDisconnect();
    viewer.close();
    process.exit(0);
  });
});
