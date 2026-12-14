"""Shared domain filters for every WarmWire scraper.

Bilal's rule: free Blogspot and WordPress.com sites are never checked.
Only those hosted suffixes are blocked here; lookalike/custom domains such
as ``blogspot.example.com`` or ``mywordpress.com`` remain eligible.
"""
from urllib.parse import urlparse

FREE_BLOG_SUFFIXES = ("blogspot.com", "wordpress.com")


def domain_host(value) -> str:
    """Return a normalized hostname from a domain, URL, or email address."""
    raw = str(value or "").strip().lower()
    if not raw:
        return ""
    if "@" in raw and "://" not in raw:
        raw = raw.rsplit("@", 1)[-1]
    parsed = urlparse(raw if "://" in raw else "//" + raw)
    host = (parsed.hostname or "").strip().rstrip(".")
    if host.startswith("www."):
        host = host[4:]
    return host


def is_free_blog_domain(value) -> bool:
    """True for blogspot.com/wordpress.com and every subdomain of them."""
    host = domain_host(value)
    return any(host == suffix or host.endswith("." + suffix)
               for suffix in FREE_BLOG_SUFFIXES)


def filter_free_blog_domains(values):
    """Split values into (kept, skipped), preserving order."""
    kept, skipped = [], []
    for value in values or []:
        (skipped if is_free_blog_domain(value) else kept).append(value)
    return kept, skipped
