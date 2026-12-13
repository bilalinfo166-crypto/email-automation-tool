"""WarmWire auto-update — Muse GitHub par push kare, tool khud update ho jaye.

Flow:
  1. Startup par (aur phir har 30 min) GitHub repo ke latest commit check hota hai.
  2. Naya version ho aur Auto-update ON ho to tool khud download karke
     files update kar deta hai, phir server restart ho jata hai aur browser
     page refresh karne par naya version nazar aata hai.
  3. Auto OFF ho to dashboard mein "Update available" banner aata hai,
     ek click par update ho jata hai.

Safety:
  - .env, credentials.json, database (*.db*) aur version/settings files
    kabhi overwrite nahi hoti — Bilal ka data hamesha mehfooz.
  - Update se pehle purani files ka backup backups/ folder mein banta hai.
  - Kuch fail ho jaye to backup se purana version wapas aa jata hai.
  - Download sirf isi repo se hota hai:
    github.com/bilalinfo166-crypto/email-automation-tool
"""
from __future__ import annotations

import io
import json
import os
import shutil
import sys
import threading
import time
import zipfile
from datetime import datetime, timezone
from pathlib import Path

import requests
from fastapi import APIRouter, HTTPException

REPO = "bilalinfo166-crypto/email-automation-tool"
BRANCH = "main"
API_LATEST = f"https://api.github.com/repos/{REPO}/commits/{BRANCH}"
ZIP_URL = f"https://codeload.github.com/{REPO}/zip/refs/heads/{BRANCH}"

ROOT = Path(__file__).resolve().parent.parent
VERSION_FILE = ROOT / ".warmwire_version.json"
SETTINGS_FILE = ROOT / ".warmwire_update.json"
BACKUP_DIR = ROOT / "backups"

# Ye cheezein update mein kabhi touch nahi hoti (Bilal ka asal data)
PROTECTED_NAMES = {".env", "credentials.json", ".warmwire_version.json",
                   ".warmwire_update.json"}
PROTECTED_SUFFIXES = (".db", ".db-wal", ".db-shm", ".db-journal", ".sqlite", ".sqlite3", ".sqlite-journal")
SKIP_DIRS = {".git", "__pycache__", "venv", ".venv", "backups", "screenshots",
             "node_modules", ".idea", ".vscode"}

_lock = threading.Lock()
_state = {
    "current": None,          # installed commit sha (short)
    "latest": None,           # GitHub par latest commit sha (short)
    "latest_full": None,
    "latest_message": "",
    "update_available": False,
    "auto": True,
    "checking": False,
    "updating": False,
    "last_checked": None,
    "last_result": "",
    "error": "",
}


# ---------------- settings / version files ----------------

def _read_json(path: Path) -> dict:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _write_json(path: Path, data: dict) -> None:
    path.write_text(json.dumps(data, indent=2), encoding="utf-8")


def load_settings() -> dict:
    s = _read_json(SETTINGS_FILE)
    return {"auto": bool(s.get("auto", True))}


def save_settings(auto: bool) -> None:
    _write_json(SETTINGS_FILE, {"auto": bool(auto)})
    _state["auto"] = bool(auto)


def current_version() -> str | None:
    v = _read_json(VERSION_FILE)
    return v.get("commit") or None


def _save_version(commit: str) -> None:
    _write_json(VERSION_FILE, {
        "commit": commit,
        "updated_at": datetime.now(timezone.utc).isoformat(),
    })
    _state["current"] = commit[:7] if commit else None


# ---------------- GitHub check ----------------

def check_for_update() -> dict:
    """GitHub par latest commit dekho aur installed version se compare karo."""
    with _lock:
        if _state["checking"]:
            return status()
        _state["checking"] = True
    try:
        r = requests.get(API_LATEST, timeout=15,
                         headers={"Accept": "application/vnd.github+json",
                                  "User-Agent": "WarmWire-Updater"})
        r.raise_for_status()
        data = r.json()
        latest_full = data.get("sha", "")
        message = (data.get("commit", {}).get("message", "") or "").split("\n")[0]
        cur = current_version()
        _state.update({
            "current": cur[:7] if cur else None,
            "latest": latest_full[:7] if latest_full else None,
            "latest_full": latest_full,
            "latest_message": message,
            # Pehli dafa version file na ho to bhi update available samjho,
            # taake purani copy ek click mein latest par aa jaye.
            "update_available": bool(latest_full) and cur != latest_full,
            "auto": load_settings()["auto"],
            "last_checked": datetime.now(timezone.utc).isoformat(),
            "error": "",
        })
    except Exception as e:
        _state["error"] = f"Update check fail: {e}"
    finally:
        _state["checking"] = False
    return status()


def status() -> dict:
    cur = current_version()
    return {
        "current": cur[:7] if cur else _state["current"],
        "latest": _state["latest"],
        "latest_message": _state["latest_message"],
        "update_available": _state["update_available"],
        "auto": load_settings()["auto"],
        "checking": _state["checking"],
        "updating": _state["updating"],
        "last_checked": _state["last_checked"],
        "last_result": _state["last_result"],
        "error": _state["error"],
        "repo": REPO,
    }


# ---------------- download + apply ----------------

def _is_protected(rel: Path) -> bool:
    if rel.is_absolute() or ".." in rel.parts:
        return True
    if any(part in SKIP_DIRS for part in rel.parts):
        return True
    low = rel.name.lower()
    if rel.name in PROTECTED_NAMES or low.startswith(".env"):
        return True
    if low.endswith(PROTECTED_SUFFIXES):
        return True
    return False


def _safe_rel(name: str, prefix: str) -> Path | None:
    raw = name[len(prefix):] if name.startswith(prefix) else name
    raw = raw.replace("\\", "/").strip("/")
    if not raw:
        return None
    rel = Path(raw)
    if rel.is_absolute() or ".." in rel.parts or ":" in rel.parts[0]:
        return None
    return rel


def _download_zip() -> zipfile.ZipFile:
    r = requests.get(ZIP_URL, timeout=120,
                     headers={"User-Agent": "WarmWire-Updater"})
    r.raise_for_status()
    return zipfile.ZipFile(io.BytesIO(r.content))


def apply_update(root: Path = ROOT, zip_bytes: bytes | None = None,
                 latest_full: str | None = None) -> dict:
    """Latest code download karke files update karo.

    root / zip_bytes test ke liye diye ja sakte hain taake asal data
    kharab kiye baghair poora flow test ho sake.
    """
    with _lock:
        if _state["updating"]:
            raise HTTPException(409, "Update pehle se chal raha hai.")
        _state["updating"] = True
    backup_path: Path | None = None
    changed: list[Path] = []
    try:
        if latest_full is None:
            check_for_update()
            latest_full = _state["latest_full"]
            if not latest_full:
                raise RuntimeError(_state["error"] or "Latest version nahi mila.")
            if not _state["update_available"]:
                return {"ok": True, "updated": False,
                        "message": "Tool pehle se latest hai."}

        zf = (zipfile.ZipFile(io.BytesIO(zip_bytes)) if zip_bytes is not None
              else _download_zip())

        # Zip ke andar ek top folder hota hai: email-automation-tool-main/...
        names = [n for n in zf.namelist() if not n.endswith("/")]
        if not names:
            raise RuntimeError("Download khaali aya.")
        prefix = names[0].split("/")[0] + "/"
        entries = []
        for n in names:
            rel = _safe_rel(n, prefix)
            if rel is None:
                raise RuntimeError("Download mein unsafe path mila, update rok diya.")
            if _is_protected(rel):
                continue
            entries.append((n, rel))

        # Sanity: asal tool ki files honi chahiye, warna kuch touch na karo
        rels = {str(r).replace("\\", "/") for _, r in entries}
        if "app/main.py" not in rels or "warmwire.html" not in rels:
            raise RuntimeError("Download mein WarmWire ki files nahi mili, update rok diya.")

        # 1) Backup — jo files badlengi unki purani copy
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
        backup_path = root / "backups" / f"backup-{stamp}"
        backup_path.mkdir(parents=True, exist_ok=True)
        for _, rel in entries:
            src = root / rel
            if src.exists():
                dst = backup_path / rel
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src, dst)

        # Manifest: rollback par nayi files delete aur stale files restore ho sakain
        existing = {rel for _, rel in entries if (root / rel).exists()}
        new_files = [rel for _, rel in entries if rel not in existing]
        # Repo se delete hui purani code files stale na rahen. Sirf managed
        # areas (app/, tests/, root code files) check hote hain, user data nahi.
        incoming = {str(rel).replace("\\", "/") for _, rel in entries}
        stale = []
        for base in (root / "app", root / "tests"):
            if base.exists():
                for f in base.rglob("*"):
                    if f.is_file():
                        rel = f.relative_to(root)
                        if not _is_protected(rel) and str(rel).replace("\\", "/") not in incoming:
                            stale.append(rel)
        for f in root.glob("*"):
            if f.is_file() and f.suffix.lower() in (".py", ".html", ".md", ".txt", ".bat"):
                rel = f.relative_to(root)
                if not _is_protected(rel) and str(rel) not in incoming:
                    stale.append(rel)
        for rel in stale:
            src = root / rel
            dst = backup_path / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)
        (backup_path / "_warmwire_manifest.json").write_text(json.dumps({
            "new_files": [str(x) for x in new_files],
            "stale_files": [str(x) for x in stale],
        }, indent=2), encoding="utf-8")

        # 2) Nayi files likho (protected cheezein upar hi skip ho gayi)
        for name, rel in entries:
            dst = root / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            data = zf.read(name)
            tmp = dst.with_suffix(dst.suffix + ".wwtmp")
            tmp.write_bytes(data)
            os.replace(tmp, dst)
            changed.append(rel)

        for rel in stale:
            try:
                (root / rel).unlink()
                changed.append(rel)
            except FileNotFoundError:
                pass

        # 3) Version record (root asal tool ho tabhi)
        if root == ROOT:
            _save_version(latest_full)
        _state.update({
            "update_available": False,
            "current": latest_full[:7],
            "last_result": f"Update ho gaya ({latest_full[:7]}), "
                           f"{len(changed)} files update huin.",
            "error": "",
        })
        return {"ok": True, "updated": True, "commit": latest_full[:7],
                "files": len(changed), "backup": str(backup_path),
                "needs_restart": True,
                "message": "Update ho gaya. Server restart hoga, phir page refresh karo."}
    except HTTPException:
        raise
    except Exception as e:
        # Rollback — backup se purani files wapas
        rolled = 0
        if backup_path and backup_path.exists():
            manifest = {}
            try:
                manifest = json.loads((backup_path / "_warmwire_manifest.json").read_text(encoding="utf-8"))
            except Exception:
                pass
            new_set = {Path(x) for x in manifest.get("new_files", [])}
            for rel in changed:
                old = backup_path / rel
                try:
                    if rel in new_set:
                        (root / rel).unlink(missing_ok=True)
                        rolled += 1
                    elif old.exists():
                        (root / rel).parent.mkdir(parents=True, exist_ok=True)
                        shutil.copy2(old, root / rel)
                        rolled += 1
                except Exception:
                    pass
        _state["error"] = f"Update fail: {e}"
        _state["last_result"] = (f"Update fail ho gaya, purana version wapas "
                                 f"laga diya ({rolled} files).")
        raise HTTPException(500, _state["last_result"] + f" Wajah: {e}")
    finally:
        _state["updating"] = False


def restart_server() -> None:
    """Server ko naye code ke saath dobara chalao."""
    port = os.getenv("PORT", "8000")
    time.sleep(0.6)  # response browser tak pohanch jaye
    os.chdir(ROOT)
    os.execv(sys.executable,
             [sys.executable, "-m", "uvicorn", "app.main:app",
              "--host", "127.0.0.1", "--port", port])


# ---------------- background auto-check ----------------

def _auto_loop():
    time.sleep(5)  # dashboard pehle load ho jaye
    while True:
        try:
            st = check_for_update()
            if st["update_available"] and load_settings()["auto"]:
                print(f"[Updater] Naya version {st['latest']} mila, auto-update chal raha hai...")
                result = apply_update()
                if result.get("updated"):
                    print("[Updater] Update ho gaya, server restart ho raha hai...")
                    restart_server()
                    return
        except Exception as e:
            print(f"[Updater] Auto-update warning: {e}")
        time.sleep(30 * 60)  # har 30 minute dobara check


def start_background():
    if os.environ.get("WARMWIRE_NO_AUTOUPDATE") == "1":
        print("[Updater] Auto-update band hai (WARMWIRE_NO_AUTOUPDATE=1).")
        return
    _state["auto"] = load_settings()["auto"]
    cur = current_version()
    _state["current"] = cur[:7] if cur else None
    threading.Thread(target=_auto_loop, daemon=True).start()
    print("[Updater] Auto-update check on hai (startup + har 30 min).")


# ---------------- API ----------------

router = APIRouter(prefix="/update", tags=["update"])


@router.get("/status")
def update_status():
    return status()


@router.post("/check")
def update_check():
    return check_for_update()


@router.post("/apply")
def update_apply():
    return apply_update()


@router.post("/settings")
def update_settings(data: dict):
    save_settings(bool(data.get("auto", True)))
    return status()


@router.post("/restart")
def update_restart():
    threading.Thread(target=restart_server, daemon=True).start()
    return {"ok": True, "message": "Server restart ho raha hai, 5 second baad page refresh karo."}
