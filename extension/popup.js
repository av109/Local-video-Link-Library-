let pageData = { url: "", title: "", thumb: "", thumbDataUrl: "", tags: [], performers: [], duration: "", links: [] };
let cfg = { serverUrl: "http://127.0.0.1:8000", apiToken: "" };

function showBanner(text, type) {
  const el = document.getElementById("banner");
  el.textContent = text;
  el.className = "alert " + (type === "ok" ? "alert-ok" : type === "warn" ? "alert-warn" : "alert-err");
  el.style.display = "block";
}

function setupAutocomplete(inputId, listId, endpoint) {
  const input = document.getElementById(inputId);
  const list = document.getElementById(listId);
  input.addEventListener("input", async () => {
    const parts = input.value.split(",");
    const token = parts[parts.length - 1].trim();
    if (!token || !cfg.apiToken) { list.style.display = "none"; return; }
    try {
      const resp = await fetch(`${cfg.serverUrl}${endpoint}?q=${encodeURIComponent(token)}`, {
        headers: { "X-API-Token": cfg.apiToken },
      });
      if (!resp.ok) return;
      const items = await resp.json();
      list.innerHTML = "";
      if (!items.length) { list.style.display = "none"; return; }
      items.forEach((name) => {
        const d = document.createElement("div");
        d.className = "ac-item";
        d.textContent = name;
        d.addEventListener("mousedown", (e) => {
          e.preventDefault();
          parts[parts.length - 1] = " " + name;
          input.value = parts.join(",").replace(/^\s+/, "") + ", ";
          list.style.display = "none";
        });
        list.appendChild(d);
      });
      list.style.display = "block";
    } catch { list.style.display = "none"; }
  });
  input.addEventListener("blur", () => setTimeout(() => { list.style.display = "none"; }, 120));
}

async function sendSave(downloadAfter) {
  if (!cfg.apiToken) {
    showBanner("Set your API Token in Extension Settings first.", "err");
    return;
  }
  const payload = {
    url: pageData.url,
    title: document.getElementById("title").value.trim(),
    thumbnail_url: document.getElementById("thumbUrl").value.trim(),
    thumbnail_data_url: pageData.thumbDataUrl || "",
    duration: pageData.duration || "",
    performers: document.getElementById("performers").value,
    tags: document.getElementById("tags").value,
    rating: parseInt(document.getElementById("rating").value, 10) || 0,
    favorite: document.getElementById("favorite").checked,
    notes: document.getElementById("notes").value,
    download: Boolean(downloadAfter),
  };
  try {
    const resp = await fetch(`${cfg.serverUrl}/api/add`, {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        "X-API-Token": cfg.apiToken,
      },
      body: JSON.stringify(payload),
    });
    const data = await resp.json();
    if (!resp.ok) {
      showBanner(data.detail || "Save failed.", "err");
      return;
    }
    showBanner(downloadAfter ? "Saved & download queued!" : "Saved to library!", "ok");
  } catch (err) {
    showBanner("Could not reach local app. Is run.bat running?", "err");
  }
}

document.addEventListener("DOMContentLoaded", async () => {
  document.getElementById("openOptions").addEventListener("click", () => chrome.runtime.openOptionsPage());

  cfg = await new Promise((resolve) =>
    chrome.storage.local.get({ serverUrl: "http://127.0.0.1:8000", apiToken: "" }, resolve)
  );
  if (!cfg.apiToken) {
    showBanner("Open Settings above and paste your API Token from the app's Settings page.", "warn");
  }

  const sourceId = Number(new URLSearchParams(location.search).get("tab"));
  let tab;
  try {
    tab = await chrome.tabs.get(sourceId);
    pageData = await readPage(tab, true);
  } catch {
    showBanner("The source tab is closed. Open the editor again from the video page.", "err");
    return;
  }

  document.getElementById("captureTabBtn").addEventListener("click", async () => {
    try {
      pageData.thumbDataUrl = await captureSource(tab, pageData.url);
      const preview = document.getElementById("thumbPreview");
      preview.src = pageData.thumbDataUrl;
      preview.style.display = "block";
      showBanner("Captured thumbnail from the source tab.", "ok");
    } catch {
      showBanner("Could not capture the source page. Check that its tab is still selected.", "err");
    }
  });

  document.getElementById("title").value = pageData.title || "";
  document.getElementById("thumbUrl").value = pageData.thumb || "";
  document.getElementById("tags").value = (pageData.tags || []).join(", ");
  document.getElementById("performers").value = (pageData.performers || []).join(", ");

  const preview = document.getElementById("thumbPreview");
  if (pageData.thumb) {
    preview.src = pageData.thumb;
    preview.style.display = "block";
  }
  document.getElementById("thumbUrl").addEventListener("input", (e) => {
    const val = e.target.value.trim();
    if (val) { preview.src = val; preview.style.display = "block"; }
    else { preview.style.display = "none"; }
  });

  if (cfg.apiToken && pageData.url) {
    try {
      const chk = await fetch(
        `${cfg.serverUrl}/api/check-url?url=${encodeURIComponent(pageData.url)}&title=${encodeURIComponent(pageData.title)}`,
        { headers: { "X-API-Token": cfg.apiToken }, cache: "no-store" }
      );
      if (chk.ok) {
        const info = await chk.json();
        const dupEl = document.getElementById("dupBanner");
        if (info.exact_match) {
          dupEl.textContent = `Already in library: "${info.exact_match.title}"`;
          dupEl.style.display = "block";
        } else if (info.in_trash) {
          dupEl.textContent = `In Trash: "${info.in_trash.title}" (saving will restore it)`;
          dupEl.style.display = "block";
        } else if (info.likely_matches && info.likely_matches.length) {
          dupEl.textContent = `Possible duplicate (${info.likely_matches[0].score}%): "${info.likely_matches[0].title}"`;
          dupEl.style.display = "block";
        }
      }
    } catch {}
  }

  setupAutocomplete("performers", "perfAc", "/api/autocomplete/performers");
  setupAutocomplete("tags", "tagAc", "/api/autocomplete/tags");

  document.getElementById("saveForm").addEventListener("submit", (e) => {
    e.preventDefault();
    sendSave(false);
  });
  document.getElementById("saveDownloadBtn").addEventListener("click", () => sendSave(true));
  document.getElementById("bulkPageBtn").addEventListener("click", async () => {
    if (!cfg.apiToken) {
      showBanner("Set your API Token in Extension Settings first.", "err");
      return;
    }
    if (!pageData.links || !pageData.links.length) {
      showBanner("No video links detected on this page.", "warn");
      return;
    }
    try {
      const resp = await fetch(`${cfg.serverUrl}/api/bulk-add`, {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          "X-API-Token": cfg.apiToken,
        },
        body: JSON.stringify({
          urls: pageData.links,
          performers: document.getElementById("performers").value,
          tags: document.getElementById("tags").value,
        }),
      });
      const data = await resp.json();
      if (!resp.ok) {
        showBanner(data.detail || "Bulk add failed.", "err");
        return;
      }
      showBanner(`Queued ${data.total} link(s)!`, "ok");
      if (data.progress_url) {
        chrome.tabs.create({ url: `${cfg.serverUrl}${data.progress_url}` });
      }
    } catch {
      showBanner("Could not reach local app.", "err");
    }
  });
});
