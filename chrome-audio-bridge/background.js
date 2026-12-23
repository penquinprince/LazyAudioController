const WS_URL = "ws://127.0.0.1:8765";
const PLUGIN_NAME = "Audio Tab Bridge";   // must match EXTENSION_NAME in PCprogram.py
const PLUGIN_VERSION = "2.1";
const trackedTabs = new Map(); // tabId -> { id, name, site, audible }
const tabLevels = new Map();   // tabId -> level (0..1) last set by the PC; re-applied when the page loads again
let socket = null;
let keepAliveInterval = null;

function getAppName(tab) {
  try {
    const host = new URL(tab.url).hostname.replace(/^www\./, "");
    if (host.includes("youtube.com")) {
      // The PC shows this name on the ESP; the ESP cuts it to the screen width
      const title = (tab.title || "").replace(/ - YouTube$/, "").slice(0, 40);
      return title ? `YTB - ${title}` : "YouTube";
    }
    if (host.includes("discord.com")) return "Discord";
    if (host.includes("teams.microsoft.com")) return "Teams";
    if (host.includes("twitch.tv")) return "Twitch";
    if (host.includes("spotify.com")) return "Spotify Web";
    const main = host.split(".")[0];
    return main.charAt(0).toUpperCase() + main.slice(1);
  } catch {
    return "Chrome Tab";
  }
}

// Main website of a tab, e.g. "music.youtube.com" -> "youtube.com". Empty if unknown.
function siteOf(tab) {
  try {
    const host = new URL(tab.url).hostname.replace(/^www\./, "");
    return host.split(".").slice(-2).join(".");
  } catch {
    return "";
  }
}

function upsertTab(tab) {
  const entry = trackedTabs.get(tab.id) || { id: tab.id };
  entry.name = getAppName(tab);
  entry.site = siteOf(tab);
  entry.audible = tab.audible === true;
  trackedTabs.set(tab.id, entry);
}

// Sends every tab that has played sound since the extension started (audible or not).
// The PC decides how long a silent tab stays on the ESP.
function sendTabs() {
  if (!socket || socket.readyState !== WebSocket.OPEN) return;
  const data = Array.from(trackedTabs.values()).map(({ id, name, site, audible }) => ({ id, name, site, audible }));
  socket.send(JSON.stringify({ type: "tabs", data }));
}

// Called once on WebSocket connect to pick up anything already playing
async function syncAudibleTabs() {
  const tabs = await chrome.tabs.query({ audible: true });
  for (const tab of tabs) upsertTab(tab);
  sendTabs();
}

chrome.tabs.onUpdated.addListener((tabId, changeInfo, tab) => {
  const relevant = changeInfo.audible !== undefined || changeInfo.title || changeInfo.url;
  if (!relevant) return;
  // Only tabs that have played sound are tracked
  if (!trackedTabs.has(tabId) && changeInfo.audible !== true) return;

  upsertTab(tab);
  sendTabs();
});

chrome.tabs.onRemoved.addListener((tabId) => {
  tabLevels.delete(tabId);
  if (trackedTabs.delete(tabId)) sendTabs();
});

// A full page load (new video, reload, link) replaces the page's media elements and drops the level.
// Re-apply the level the PC last set for this tab as soon as the new page has loaded.
chrome.tabs.onUpdated.addListener((tabId, changeInfo) => {
  if (changeInfo.status === "complete" && tabLevels.has(tabId)) {
    setTabVolume(tabId, tabLevels.get(tabId));
  }
});

// Runs inside the page. Sets every audio/video element to the level the PC chose, and keeps it there:
// the page's player can set its own volume a few seconds after playback starts.
// A short timer checks instead of listening to volumechange, because a listener that resets the
// volume on every change makes the page and the plugin keep resetting each other.
function applyLevel(level) {
  window.__audioBridgeLevel = level;

  const enforce = () => {
    document.querySelectorAll("audio, video").forEach((el) => {
      if (Math.abs(el.volume - window.__audioBridgeLevel) > 0.001) el.volume = window.__audioBridgeLevel;
    });
  };
  enforce();

  if (!window.__audioBridgeHooked) {
    window.__audioBridgeHooked = true;
    setInterval(enforce, 300);
    // Media events don't bubble, so listen in the capture phase on the document
    ["loadstart", "loadedmetadata", "play"].forEach((type) => {
      document.addEventListener(type, enforce, true);
    });
  }
}

// Sets the tab to an absolute level (0..1) chosen by the PC
function setTabVolume(tabId, level) {
  const gain = Math.max(0, Math.min(1, Number(level)));
  tabLevels.set(tabId, gain);
  chrome.scripting
    .executeScript({
      target: { tabId, allFrames: true },
      func: applyLevel,
      args: [gain],
    })
    .catch(() => {});
}

function connect() {
  socket = new WebSocket(WS_URL);

  socket.onopen = () => {
    // Registers this plugin with the PC. The PC only treats Chrome as "plugin" after this message.
    socket.send(JSON.stringify({ type: "hello", plugin: PLUGIN_NAME, version: PLUGIN_VERSION }));
    syncAudibleTabs();
    // Ping every 20s to keep the Manifest V3 service worker awake while connected
    keepAliveInterval = setInterval(() => {
      if (socket.readyState === WebSocket.OPEN) {
        socket.send(JSON.stringify({ type: "ping" }));
      }
    }, 20000);
  };

  socket.onmessage = (event) => {
    try {
      const msg = JSON.parse(event.data);
      if (msg.action === "set_volume" && msg.tabId != null) {
        setTabVolume(msg.tabId, msg.level);
      }
    } catch {}
  };

  socket.onclose = () => {
    clearInterval(keepAliveInterval);
    setTimeout(connect, 3000); // Auto-reconnect if Python restarts
  };

  socket.onerror = () => socket.close();
}

connect();
