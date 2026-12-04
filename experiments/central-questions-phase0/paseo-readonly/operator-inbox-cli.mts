import { cursorTo, clearScreenDown, createInterface } from "node:readline";
import { createOperatorInbox, formatPanel } from "./operator-inbox.mts";

const MENU = "Keyboard + Enter: p Previous | n Next | l List | s Switch scope | d Edit local draft | r Recheck | h Help | q Quit";
const HELP = [
  "Fixture controls (not Paseo): x revoke/restore viewer; v fail/restore inventory;",
  "o rotate sample owner; e set empty/add new occurrences. x never changes a real permission.",
  "Draft text is visible in this local terminal; use fictional text only.",
  "Drafts last until quit. Refresh and switching keep only the same bound draft.",
  "The view expires: r rechecks; expiry during editing never applies the text to a different question.",
].join("\n");
if (process.argv.slice(2).some(arg => arg !== "--plain")) {
  process.stderr.write("Usage: node operator-inbox-cli.mts [--plain]\n");
  process.exit(2);
}
const terminal = process.stdin.isTTY && process.stdout.isTTY && !process.argv.includes("--plain");
const io = createInterface({ input: process.stdin, output: process.stdout, terminal, historySize: 0 });
let editing = false, busy = false, closed = false, painting = false;
let notice = "";
const inbox = createOperatorInbox({
  invalidate() {
    if (editing && terminal) {
      // The buffered line was bound to the lost lease too. Do not redraw it.
      io.write(undefined, { ctrl: true, name: "e" });
      io.write(undefined, { ctrl: true, name: "u" });
    }
    if (!busy && !closed && !painting) {
      notice = editing ? "View expired or lost authority. This draft entry cannot be saved." : "View needs a fresh check.";
      paint();
    }
  },
});
function paint() {
  if (closed || painting) return;
  painting = true;
  try {
    const panel = formatPanel(inbox.panel());
    if (terminal) {
      cursorTo(process.stdout, 0, 0);
      clearScreenDown(process.stdout);
    }
    process.stdout.write(panel + "\n\n" + MENU + "\n");
    if (notice) process.stdout.write(notice + "\n");
    if (terminal) {
      io.setPrompt(editing ? "Fictional draft (blank clears, /cancel cancels): " : "Action: ");
      io.prompt(true);
    }
  } finally { painting = false; }
}
io.on("line", raw => {
  busy = true;
  try {
    notice = "";
    if (editing) {
      editing = false;
      if (raw === "/cancel") { inbox.cancelDraft(); notice = "Draft edit canceled."; }
      else if (inbox.completeDraft(raw)) notice = "Draft kept locally. Nothing submitted.";
      else notice = "Draft not saved. Recheck the view (r) before editing again.";
    } else {
      const action = raw.trim().toLowerCase();
      switch (action) {
        case "p": inbox.move(-1); break;
        case "n": inbox.move(1); break;
        case "l": inbox.toggleList(); break;
        case "s": inbox.switchScope(); break;
        case "r": inbox.refresh(); break;
        case "d":
          editing = inbox.beginDraft();
          notice = editing ? "Type one fictional line, then Enter. /cancel leaves prior draft untouched." :
            "An authorized question card is required to edit a draft.";
          break;
        case "h": notice = HELP; break;
        case "x": inbox.fixture("grant"); break;
        case "v": inbox.fixture("inventory"); break;
        case "o": inbox.fixture("owner"); break;
        case "e": inbox.fixture("empty"); break;
        case "q": io.close(); return;
        default:
          if (!/^[1-8]$/.test(action) || !inbox.select(Number(action))) notice = "Unknown action for this view. Press h for help.";
      }
    }
    paint();
  } finally { busy = false; }
});
io.on("close", () => {
  closed = true;
  inbox.close();
  if (terminal) {
    cursorTo(process.stdout, 0, 0);
    clearScreenDown(process.stdout);
    process.stdout.write("Scratch inbox closed. Local draft memory cleared.\n");
  }
});
paint();
