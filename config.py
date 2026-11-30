import os
from dotenv import load_dotenv

load_dotenv()


def _resolve_database_uri():
    raw_url = (os.getenv("DATABASE_URL") or "").strip()
    if not raw_url:
        return "sqlite:///dukaansathi.db"
    if raw_url.startswith("postgres://"):
        return "postgresql://" + raw_url[len("postgres://"):]
    return raw_url


class Config:

    SECRET_KEY = (
        os.getenv("SECRET_KEY")
        or os.getenv("FLASK_SECRET_KEY")
        or os.getenv("GNANI_API_KEY")
        or "temporary-development-secret-key"
    )

    SQLALCHEMY_DATABASE_URI = _resolve_database_uri()

    SQLALCHEMY_TRACK_MODIFICATIONS = False

    SQLALCHEMY_ENGINE_OPTIONS = (
        {"pool_pre_ping": True, "pool_recycle": 300}
        if SQLALCHEMY_DATABASE_URI.startswith("postgresql://")
        else {}
    )
