document.addEventListener("DOMContentLoaded", () => {
  chrome.storage.local.get({ serverUrl: "http://127.0.0.1:8000", apiToken: "" }, (cfg) => {
    document.getElementById("serverUrl").value = cfg.serverUrl;
    document.getElementById("apiToken").value = cfg.apiToken;
  });

  document.getElementById("saveBtn").addEventListener("click", () => {
    const serverUrl = document.getElementById("serverUrl").value.trim().replace(/\/+$/, "") || "http://127.0.0.1:8000";
    const apiToken = document.getElementById("apiToken").value.trim();
    chrome.storage.local.set({ serverUrl, apiToken }, () => {
      document.getElementById("statusMsg").textContent = "Saved!";
    });
  });
});
