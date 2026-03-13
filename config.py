import os
import json
from dotenv import load_dotenv

load_dotenv()


class Config:
    # --------------------------------------------------
    # FLASK
    # --------------------------------------------------
    SECRET_KEY = os.getenv("SECRET_KEY", "dev-secret")
    DEBUG = os.getenv("FLASK_DEBUG", "0") == "1"
    ENV = os.getenv("FLASK_ENV", "production")

    # --------------------------------------------------
    # DATA / PATHS
    # --------------------------------------------------
    BASE_DIR = os.path.abspath(os.path.dirname(__file__))
    DATA_DIR = os.getenv("DATA_DIR", os.path.join(BASE_DIR, "data"))

    # --------------------------------------------------
    # DATABASE (MySQL)
    # --------------------------------------------------
    DB_USER = os.getenv("DB_USER", "root")
    DB_PASSWORD = os.getenv("DB_PASSWORD", "")
    DB_HOST = os.getenv("DB_HOST", "localhost")
    DB_PORT = os.getenv("DB_PORT", "3306")
    DB_NAME = os.getenv("DB_NAME", "toast_db")

    SQLALCHEMY_DATABASE_URI = (
        f"mysql+pymysql://{DB_USER}:{DB_PASSWORD}"
        f"@{DB_HOST}:{DB_PORT}/{DB_NAME}"
    )

    SQLALCHEMY_TRACK_MODIFICATIONS = False

    # --------------------------------------------------
    # TOAST API
    # --------------------------------------------------
    HOSTNAME = os.getenv("HOSTNAME", "https://ws-api.toasttab.com")
    CLIENT_ID = os.getenv("CLIENT_ID")
    CLIENT_SECRET = os.getenv("CLIENT_SECRET")
    DEFAULT_GUID = os.getenv("DEFAULT_GUID")

    if not CLIENT_ID or not CLIENT_SECRET:
        raise RuntimeError("Toast CLIENT_ID and CLIENT_SECRET must be set in .env")

    # --------------------------------------------------
    # RESTAURANTS (JSON DICT)
    # --------------------------------------------------
    RESTAURANTS = {}

    _raw_restaurants = os.getenv("RESTAURANTS", "").strip()

    if _raw_restaurants:
        try:
            parsed = json.loads(_raw_restaurants)
            if not isinstance(parsed, dict):
                raise ValueError("RESTAURANTS must be a JSON object (dictionary).")
            RESTAURANTS = parsed
        except json.JSONDecodeError as e:
            raise RuntimeError(f"Invalid JSON in RESTAURANTS env var: {e}")
    else:
        raise RuntimeError("RESTAURANTS environment variable is required.")