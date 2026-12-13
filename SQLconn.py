from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.ext.declarative import declarative_base
from urllib.parse import urlsplit, urlunsplit
import os
from dotenv import load_dotenv

_env_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "Credentials", ".env")
load_dotenv(dotenv_path=_env_path if os.path.exists(_env_path) else None)


def _use_installed_driver(url: str) -> str:
    """SQLAlchemy 2.1 reads postgresql:// as psycopg 3. This image installs psycopg2."""
    parts = urlsplit(url)
    if parts.scheme in ("postgres", "postgresql"):
        parts = parts._replace(scheme="postgresql+psycopg2")
        return urlunsplit(parts)
    return url


def _rewrite_database_url(url: str) -> str:
    """Override host/port from env so Docker can reach host Postgres without touching secrets."""
    if not url:
        return url
    host = os.getenv("DATABASE_HOST")
    port = os.getenv("DATABASE_PORT")
    if not host and not port:
        return _use_installed_driver(url)
    parts = urlsplit(url)
    hostname = host or parts.hostname or "localhost"
    port_val = port or (str(parts.port) if parts.port else None)
    netloc = f"{hostname}:{port_val}" if port_val else hostname
    if parts.username is not None:
        userinfo = parts.username
        if parts.password is not None:
            userinfo += f":{parts.password}"
        netloc = f"{userinfo}@{netloc}"
    return _use_installed_driver(urlunsplit((parts.scheme, netloc, parts.path, parts.query, parts.fragment)))


DATABASE_URL = _rewrite_database_url(os.getenv("DATABASE_URL"))
POOL_SIZE = int(os.getenv("DB_POOL_SIZE", "5"))
MAX_OVERFLOW = int(os.getenv("DB_MAX_OVERFLOW", "5"))

engine = create_engine(
    DATABASE_URL,
    pool_size=POOL_SIZE,
    max_overflow=MAX_OVERFLOW,
    pool_recycle=1800,
    pool_pre_ping=True
)
SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
Base = declarative_base()

def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
