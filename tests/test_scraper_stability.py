import os
import sys
import time
from pathlib import Path

os.environ.setdefault("DATABASE_URL", "sqlite:////tmp/warmwire-test.db")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.domain_filters import filter_free_blog_domains, is_free_blog_domain
from app import blog_research, scraper, scraper_jobs, seo_finder


def test_free_blog_filter_exact_suffixes_only():
    blocked = [
        "blogspot.com", "myblog.blogspot.com", "www.myblog.blogspot.com",
        "https://myblog.blogspot.com/post", "wordpress.com",
        "myblog.wordpress.com", "https://www.myblog.wordpress.com/about",
        "info@myblog.blogspot.com", "hello@myblog.wordpress.com",
    ]
    allowed = [
        "example.com", "blog.example.com", "blogspot.example.com",
        "wordpress.example.com", "notblogspot.com", "mywordpress.com",
        "example.wordpress.org", "techbullion.com",
    ]
    assert all(is_free_blog_domain(x) for x in blocked)
    assert not any(is_free_blog_domain(x) for x in allowed)
    kept, skipped = filter_free_blog_domains(blocked[:2] + allowed[:2])
    assert kept == allowed[:2]
    assert skipped == blocked[:2]


def test_every_scraper_entrypoint_skips_free_blogs_without_network(monkeypatch):
    def forbidden(*args, **kwargs):
        raise AssertionError("free blog site par network request nahi jani chahiye")

    monkeypatch.setattr(scraper, "_get2", forbidden)
    for domain in ("x.blogspot.com", "x.wordpress.com"):
        result = scraper.extract_domain(domain)
        assert result["status"] == "skipped_free_blog"
        assert result["contacts"] == []
        assert scraper_jobs.normalize_domain(domain) == ""
        assert seo_finder._skip(domain)
        assert blog_research._is_skip(domain)
        assert blog_research.check_site(domain)["reason"] == "free_blog_site"
        assert blog_research.research_site(domain) == []

    # Baqi custom domain filter se pass hota hai.
    assert scraper_jobs.normalize_domain("https://www.example.com/contact") == "example.com"
    assert not seo_finder._skip("example.com")
    assert not blog_research._is_skip("example.com")


def test_blog_precheck_returns_inside_browser_budget(monkeypatch):
    from app import crm_routes

    def slow_check(site):
        time.sleep(2)
        return {"ok": True, "reason": "looks_good", "hint": ""}

    monkeypatch.setattr(blog_research, "check_site", slow_check)
    # Route ka asal BUDGET frontend 20s abort se kam hona chahiye.
    source = Path(crm_routes.__file__).read_text()
    assert "BUDGET = 12" in source
    assert "BUDGET = 40" not in source

    started = time.monotonic()
    result = crm_routes.check_blog_sites("example.com,example.org")
    elapsed = time.monotonic() - started
    assert elapsed < 3
    assert result["total"] == 2


def test_seo_search_has_total_deadline(monkeypatch):
    calls = []

    class SlowResponse:
        status_code = 503
        text = ""

    def slow_post(*args, **kwargs):
        calls.append(kwargs["timeout"])
        time.sleep(0.05)
        return SlowResponse()

    monkeypatch.setattr(seo_finder.requests, "post", slow_post)
    started = time.monotonic()
    result = seo_finder.search_domains("seo", "London", deadline_seconds=0.12)
    assert time.monotonic() - started < 1
    assert result["domains"] == []
    assert calls and all(t[1] <= 7 for t in calls)


def test_frontend_polling_cannot_pile_up_or_die_on_one_slow_poll():
    html = (Path(__file__).resolve().parent.parent / "warmwire.html").read_text()
    assert "let _scrPollBusy=false" in html
    assert "if(!scrJobId||_scrPollBusy)return;" in html
    assert "timeoutMs:6000" in html
    assert "timeoutMs:8000" in html
    assert "live update dobara try kar raha hoon" in html
    assert "catch(e=>{clearInterval(scrTimer);document.getElementById('scrStatus')" not in html
    assert "timeoutMs:15000" in html  # blog check-sites, backend cap 12s


def test_deob_large_page_fast_and_obfuscation_kept():
    # Regression: "x at y dot com" regex ek bari page par ~2s CPU
    # leta tha; 8 workers par poora Client job jam ho jata tha.
    import time
    from app.scraper import _deob, _extract
    big = ("<html><body>" + "<p>some words at home dot com stuff</p>" * 4000
           + "<p>info [at] acme [dot] com</p></body></html>")
    t0 = time.time()
    out = _deob(big)
    assert time.time() - t0 < 1.0
    assert "info@acme.com" in out
    assert "info@acme.com" in _extract(
        "<p>Mail: info [at] acme [dot] com, sales at acme dot io</p>", "acme.com")
