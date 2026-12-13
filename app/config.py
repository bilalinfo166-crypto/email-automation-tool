"""Loads configuration from the .env file."""
import os
from dotenv import load_dotenv

load_dotenv()


class Settings:
    DATABASE_URL = os.getenv("DATABASE_URL", "sqlite:///./warmwire.db")
    GOOGLE_CLIENT_SECRETS = os.getenv("GOOGLE_CLIENT_SECRETS", "credentials.json")
    OAUTH_REDIRECT_URI = os.getenv(
        "OAUTH_REDIRECT_URI", "http://localhost:8000/auth/google/callback"
    )
    FERNET_KEY = os.getenv("FERNET_KEY", "")
    SENDING_DOMAIN = os.getenv("SENDING_DOMAIN", "").strip().lower()
    FRONTEND_ORIGIN = os.getenv("FRONTEND_ORIGIN", "*")
    # Public base URL used inside emails for unsubscribe + open-tracking links.
    # For real recipients this MUST be a public address (deployed domain or an
    # ngrok tunnel), NOT 127.0.0.1 — otherwise the link points at the
    # recipient's own machine and does nothing. Defaults to localhost for local
    # testing. Set PUBLIC_URL in .env, e.g. PUBLIC_URL=https://mail.uplyncio.com
    PUBLIC_URL = os.getenv("PUBLIC_URL", "http://127.0.0.1:8000").rstrip("/")

    # OAuth scopes: send email + read (read is used later for warmup)
    SCOPES = [
        "https://www.googleapis.com/auth/gmail.send",
        "https://www.googleapis.com/auth/gmail.readonly",
        # needed to attach our outreach labels to sent mail
        "https://www.googleapis.com/auth/gmail.modify",
    ]


settings = Settings()

if not settings.FERNET_KEY:
    # Fresh copy (ZIP download) mein .env nahi hota — tool rukna nahi
    # chahiye. Khud key bana kar .env mein save kar do taake agli dafa
    # wahi key use ho aur saved sender passwords decrypt hote rahen.
    # NOTE: purani database ho lekin .env kho gaya ho to nayi key purane
    # encrypted passwords nahi khol sakegi — .env kabhi delete mat karo.
    from pathlib import Path
    from cryptography.fernet import Fernet
    settings.FERNET_KEY = Fernet.generate_key().decode()
    try:
        env_path = Path(__file__).resolve().parent.parent / ".env"
        existing = env_path.read_text(encoding="utf-8") if env_path.exists() else ""
        if "FERNET_KEY=" not in existing:
            with env_path.open("a", encoding="utf-8") as fh:
                if existing and not existing.endswith("\n"):
                    fh.write("\n")
                fh.write(f"FERNET_KEY={settings.FERNET_KEY}\n")
        print("[Config] .env mein FERNET_KEY khud bana kar save kar diya.")
    except Exception as exc:
        print(f"[Config] FERNET_KEY save nahi ho saka ({exc}); temporary key use ho rahi hai.")
