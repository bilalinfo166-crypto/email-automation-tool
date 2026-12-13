"""Auto-update flow test — asal data kharab kiye baghair, temp folder mein."""
import io
import sys
import zipfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import updater


def _make_zip(files: dict) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        for name, content in files.items():
            z.writestr(f"email-automation-tool-main/{name}", content)
    return buf.getvalue()


def _fake_install(tmp: Path) -> Path:
    (tmp / "app").mkdir(parents=True)
    (tmp / "app" / "main.py").write_text("OLD CODE")
    (tmp / "warmwire.html").write_text("OLD HTML")
    (tmp / ".env").write_text("FERNET_KEY=secret-mera-data")
    (tmp / "credentials.json").write_text('{"mera": "data"}')
    (tmp / "warmwire.db").write_text("DATABASE-DATA")
    return tmp


def test_update_preserves_data_and_backs_up(tmp_path):
    root = _fake_install(tmp_path)
    z = _make_zip({
        "app/main.py": "NEW CODE",
        "warmwire.html": "NEW HTML",
        "app/updater.py": "UPDATER",
        ".env": "FERNET_KEY=overwrite-try",
        "warmwire.db": "overwrite-try",
        "credentials.json": "overwrite-try",
    })
    res = updater.apply_update(root=root, zip_bytes=z, latest_full="abc1234deadbeef")
    assert res["updated"] is True
    assert (root / "app" / "main.py").read_text() == "NEW CODE"
    assert (root / "warmwire.html").read_text() == "NEW HTML"
    # Bilal ka data bilkul mehfooz
    assert (root / ".env").read_text() == "FERNET_KEY=secret-mera-data"
    assert (root / "warmwire.db").read_text() == "DATABASE-DATA"
    assert (root / "credentials.json").read_text() == '{"mera": "data"}'
    # Backup bana aur us mein purana code hai
    backup = Path(res["backup"])
    assert (backup / "app" / "main.py").read_text() == "OLD CODE"


def test_bad_zip_touches_nothing(tmp_path):
    root = _fake_install(tmp_path)
    z = _make_zip({"random.txt": "ye WarmWire nahi"})
    try:
        updater.apply_update(root=root, zip_bytes=z, latest_full="abc1234deadbeef")
        assert False, "bad zip par error aana chahiye tha"
    except Exception:
        pass
    assert (root / "app" / "main.py").read_text() == "OLD CODE"
    assert (root / ".env").read_text() == "FERNET_KEY=secret-mera-data"


def test_protected_paths():
    assert updater._is_protected(Path(".env"))
    assert updater._is_protected(Path("warmwire.db"))
    assert updater._is_protected(Path("backups/x.py"))
    assert not updater._is_protected(Path("app/main.py"))
    assert not updater._is_protected(Path("warmwire.html"))
