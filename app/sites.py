"""
Per-site custom scraping rules.

If auto-fetching misses performers or tags on a website you visit often,
add that website's domain (without 'www.') below with CSS selectors.

Example:
    "example.com": {
        "performers": [".video-performers a", ".cast-list span"],
        "tags": [".video-tags a", "a.tag-pill"],
        # Optional overrides:
        # "title": "h1.video-title",
        # "duration": ".video-duration",
    },
"""

from urllib.parse import urlparse

SITE_RULES: dict[str, dict] = {
    # Add your custom domain rules here:
    # "example.com": {
    #     "performers": [".performer-name a"],
    #     "tags": [".tag-list a"],
    # },
}


def get_site_rule(url: str) -> dict:
    """Return custom CSS selector rules for the URL's domain, or {} if none."""
    host = urlparse(url).netloc.lower()
    if ":" in host:
        host = host.split(":", 1)[0]
    if host.startswith("www."):
        host = host[4:]

    if host in SITE_RULES:
        return SITE_RULES[host]

    # Also match parent domain (e.g. sub.example.com -> example.com)
    for domain, rule in SITE_RULES.items():
        if host.endswith("." + domain.lower()):
            return rule
    return {}
