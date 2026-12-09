(() => {
    let view = "grid";
    try { view = localStorage.getItem("library-view") === "list" ? "list" : "grid"; } catch {}

    function applyView() {
        document.body.dataset.view = view;
        document.querySelectorAll(".view-switch button[data-view]").forEach(button => {
            button.setAttribute("aria-pressed", String(button.dataset.view === view));
        });
    }
    applyView();
    document.addEventListener("htmx:afterSwap", applyView);
    document.addEventListener("click", event => {
        const layout = event.target.closest(".view-switch button");
        if (layout) {
            view = layout.dataset.view;
            try { localStorage.setItem("library-view", view); } catch {}
            applyView();
        }
        const toggle = event.target.closest("#filters-toggle, .mobile-nav");
        if (toggle) {
            const open = toggle.getAttribute("aria-expanded") !== "true";
            toggle.setAttribute("aria-expanded", String(open));
            if (toggle.id === "filters-toggle") document.getElementById("library-filters").hidden = !open;
        }
        document.querySelectorAll(".card-menu[open]").forEach(menu => {
            if (!menu.contains(event.target) || event.target.closest(".card-menu-items")) menu.open = false;
        });
    });
    document.addEventListener("keydown", event => {
        if (event.key === "Escape") {
            const menu = document.querySelector(".card-menu[open]");
            if (menu) {
                menu.open = false;
                menu.querySelector("summary").focus();
            }
        }
    });
})();
