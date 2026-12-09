let pageData = { url: "", title: "", thumb: "", thumbDataUrl: "", tags: [], performers: [], duration: "", links: [] };
let cfg = { serverUrl: "http://127.0.0.1:8000", apiToken: "" };

function showBanner(text, type) {
  const el = document.getElementById("banner");
  el.textContent = text;
  el.className = "alert " + (type === "ok" ? "alert-ok" : type === "warn" ? "alert-warn" : "alert-err");
  el.style.display = "block";
}

function extractPageInfo() {
  function meta(n, attr) {
    const el = document.querySelector(`meta[${attr}="${n}"]`);
    return el ? (el.getAttribute("content") || "").trim() : "";
  }
  function absUrl(raw) {
    if (!raw) return "";
    try { return new URL(raw, location.href).href; } catch { return raw; }
  }

  const title = meta("og:title", "property") || meta("og:title", "name") || meta("twitter:title", "name") || meta("twitter:title", "property") || document.title || "";
  let thumb = (
    meta("og:image", "property") ||
    meta("og:image", "name") ||
    meta("og:image:secure_url", "property") ||
    meta("og:image:url", "property") ||
    meta("twitter:image", "name") ||
    meta("twitter:image", "property") ||
    meta("twitter:image:src", "name") ||
    meta("twitter:image:src", "property") ||
    meta("thumbnailUrl", "itemprop") ||
    ""
  );
  if (!thumb) {
    const linkImg = document.querySelector('link[rel="image_src"]');
    if (linkImg && linkImg.getAttribute("href")) thumb = linkImg.getAttribute("href").trim();
  }

  let duration = meta("og:video:duration", "property") || meta("video:duration", "property") || "";
  const tags = [];
  document.querySelectorAll('meta[property="og:video:tag"],meta[property="video:tag"]').forEach((e) => {
    if (e.content) tags.push(e.content.trim());
  });
  const kw = meta("keywords", "name");
  if (kw) kw.split(",").forEach((k) => { if (k.trim()) tags.push(k.trim()); });

  const performers = [];
  document.querySelectorAll('script[type="application/ld+json"]').forEach((s) => {
    try {
      const data = JSON.parse(s.textContent || "");
      const list = Array.isArray(data) ? data : (data["@graph"] || [data]);
      list.forEach((item) => {
        if (item && String(item["@type"]).toLowerCase() === "videoobject") {
          if (!duration && item.duration) duration = String(item.duration);
          if (!thumb && item.thumbnailUrl) {
            let tv = Array.isArray(item.thumbnailUrl) ? item.thumbnailUrl[0] : item.thumbnailUrl;
            if (tv && typeof tv === "object") tv = tv.url || tv.contentUrl || "";
            if (tv) thumb = String(tv).trim();
          }
          ["actor", "creator", "author"].forEach((k) => {
            const v = item[k];
            if (typeof v === "string") performers.push(v);
            else if (Array.isArray(v)) v.forEach((p) => { if (p && p.name) performers.push(p.name); });
            else if (v && v.name) performers.push(v.name);
          });
        }
      });
    } catch {}
  });

  if (!thumb) {
    const vidEl = document.querySelector("video[poster], video[data-poster]");
    if (vidEl) thumb = (vidEl.getAttribute("poster") || vidEl.getAttribute("data-poster") || "").trim();
  }
  thumb = absUrl(thumb);

  // Collect candidate video links on list/search pages
  const linkSet = new Set();
  document.querySelectorAll("a[href]").forEach((a) => {
    const href = a.href;
    if (!href || !href.startsWith("http")) return;
    if (/\/(watch|video|videos|v|clip|view)\b|[?&]v=/.test(href.toLowerCase())) {
      linkSet.add(href);
    }
  });

  return {
    url: location.href,
    title,
    thumb,
    duration,
    tags: Array.from(new Set(tags)),
    performers: Array.from(new Set(performers)),
    links: Array.from(linkSet),
  };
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

  const [tab] = await chrome.tabs.query({ active: true, currentWindow: true });
  if (tab && tab.id) {
    try {
      // Run across all frames so embedded iframe video players are also inspected
      const results = await chrome.scripting.executeScript({
        target: { tabId: tab.id, allFrames: true },
        func: extractPageInfo,
      });
      if (results && results.length) {
        const mainRes = results[0].result || {};
        pageData = { ...pageData, ...mainRes };
        for (let i = 1; i < results.length; i++) {
          const frameRes = results[i].result;
          if (!frameRes) continue;
          if (!pageData.thumb && frameRes.thumb) pageData.thumb = frameRes.thumb;
          if (!pageData.duration && frameRes.duration) pageData.duration = frameRes.duration;
          if (frameRes.tags && frameRes.tags.length) {
            pageData.tags = Array.from(new Set([...(pageData.tags || []), ...frameRes.tags]));
          }
          if (frameRes.performers && frameRes.performers.length) {
            pageData.performers = Array.from(new Set([...(pageData.performers || []), ...frameRes.performers]));
          }
        }
      }
    } catch {
      pageData.url = tab.url || "";
      pageData.title = tab.title || "";
    }
  }

  document.getElementById("captureTabBtn").addEventListener("click", () => {
    chrome.tabs.captureVisibleTab(null, { format: "jpeg", quality: 85 }, (dataUrl) => {
      if (chrome.runtime.lastError || !dataUrl) {
        showBanner("Could not capture tab screenshot.", "err");
        return;
      }
      pageData.thumbDataUrl = dataUrl;
      const preview = document.getElementById("thumbPreview");
      preview.src = dataUrl;
      preview.style.display = "block";
      showBanner("Captured thumbnail from visible tab!", "ok");
    });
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
