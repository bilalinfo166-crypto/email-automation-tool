import os, sys
from pathlib import Path
os.environ.setdefault("DATABASE_URL", "sqlite:////tmp/ww-blog-import.db")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import blog_research as b


def test_sponsored_link_is_prospect(monkeypatch):
    html = ("<html><body><article><div class='entry-content'>"
            "<p><a rel='sponsored nofollow' href='https://client-one.com/page'>x</a></p>"
            "</div></article></body></html>")
    monkeypatch.setattr(b, "_fetch_status", lambda url, timeout=12: (html, 200))
    b._wp_content.clear(); b._confirmed_dates.clear(); b._listing_articles.clear()
    b.set_source_sites(["example-blog.com"])
    links, reason = b._extract_external_links(
        "https://example-blog.com/some-article-slug", b.date_window("1m"))
    # date nahi hai aur listing se bhi nahi -> no_date; confirmed kar ke dekho
    assert reason == "no_date"
    b._confirmed_dates["https://example-blog.com/some-article-slug"] = True
    links, reason = b._extract_external_links(
        "https://example-blog.com/some-article-slug", b.date_window("1m"))
    assert reason == "ok"
    assert links[0][0] == "client-one.com"


def test_wp_discover_exact_window(monkeypatch):
    calls = []
    def fake(url, params=None, timeout=20):
        calls.append(params)
        if params["page"] > 1:
            return []
        return [{"link": "https://blog.example.com/post-one/",
                 "date_gmt": "2026-12-10T10:00:00",
                 "content": {"rendered": "<p><a href='https://buyer.com/'>b</a></p>"}}]
    monkeypatch.setattr(b, "_wp_get_json", fake)
    b._wp_content.clear()
    out = b._wp_discover("blog.example.com",
                         b.date_window("custom:2026-12-01:2026-12-13"), 150)
    assert len(out) == 1
    assert calls[0]["after"] == "2026-12-01T00:00:00"
    assert calls[0]["before"] == "2026-12-13T23:59:59"
    assert "https://blog.example.com/post-one" in b._wp_content


def test_date_from_html_time_in_article():
    html = ("<html><body><article><time datetime='2026-12-12T09:00:00'>Dec 12</time>"
            "<p>text</p></article></body></html>")
    d = b._date_from_html(html)
    assert d is not None and d.strftime("%Y-%m-%d") == "2026-12-12"


def test_blocked_falls_back_to_wp_slug(monkeypatch):
    monkeypatch.setattr(b, "_fetch_status", lambda url, timeout=12: (None, 403))
    monkeypatch.setattr(b, "_wp_by_slug", lambda url: (
        "2026-12-12T10:00:00",
        "<p><a href='https://paid-client.com/x'>x</a></p>"))
    b._wp_content.clear(); b.set_source_sites(["blocked-blog.com"])
    links, reason = b._extract_external_links(
        "https://blocked-blog.com/guest-post-article", b.date_window("1m"))
    assert reason == "ok" and links[0][0] == "paid-client.com"


def test_extract_obfuscated_emails():
    from app.scraper import _extract
    html = ("info [at] acme [dot] com sales(at)beta.io "
            "hello at gamma dot org contact@delta.com")
    got = _extract(html)
    assert "info@acme.com" in got
    assert "sales@beta.io" in got
    assert "hello@gamma.org" in got
    assert "contact@delta.com" in got


def test_email_extract_new_methods():
    from app import scraper
    html = """
    <script>var e='info'+'@'+'acme-widgets.com';</script>
    <span data-user="sales" data-domain="beta-tools.io"></span>
    <p>moc.elpmaxe-ton@olleh</p>
    <p>hello@newbrand.agency and team@shop.example-store</p>
    """
    found = scraper._extract(html)
    assert "info@acme-widgets.com" in found
    assert "sales@beta-tools.io" in found
    assert "hello@newbrand.agency" in found


def test_valid_tld_new_gtld():
    from app import scraper
    assert scraper._valid_tld("brand.photography")
    assert scraper._valid_tld("brand.solutions")
    assert not scraper._valid_tld("brand.can")
