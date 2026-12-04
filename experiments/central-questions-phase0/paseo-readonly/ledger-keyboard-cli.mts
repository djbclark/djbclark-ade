import { clearScreenDown, createInterface, cursorTo } from "node:readline";
import type { Interface } from "node:readline";
import { formatPanel } from "./operator-inbox.mts";
import { createLedgerKeyboardFixture } from "./ledger-keyboard-fixture.mts";

if (process.argv.slice(2).some(arg => arg !== "--plain")) {
  process.stderr.write("Usage: node ledger-keyboard-cli.mts [--plain]\n");
  process.exit(2);
}
const terminal = process.stdin.isTTY && process.stdout.isTTY && !process.argv.includes("--plain");
let io: Interface | null = null;
const menu = "Keyboard + Enter: p Previous | n Next | l List | s Switch scope | d Edit local draft | r Recheck | x Disconnect | q Quit";
let editing = false, busy = false, painting = false, closed = false, notice = "";
const { ui } = createLedgerKeyboardFixture({
  invalidate() {
    if (closed) return;
    const discarded = editing;
    editing = false;
    if (discarded) {
      // The expired line belongs to the old editor. Replacing the reader clears
      // partial input (even on a pipe) and does not leave text in a TTY kill/undo ring.
      const previous = io;
      io = null; // closing that reader is not a user quit
      previous?.close();
      startReader();
    }
    notice = (discarded ? "Unfinished draft discarded. " : "") + "A fresh verified view is required. Nothing submitted.";
    if (!busy && !painting) paint();
  },
});
function paint() {
  if (painting || closed) return;
  painting = true;
  try {
    const panel = formatPanel(ui.panel());
    if (terminal) { cursorTo(process.stdout, 0, 0); clearScreenDown(process.stdout); }
    process.stdout.write(panel + "\n\n" + menu + "\n");
    if (notice) process.stdout.write(notice + "\n");
    if (terminal && io) { io.setPrompt(editing ? "Fictional draft (/cancel to cancel): " : "Action: "); io.prompt(true); }
  } finally { painting = false; }
}
function onLine(raw: string) {
  if (!editing && raw.trim() === "") { paint(); return; } // a stale Enter is harmless
  busy = true;
  try {
    notice = "";
    if (editing) {
      editing = false;
      if (raw === "/cancel") { ui.cancelDraft(); notice = "Draft edit canceled."; }
      else notice = ui.completeDraft(raw) ? "Draft kept locally. Nothing submitted." :
        "Draft not saved. Recheck the view (r) before editing again.";
    } else {
      const action = raw.trim().toLowerCase();
      switch (action) {
        case "p": ui.move(-1); break;
        case "n": ui.move(1); break;
        case "l": ui.toggleList(); break;
        case "s": ui.switchScope(); break;
        case "d": editing = ui.beginDraft(); notice = editing ?
          "One fictional line only. /cancel leaves prior draft untouched." : "An authorized card is required."; break;
        case "r": ui.refresh(); break;
        case "x": ui.disconnect(); break;
        case "q": io?.close(); return;
        default: if (!/^[1-8]$/.test(action) || !ui.select(Number(action))) notice = "Unknown action for this view.";
      }
    }
    paint();
  } finally { busy = false; }
}
function startReader() {
  const reader = createInterface({ input: process.stdin, output: process.stdout, terminal, historySize: 0 });
  io = reader;
  reader.on("line", raw => { if (io === reader && !closed) onLine(raw); });
  reader.on("close", () => {
    if (io !== reader || closed) return;
    closed = true;
    io = null;
    ui.close();
    if (!process.stdin.isTTY) process.stdin.destroy(); // quit need not wait for an upstream pipe to send EOF
    if (terminal) {
      cursorTo(process.stdout, 0, 0);
      clearScreenDown(process.stdout);
      process.stdout.write("Scratch ledger inbox closed. Local draft memory cleared.\n");
    }
  });
}
startReader();
ui.refresh();
paint();
