import configparser
import os
from pathlib import Path

from dotenv import load_dotenv
from fastapi.templating import Jinja2Templates

BASE_DIR = Path(__file__).resolve().parents[1]
FRONTEND_DIR = BASE_DIR / "ui"
templates = Jinja2Templates(directory=FRONTEND_DIR / "templates")

CONFIG_PATH = BASE_DIR / "config.ini"
load_dotenv(BASE_DIR / ".env")


def _load_config() -> configparser.ConfigParser:
    parser = configparser.ConfigParser()
    if not parser.read(CONFIG_PATH):
        raise RuntimeError(
            f"Missing {CONFIG_PATH}. Copy config.ini.example to config.ini and set the secrets."
        )
    return parser


_config = _load_config()

# The URL holds the database password, so it is never in source code
DATABASE_URL = os.getenv("DATABASE_URL") or _config.get("database", "url", fallback="")
if not DATABASE_URL:
    raise RuntimeError(
        f"Set [database] url in {CONFIG_PATH} (see config.ini.example) or the DATABASE_URL variable."
    )
DATABASE_URL_UNPOOLED = (
    os.getenv("DATABASE_URL_UNPOOLED")
    or _config.get("database", "unpooled_url", fallback="")
    or DATABASE_URL
)

# True when the site is served over HTTPS: the auth and CSRF cookies then carry the Secure flag
# and are never sent over plain HTTP. Leave it false for local development over http://.
COOKIE_SECURE = (
    os.getenv("SECURE_COOKIES") or _config.get("auth", "secure_cookies", fallback="false")
).strip().lower() in {"1", "true", "yes", "on"}

# Browser origins (scheme://host[:port]) that may open /ws besides the site's own address,
# for a reverse proxy that changes the Host header. Comma separated; usually empty.
WS_ALLOWED_ORIGINS = frozenset(
    origin.strip().lower().rstrip("/")
    for origin in (
        os.getenv("WS_ALLOWED_ORIGINS") or _config.get("auth", "ws_allowed_origins", fallback="")
    ).split(",")
    if origin.strip()
)

# Failed logins are counted per client IP and username; the limits apply within the window
LOGIN_MAX_FAILURES_PER_USER_AND_IP = 5
LOGIN_MAX_FAILURES_PER_IP = 20
LOGIN_FAILURE_WINDOW_SECONDS = 15 * 60

AUTH_COOKIE = "auth_token"
ACCESS_TOKEN_EXPIRE_SECONDS = 60 * 60 * 24  # 24 hours
# A cookie token with less than this left is replaced by a fresh one on the next page request
ACCESS_TOKEN_REFRESH_SECONDS = ACCESS_TOKEN_EXPIRE_SECONDS // 2
# Renewals stop this long after the real login, however active the user is
SESSION_MAX_SECONDS = 60 * 60 * 24 * 7  # 7 days

# to get new secret run: openssl rand -hex 22
SECRET_KEY = _config.get("auth", "secret_key")
ALGORITHM = "HS256"

# Signs the CSRF tokens. It must be the same across restarts and workers, or open forms break
CSRF_SECRET = os.getenv("CSRF_SECRET") or _config.get("auth", "csrf_secret", fallback="")
if not CSRF_SECRET:
    raise RuntimeError(
        f"Set [auth] csrf_secret in {CONFIG_PATH} (see config.ini.example) or the CSRF_SECRET variable."
    )
CSRF_COOKIE_SAMESITE = "lax"
CSRF_TOKEN_KEY = "csrf_token"
