import io, os, sys, zipfile
from pathlib import Path
os.environ.setdefault("DATABASE_URL", "sqlite:////tmp/ww-audit-import.db")
if not os.environ.get("FERNET_KEY"):
    from cryptography.fernet import Fernet
    os.environ["FERNET_KEY"] = Fernet.generate_key().decode()
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import updater
from app.scraper import _extract
from app.blog_research import date_window, _parse_date


def _zip(files):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        for name, content in files.items():
            z.writestr(f"email-automation-tool-main/{name}", content)
    return buf.getvalue()


def _install(tmp):
    (tmp / "app").mkdir(parents=True)
    (tmp / "app" / "main.py").write_text("OLD")
    (tmp / "warmwire.html").write_text("OLD HTML")
    return tmp


def test_updater_protected_and_zip_slip(tmp_path):
    assert updater._is_protected(Path(".env.local"))
    assert updater._is_protected(Path("warmwire.db-journal"))
    root = _install(tmp_path)
    z = _zip({"app/main.py": "NEW", "warmwire.html": "NEW", "../evil.py": "x"})
    try:
        updater.apply_update(root=root, zip_bytes=z, latest_full="abc1234deadbeef")
        assert False
    except Exception:
        pass
    assert not (tmp_path.parent / "evil.py").exists()
    assert (root / "app" / "main.py").read_text() == "OLD"


def test_updater_stale_deleted_and_rollback_new_file(tmp_path):
    root = _install(tmp_path)
    (root / "app" / "stale_old.py").write_text("STALE")
    z = _zip({"app/main.py": "NEW", "warmwire.html": "NEW HTML"})
    updater.apply_update(root=root, zip_bytes=z, latest_full="abc1234deadbeef")
    assert not (root / "app" / "stale_old.py").exists()

    root2 = _install(tmp_path / "second")
    (root2 / "app" / "blocker").write_text("file not dir")
    z2 = _zip({"app/main.py": "NEW2", "warmwire.html": "NEW2",
               "app/newfile.py": "NEWFILE", "app/blocker/x.py": "boom"})
    try:
        updater.apply_update(root=root2, zip_bytes=z2, latest_full="def5678deadbeef")
        assert False
    except Exception:
        pass
    assert (root2 / "app" / "main.py").read_text() == "OLD"
    assert not (root2 / "app" / "newfile.py").exists()


def test_scraper_real_emails_long_tlds():
    got = _extract("info@acme.photography info@acme.construction email@acme.com user@acme.com info@acme.museum info@acme.restaurant")
    assert {"info@acme.photography", "info@acme.construction", "email@acme.com",
            "user@acme.com", "info@acme.museum", "info@acme.restaurant"} <= got


def test_blog_exact_date_range():
    start, end = date_window("custom:2026-12-01:2026-12-13")
    assert start.isoformat() == "2026-12-01T00:00:00"
    assert end.isoformat() == "2026-12-13T23:59:59"
    assert _parse_date("2026-12-13T23:30:00+05:00").isoformat() == "2026-12-13T18:30:00"
    try:
        date_window("custom:bad:2026-12-13")
        assert False
    except ValueError:
        pass


def test_frontend_contracts():
    html = (Path(__file__).resolve().parent.parent / "warmwire.html").read_text()
    assert "mode:apiMode()" in html
    assert r"getElementById(\'modesSec\')" not in html
    assert "document.getElementById('landing')" in html


def test_campaign_cap_suppression_isolation_release(tmp_path, monkeypatch):
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from app.database import Base, Sender
    from app.crm_models import Campaign, OutreachEntry, Suppression
    from app import send_engine, security, email_verify

    engine = create_engine(f"sqlite:///{tmp_path/'t.db'}", connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine, autoflush=False, autocommit=False)
    db = Session()
    pw = security.encrypt("app-password")
    db.add_all([
        Sender(email="active@example.com", name="Active", mode="vendor", method="app_password", app_password=pw, daily_cap=2, status="warmed", warmup=False, warmup_day=30),
        Sender(email="paused@example.com", name="Paused", mode="vendor", method="app_password", app_password=pw, daily_cap=100, status="paused"),
        Sender(email="client@example.com", name="Client", mode="client", method="app_password", app_password=pw, daily_cap=100, status="warmed"),
    ])
    camp = Campaign(name="Audit", mode="vendor", status="ready", total_target=2)
    db.add(camp); db.flush()
    db.add(Suppression(email="stop@vendor-one.com", reason="unsubscribe"))
    for i, email in enumerate(["stop@vendor-one.com", "a@vendor-two.com", "b@vendor-three.com", "c@vendor-four.com"]):
        db.add(OutreachEntry(mode="vendor", campaign_id=0, email=email, domain=email.split("@")[1], status="pending"))
    db.add(OutreachEntry(mode="client", campaign_id=0, email="x@client-one.com", domain="client-one.com", status="pending"))
    db.commit(); camp_id = camp.id; db.close()

    calls = []
    monkeypatch.setattr(send_engine, "SessionLocal", Session)
    monkeypatch.setattr(send_engine, "send_via_smtp", lambda **kw: calls.append(kw) or {"message_id": f"<{len(calls)}@test>"})
    monkeypatch.setattr(email_verify, "quick_verify", lambda email: (True, "ok"))
    res = send_engine.start_campaign_send(campaign_id=camp_id, mode="vendor", delay_seconds=1, min_delay=1, max_delay=1, total_target=2)
    assert not res.get("error")
    send_engine._send_threads[camp_id].join(timeout=20)

    db = Session()
    assert len(calls) == 2
    assert db.query(Sender).filter_by(email="active@example.com").one().sent_today == 2
    assert db.query(Sender).filter_by(email="paused@example.com").one().sent_today == 0
    assert db.query(Sender).filter_by(email="client@example.com").one().sent_today == 0
    assert db.query(OutreachEntry).filter_by(email="stop@vendor-one.com").one().status == "unsubscribed"
    client = db.query(OutreachEntry).filter_by(mode="client").one()
    assert client.status == "pending" and client.campaign_id == 0
    leftover = db.query(OutreachEntry).filter(OutreachEntry.mode == "vendor", OutreachEntry.status == "pending").all()
    assert leftover and all(e.campaign_id == 0 for e in leftover)
    assert db.get(Campaign, camp_id).status == "completed"
    db.close()
