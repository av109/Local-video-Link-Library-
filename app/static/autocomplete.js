/* Comma-separated autocomplete + live thumbnail preview (offline, no dependencies) */

function setupCommaAutocomplete(inputId, endpointUrl) {
    const input = document.getElementById(inputId);
    if (!input || input.dataset.acBound === "1") return;
    input.dataset.acBound = "1";

    const list = document.createElement("div");
    list.className = "autocomplete-list";
    input.parentNode.appendChild(list);

    let activeIndex = -1;
    let currentItems = [];

    function getCurrentToken() {
        const parts = input.value.split(",");
        return parts[parts.length - 1].trim();
    }

    function insertSuggestion(name) {
        const parts = input.value.split(",");
        parts[parts.length - 1] = " " + name;
        let joined = parts.join(",").replace(/^\s+/, "");
        if (!joined.endsWith(", ")) {
            joined += ", ";
        }
        input.value = joined;
        hideList();
        input.focus();
    }

    function hideList() {
        list.style.display = "none";
        list.innerHTML = "";
        activeIndex = -1;
        currentItems = [];
    }

    function renderList(items) {
        currentItems = items;
        activeIndex = -1;
        list.innerHTML = "";
        if (!items.length) {
            hideList();
            return;
        }
        items.forEach((name) => {
            const item = document.createElement("div");
            item.className = "autocomplete-item";
            item.textContent = name;
            item.addEventListener("mousedown", (e) => {
                e.preventDefault();
                insertSuggestion(name);
            });
            list.appendChild(item);
        });
        list.style.display = "block";
    }

    input.addEventListener("input", async () => {
        const token = getCurrentToken();
        if (!token) {
            hideList();
            return;
        }
        try {
            const resp = await fetch(`${endpointUrl}?q=${encodeURIComponent(token)}`);
            if (!resp.ok) return;
            const items = await resp.json();
            renderList(items);
        } catch {
            hideList();
        }
    });

    input.addEventListener("keydown", (e) => {
        if (list.style.display !== "block" || !currentItems.length) return;
        const nodes = list.querySelectorAll(".autocomplete-item");
        if (e.key === "ArrowDown") {
            e.preventDefault();
            activeIndex = (activeIndex + 1) % currentItems.length;
        } else if (e.key === "ArrowUp") {
            e.preventDefault();
            activeIndex = (activeIndex - 1 + currentItems.length) % currentItems.length;
        } else if (e.key === "Enter" && activeIndex >= 0) {
            e.preventDefault();
            insertSuggestion(currentItems[activeIndex]);
            return;
        } else if (e.key === "Escape") {
            hideList();
            return;
        } else {
            return;
        }
        nodes.forEach((el, idx) => el.classList.toggle("active", idx === activeIndex));
    });

    input.addEventListener("blur", () => {
        setTimeout(hideList, 120);
    });
}

function setupThumbnailPreview() {
    const urlInput = document.getElementById("thumbnail-url-input");
    const fileInput = document.getElementById("thumbnail-file-input");
    const previewImg = document.getElementById("thumbnail-preview-img");
    const placeholder = document.getElementById("thumbnail-placeholder");
    if (!previewImg || !placeholder) return;

    function showPreview(src) {
        if (src) {
            previewImg.src = src;
            previewImg.style.display = "block";
            placeholder.style.display = "none";
        } else {
            previewImg.removeAttribute("src");
            previewImg.style.display = "none";
            placeholder.style.display = "flex";
        }
    }

    if (urlInput && urlInput.dataset.previewBound !== "1") {
        urlInput.dataset.previewBound = "1";
        urlInput.addEventListener("input", () => {
            if (!fileInput || !fileInput.files.length) {
                showPreview(urlInput.value.trim());
            }
        });
    }

    if (fileInput && fileInput.dataset.previewBound !== "1") {
        fileInput.dataset.previewBound = "1";
        fileInput.addEventListener("change", () => {
            const file = fileInput.files && fileInput.files[0];
            if (file) {
                showPreview(URL.createObjectURL(file));
            } else if (urlInput) {
                showPreview(urlInput.value.trim());
            }
        });
    }
}

function initAddFormHelpers() {
    setupCommaAutocomplete("performers-input", "/api/autocomplete/performers");
    setupCommaAutocomplete("tags-input", "/api/autocomplete/tags");
    setupThumbnailPreview();
}

document.addEventListener("DOMContentLoaded", initAddFormHelpers);
document.addEventListener("htmx:afterSwap", initAddFormHelpers);

document.addEventListener("click", (event) => {
    if (!event.target.closest("#open-manual-form")) return;
    const panel = document.getElementById("manual-form-panel");
    if (panel && panel.hidden) {
        panel.hidden = false;
        document.getElementById("save-url-input").value = document.getElementById("fetch-url-input").value;
    }
    document.getElementById("title-input").focus();
});
