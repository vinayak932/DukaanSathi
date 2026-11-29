import os
from dotenv import load_dotenv

load_dotenv()


class Config:

    SECRET_KEY = (
        os.getenv("SECRET_KEY")
        or os.getenv("FLASK_SECRET_KEY")
        or os.getenv("GNANI_API_KEY")
        or "temporary-development-secret-key"
    )

    SQLALCHEMY_DATABASE_URI = os.getenv(
        "DATABASE_URL",
        "sqlite:///dukaansathi.db"
    )

    SQLALCHEMY_TRACK_MODIFICATIONS = False
