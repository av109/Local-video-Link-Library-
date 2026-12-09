importScripts("page.js");

chrome.runtime.onInstalled.addListener(() => {
  chrome.contextMenus.create({
    id: "edit-save", title: "Edit before saving…", contexts: ["action"],
  });
});

chrome.contextMenus.onClicked.addListener((info, tab) => {
  if (info.menuItemId === "edit-save" && tab?.id != null) {
    chrome.windows.create({
      url: chrome.runtime.getURL("popup.html?tab=" + tab.id),
      type: "popup", width: 410, height: 680,
    });
  }
});

async function badge(tabId, text, color, title) {
  await Promise.all([
    chrome.action.setBadgeText({ tabId, text }),
    chrome.action.setBadgeBackgroundColor({ tabId, color }),
    chrome.action.setTitle({ tabId, title }),
  ]);
}

const saving = new Set();

chrome.action.onClicked.addListener(async (tab) => {
  if (saving.has(tab.id)) return;
  saving.add(tab.id);
  try {
    await badge(tab.id, "…", "#475569", "Saving to library…");
    if (!/^https?:\/\//i.test(tab.url || "")) throw new Error("Open a video webpage to save it.");
    const cfg = await chrome.storage.local.get({ serverUrl: "http://127.0.0.1:8000", apiToken: "" });
    if (!cfg.apiToken) throw new Error("Set your library API token in extension options.");
    const headers = { "X-API-Token": cfg.apiToken };
    const page = await readPage(tab, false);
    if (page.url !== tab.url) throw new Error("The page changed. Click again to save it.");
    const query = new URLSearchParams({ url: page.url, title: page.title });
    const check = await fetch(cfg.serverUrl + "/api/check-url?" + query, { headers, cache: "no-store" });
    if (!check.ok) throw new Error("Could not check duplicates. Check the local app and API token.");
    const hits = await check.json();
    const match = hits.exact_match || hits.in_trash || hits.likely_matches?.[0];
    if (match) {
      const reason = hits.exact_match ? "Already saved" : hits.in_trash ? "In Trash" : "Possible duplicate";
      await badge(tab.id, hits.exact_match || hits.in_trash ? "DUP" : "DUP?",
        "#a16207", reason + ": " + match.title + ". Right-click to review.");
      return;
    }
    const payload = {
      quick_save: true, url: page.url, title: page.title, thumbnail_url: page.thumb || "",
      duration: page.duration || "", performers: page.performers.join(", "), tags: page.tags.join(", "),
    };
    function save() {
      return fetch(cfg.serverUrl + "/api/add", {
        method: "POST", headers: { ...headers, "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });
    }
    async function capture() {
      payload.thumbnail_url = "";
      try { payload.thumbnail_data_url = await captureSource(tab, page.url); }
      catch { payload.thumbnail_data_url = ""; }
    }
    if (!payload.thumbnail_url) await capture();
    let response = await save();
    let result = await response.json();
    if (response.status === 422 && result.needs_capture) {
      await capture();
      response = await save();
      result = await response.json();
    }
    if (response.status === 409) {
      await badge(tab.id, "DUP", "#a16207", result.detail || "Already saved. Right-click to review.");
      return;
    }
    if (!response.ok) throw new Error(result.detail || "Could not save this page.");
    await badge(tab.id, result.has_thumbnail ? "✓" : "IMG?", result.has_thumbnail ? "#15803d" : "#a16207",
      result.has_thumbnail ? "Saved to library" : "Link saved. Thumbnail unavailable.");
  } catch (error) {
    await badge(tab.id, "ERR", "#b91c1c", error instanceof TypeError ? "Could not reach the library. Is run.bat running?" : error.message);
  } finally {
    saving.delete(tab.id);
  }
});
