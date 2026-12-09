function extractPageInfo(collectLinks) {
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
  if (collectLinks) document.querySelectorAll("a[href]").forEach((a) => {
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

async function readPage(tab, collectLinks) {
  let pageData = { url: tab.url || "", title: tab.title || "", tags: [], performers: [], links: [] };
  try {
    // Run across all frames so embedded iframe video players are also inspected
    const results = await chrome.scripting.executeScript({
      target: { tabId: tab.id, allFrames: true },
      func: extractPageInfo,
      args: [collectLinks],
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
  } catch { /* Tab title and URL are enough for manual entry. */ }

  return pageData;
}

async function captureSource(tab, url) {
  async function stillOnPage() {
    const [active] = await chrome.tabs.query({ active: true, windowId: tab.windowId });
    return active?.id === tab.id && active.url === url && !active.pendingUrl;
  }
  if (!await stillOnPage()) throw new Error("The source tab changed.");
  const image = await chrome.tabs.captureVisibleTab(tab.windowId, { format: "jpeg", quality: 80 });
  if (!await stillOnPage()) throw new Error("The source tab changed.");
  return image;
}
