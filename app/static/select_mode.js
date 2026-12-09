/* Select mode, shift-click range selection, and floating bulk action bar */

(function () {
    let lastCheckedIndex = null;

    function getCheckboxes() {
        return Array.from(document.querySelectorAll(".card-select-cb"));
    }

    function updateBulkBar() {
        const bar = document.getElementById("bulk-action-bar");
        if (!bar) return;

        const cbs = getCheckboxes();
        const checked = cbs.filter((cb) => cb.checked);
        const selectAllFilterCb = document.getElementById("select-all-filter-cb");
        const allInFilter = selectAllFilterCb && selectAllFilterCb.checked;

        const countEl = document.getElementById("bulk-selected-count");
        const idsContainer = document.getElementById("bulk-hidden-ids");
        const selectAllField = document.getElementById("bulk-select-all-filter-input");

        if (allInFilter) {
            const totalText = selectAllFilterCb.dataset.total || checked.length;
            countEl.textContent = `All ${totalText} in current filter selected`;
            if (selectAllField) selectAllField.value = "1";
        } else {
            countEl.textContent = `${checked.length} selected`;
            if (selectAllField) selectAllField.value = "";
        }

        if (idsContainer) {
            idsContainer.innerHTML = "";
            checked.forEach((cb) => {
                const hidden = document.createElement("input");
                hidden.type = "hidden";
                hidden.name = "video_ids";
                hidden.value = cb.value;
                idsContainer.appendChild(hidden);
            });
        }

        cbs.forEach((cb) => {
            const card = cb.closest(".video-card");
            if (card) card.classList.toggle("is-selected", cb.checked || allInFilter);
        });

        const showBar = document.body.classList.contains("select-mode") && (checked.length > 0 || allInFilter);
        bar.style.display = showBar ? "flex" : "none";
    }

    function toggleSelectMode(forceState) {
        const active = typeof forceState === "boolean" ? forceState : !document.body.classList.contains("select-mode");
        document.body.classList.toggle("select-mode", active);
        const btn = document.getElementById("toggle-select-btn");
        if (btn) btn.textContent = active ? "Cancel Select" : "Select";

        const tools = document.getElementById("select-mode-tools");
        if (tools) tools.style.display = active ? "inline-flex" : "none";

        if (!active) {
            getCheckboxes().forEach((cb) => (cb.checked = false));
            const saf = document.getElementById("select-all-filter-cb");
            if (saf) saf.checked = false;
            lastCheckedIndex = null;
        }
        updateBulkBar();
    }

    document.addEventListener("click", (e) => {
        if (e.target && e.target.id === "toggle-select-btn") {
            toggleSelectMode();
            return;
        }
        if (e.target && e.target.id === "select-all-page-btn") {
            const cbs = getCheckboxes();
            const allChecked = cbs.length > 0 && cbs.every((cb) => cb.checked);
            cbs.forEach((cb) => (cb.checked = !allChecked));
            updateBulkBar();
            return;
        }
        if (e.target && e.target.id === "bulk-cancel-btn") {
            toggleSelectMode(false);
            return;
        }

        const cb = e.target && e.target.classList && e.target.classList.contains("card-select-cb") ? e.target : null;
        if (cb) {
            const cbs = getCheckboxes();
            const idx = cbs.indexOf(cb);
            if (e.shiftKey && lastCheckedIndex !== null && idx !== -1) {
                const start = Math.min(lastCheckedIndex, idx);
                const end = Math.max(lastCheckedIndex, idx);
                for (let i = start; i <= end; i++) {
                    cbs[i].checked = cb.checked;
                }
            }
            lastCheckedIndex = idx;
            updateBulkBar();
        }
    });

    document.addEventListener("change", (e) => {
        if (e.target && e.target.id === "select-all-filter-cb") {
            updateBulkBar();
        }
    });

    // Confirm before bulk delete, showing exact count
    window.confirmBulkAction = function (form, action) {
        const actionInput = form.querySelector('input[name="action"]');
        if (actionInput) actionInput.value = action;
        if (action === "delete") {
            const countText = document.getElementById("bulk-selected-count")?.textContent || "selected videos";
            return confirm(`Move ${countText} to Trash?`);
        }
        return true;
    };

    // Re-sync UI after HTMX swaps the grid
    document.addEventListener("htmx:afterSwap", () => {
        const active = document.body.classList.contains("select-mode");
        const btn = document.getElementById("toggle-select-btn");
        if (btn) btn.textContent = active ? "Cancel Select" : "Select";
        const tools = document.getElementById("select-mode-tools");
        if (tools) tools.style.display = active ? "inline-flex" : "none";
        lastCheckedIndex = null;
        updateBulkBar();
    });
})();
