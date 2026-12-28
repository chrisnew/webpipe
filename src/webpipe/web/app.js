"use strict";

const $ = (id) => document.getElementById(id);

function setStatus(state, text = state) {
  $("status").dataset.state = state;
  $("status").textContent = text;
}
addEventListener("error", (event) => setStatus("error", `error: ${event.message}`));

// xterm.js works through its input with setTimeout(f, 0), which browsers slow
// down to once a second or less in background tabs, so those would stall. Use
// messages for that instead; they aren't throttled.
{
  const nativeSetTimeout = window.setTimeout.bind(window);
  const nativeClearTimeout = window.clearTimeout.bind(window);
  const channel = new MessageChannel();
  const queue = new Map();
  let nextId = -1;              // negative, so it can't clash with a native id
  channel.port1.onmessage = ({ data: id }) => {
    const callback = queue.get(id);
    queue.delete(id);
    callback?.();
  };
  window.setTimeout = (callback, delay, ...args) => {
    if (!document.hidden || delay > 0 || typeof callback !== "function") {
      return nativeSetTimeout(callback, delay, ...args);
    }
    const id = nextId--;
    queue.set(id, () => callback(...args));
    channel.port2.postMessage(id);
    return id;
  };
  window.clearTimeout = (id) => {
    if (!queue.delete(id)) nativeClearTimeout(id);
  };
}

// Catppuccin Latte / Mocha
const palette = (background, foreground, selectionBackground, normal, bright) => {
  const names = ["black", "red", "green", "yellow", "blue", "magenta", "cyan", "white"];
  const theme = { background, foreground, selectionBackground, cursor: foreground };
  names.forEach((name, i) => {
    theme[name] = "#" + normal[i];
    theme["bright" + name[0].toUpperCase() + name.slice(1)] = "#" + bright[i];
  });
  return theme;
};
const LIGHT = palette("#eff1f5", "#4c4f69", "#a9c4fa",
  ["5c5f77", "d20f39", "40a02b", "df8e1d", "1e66f5", "ea76cb", "179299", "acb0be"],
  ["6c6f85", "d20f39", "40a02b", "df8e1d", "1e66f5", "ea76cb", "179299", "bcc0cc"]);
const DARK = palette("#1e1e2e", "#cdd6f4", "#45598a",
  ["45475a", "f38ba8", "a6e3a1", "f9e2af", "89b4fa", "f5c2e7", "94e2d5", "bac2de"],
  ["585b70", "f38ba8", "a6e3a1", "f9e2af", "89b4fa", "f5c2e7", "94e2d5", "a6adc8"]);
const dark = matchMedia("(prefers-color-scheme: dark)");

// The text of a link can hide where it leads to, so show that before going there.
function openLink(event, uri) {
  let url;
  try { url = new URL(uri); } catch { return; }
  if (url.protocol !== "http:" && url.protocol !== "https:") return;
  if (confirm(`Open this link on ${url.host}?\n\n${url.href}`)) {
    window.open(url.href, "_blank", "noopener,noreferrer");
  }
}

const term = new Terminal({
  allowProposedApi: true,       // needed by the search highlights and unicode11
  convertEol: true,             // a pipe has bare newlines
  cursorInactiveStyle: "none",
  disableStdin: true,
  fontFamily: '"Fira Code", ui-monospace, monospace',
  fontSize: 13,
  linkHandler: { activate: openLink },
  scrollback: 50000,
  theme: dark.matches ? DARK : LIGHT,
});
const fit = new FitAddon.FitAddon();
const search = new SearchAddon.SearchAddon();
term.loadAddon(fit);
term.loadAddon(search);
term.loadAddon(new WebLinksAddon.WebLinksAddon(openLink));
term.loadAddon(new Unicode11Addon.Unicode11Addon());
term.unicode.activeVersion = "11";
term.open($("terminal"));
fit.fit();

let fitTimer;
new ResizeObserver(() => {
  clearTimeout(fitTimer);       // reflowing a long scrollback is slow
  fitTimer = setTimeout(() => fit.fit(), 100);
}).observe($("terminal"));
dark.addEventListener("change", () => {
  term.options.theme = dark.matches ? DARK : LIGHT;
});

// --- stream -----------------------------------------------------------------

let session = null;
let offset = 0;                 // absolute stream position received so far
let ended = false;

function formatSize(bytes) {
  const units = ["B", "KB", "MB", "GB", "TB"];
  let i = 0;
  while (bytes >= 1024 && i < units.length - 1) { bytes /= 1024; i++; }
  return `${i ? bytes.toFixed(1) : bytes} ${units[i]}`;
}

function setOffset(value) {
  offset = value;
  $("size").textContent = formatSize(offset);
}

// Undo what the stream may have done to the terminal: end an unfinished sequence,
// reset colors, mouse reporting (which prevents selecting text) and newline mode.
const UNDO = "\x18\x1b]104\x07\x1b]110\x07\x1b]111\x07\x1b]112\x07" +
  "\x1b[?1000;1006;2026l\x1b[20h";
// Also leave the alternate screen, but keep the text. That restores the cursor,
// so save it first, or it would jump to the top if this is the normal screen.
const SOFT_RESET = `${UNDO}\x1b[!p\x1b7\x1b[?1049l\x1b[!p`;
const FULL_RESET = `${UNDO}\x1bc`;

const notice = (text) => term.write(`\x1b[0m\r\n\x1b[2m── ${text} ──\x1b[0m\r\n`);

function onControl(message) {
  if (message.type === "hello") {
    if (session !== null && session !== message.session) {
      term.write(SOFT_RESET);
      notice("new run");
    }
    session = message.session;
    ended = false;
    setOffset(message.offset);
    term.options.scrollback = message.scrollback;
    document.title = $("title").textContent = message.title;
    // Not "live" yet: the program may be buffering its output.
    setStatus("live", message.received ? "live" : "waiting for input");
  } else if (message.type === "skip") {
    notice(`${formatSize(message.to - message.from)} not shown, no longer buffered`);
    setOffset(message.to);
  } else if (message.type === "eof") {
    ended = true;
    setStatus("ended");
  }
}

function connect() {
  const url = new URL("ws", location.href);
  url.protocol = url.protocol.replace("http", "ws");
  if (session !== null) url.search = new URLSearchParams({ session, offset });
  const ws = new WebSocket(url);
  ws.binaryType = "arraybuffer";
  ws.onmessage = ({ data }) => {
    if (typeof data === "string") return onControl(JSON.parse(data));
    if ($("status").textContent !== "live") setStatus("live");
    setOffset(offset + data.byteLength);
    const position = offset;
    // Report what is rendered, so the server doesn't send faster than that.
    term.write(new Uint8Array(data), () => {
      if (ws.readyState === WebSocket.OPEN) ws.send(String(position));
    });
  };
  ws.onclose = () => {
    if (!ended) setStatus("disconnected");
    setTimeout(reconnect, 1000);
  };
}

// Keep trying: the next webpipe on this port then shows up in the open page.
// Ask with fetch first. Firefox delays WebSockets to an address where they
// failed before, by up to a minute and in all tabs, so don't let them fail.
async function reconnect() {
  try {
    const response = await fetch("ping", { cache: "no-store", signal: AbortSignal.timeout(5000) });
    if (response.ok) return connect();
  } catch { /* still down */ }
  setTimeout(reconnect, 1000);
}

setStatus("connecting");
connect();

// --- scrolling --------------------------------------------------------------

// xterm.js follows the output by itself while the view is at the bottom.
const atBottom = () => term.buffer.active.viewportY >= term.buffer.active.baseY;
term.onRender(() => { $("follow").hidden = atBottom(); });
$("follow").onclick = () => { term.scrollToBottom(); term.focus(); };
$("clear").onclick = () => { term.write(FULL_RESET); term.focus(); };

// --- search -----------------------------------------------------------------

const searchOptions = () => ({
  decorations: dark.matches
    ? { matchBackground: "#585b70", activeMatchBackground: "#b4637a",
        matchOverviewRuler: "#f9e2af", activeMatchColorOverviewRuler: "#f38ba8" }
    : { matchBackground: "#f5dfa8", activeMatchBackground: "#fe9a5b",
        matchOverviewRuler: "#df8e1d", activeMatchColorOverviewRuler: "#d20f39" },
});
const find = (forward, extra) => {
  const text = $("query").value;
  if (!text) return endSearch();
  const options = { ...searchOptions(), ...extra };
  if (forward) search.findNext(text, options);
  else search.findPrevious(text, options);
};
function endSearch() {
  search.clearDecorations();
  term.clearSelection();
  $("matches").textContent = "";
}
search.onDidChangeResults(({ resultIndex, resultCount }) => {
  if (!$("query").value) return;
  $("matches").textContent = resultIndex < 0
    ? String(resultCount) : `${resultIndex + 1}/${resultCount}`;
});
$("query").oninput = () => find(true, { incremental: true });
$("search").onsubmit = (event) => { event.preventDefault(); find(true); };
$("prev").onclick = () => find(false);
$("query").onkeydown = (event) => {
  if (event.key === "Enter" && event.shiftKey) {
    event.preventDefault();
    find(false);
  } else if (event.key === "Escape") {
    $("query").value = "";
    endSearch();
    term.focus();
  }
};

// --- keys, like in less -----------------------------------------------------

const page = () => Math.max(1, term.rows - 1);
const KEYS = {
  ArrowUp: () => term.scrollLines(-1), k: () => term.scrollLines(-1),
  ArrowDown: () => term.scrollLines(1), j: () => term.scrollLines(1),
  PageUp: () => term.scrollLines(-page()), b: () => term.scrollLines(-page()),
  PageDown: () => term.scrollLines(page()), " ": () => term.scrollLines(page()),
  Home: () => term.scrollToTop(), g: () => term.scrollToTop(),
  End: () => term.scrollToBottom(), G: () => term.scrollToBottom(),
  "/": () => $("query").select(),
  n: () => find(true), N: () => find(false),
};
term.attachCustomKeyEventHandler(() => false);  // leaves e.g. Ctrl+C (copy) to the browser
document.addEventListener("keydown", (event) => {
  const ctrlF = event.ctrlKey && !event.altKey && !event.shiftKey && event.key === "f";
  if (!ctrlF) {
    if (event.ctrlKey || event.altKey || event.metaKey) return;
    if (event.target === $("query")) return;
    if (event.target.closest("button, a") && event.key === " ") return;
  }
  const action = ctrlF ? KEYS["/"] : Object.hasOwn(KEYS, event.key) && KEYS[event.key];
  if (!action) return;
  event.preventDefault();
  action();
});
term.focus();
