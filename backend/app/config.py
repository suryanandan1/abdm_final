"""
All settings of the backend.

Every setting below has a default. To change one, put it in backend/.env in capitals,
for example:   JWT_SECRET=...   or   OCR_SPACE_API_KEY=...

Other files use it like this:
    from app.config import settings
    settings.database_url
"""
from pathlib import Path

from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

BACKEND_DIR = Path(__file__).resolve().parent.parent   # the backend/ folder
DATABASE_DIR = BACKEND_DIR.parent / "database"         # the database/ folder next to it


def split_list(text: str) -> list[str]:
    """Turn "a, b,,c" into ["a", "b", "c"]: split on commas, trim spaces, drop empty items."""
    return [item.strip() for item in text.split(",") if item.strip()]


class Settings(BaseSettings):
    # Read values from backend/.env; ignore unknown names in it
    model_config = SettingsConfigDict(env_file=BACKEND_DIR / ".env", extra="ignore")

    # --- Database ---
    database_url: str = f"sqlite:///{(DATABASE_DIR / 'hospital.db').as_posix()}"

    # --- Sign-in ---
    jwt_secret: str                      # required: a long random text used to sign sign-in tokens
    jwt_expire_minutes: int = 480        # a sign-in lasts at most 8 hours
    session_idle_minutes: int = 30       # signed out after 30 minutes without activity
    cookie_secure: bool = True
    password_scrypt_n: int = 2**15       # how much work it takes to hash a password
    cors_origins: str = "http://localhost:5173,http://127.0.0.1:5173"  # frontends allowed to call the API

    # --- First hospital and its administrator (used by init_db.py) ---
    hospital_name: str = "City General Hospital"
    hospital_code: str = "CGH"
    admin_username: str = "admin"
    admin_password: str | None = None

    # --- Document OCR (OCR.space) ---
    ocr_space_api_key: str | None = None  # free key: https://ocr.space/ocrapi (1 MB / 3 PDF pages)
    ocr_space_url: str = "https://api.ocr.space/parse/image"
    ocr_space_engine: int = 3             # best for handwriting; retried with engine 2 on failure
    ocr_space_max_kb: int = 1000          # larger images are compressed to fit
    upload_dir: Path = BACKEND_DIR / "uploads"
    max_upload_mb: int = 20

    # --- FHIR validation ---
    fhir_validator_jar: Path = BACKEND_DIR / "tools" / "validator_cli.jar"
    java_path: str | None = None
    fhir_tx_server: str = "https://tx.fhir.org"

    # --- ABDM ---
    abdm_hip_id: str | None = None
    abdm_hiu_id: str | None = None
    allow_staff_consent_simulation: bool = False  # only the patient may give/deny/revoke consent
    record_sealing_key: str | None = None          # encrypts records received from other hospitals
    record_sealing_old_keys: str = ""              # earlier keys, comma separated (after changing the key)

    # --- Checks that run when the settings are loaded ---

    @field_validator("jwt_secret")
    @classmethod
    def _jwt_secret(cls, v: str) -> str:
        if len(v) < 32:
            raise ValueError("JWT_SECRET must be at least 32 characters")
        if v.startswith("change-me"):
            raise ValueError("JWT_SECRET still has the example value from .env.example; generate a new one")
        return v

    @field_validator("record_sealing_key")
    @classmethod
    def _sealing_key(cls, v: str | None) -> str | None:
        if v is None or not v.strip():
            return None
        if len(v) < 32:
            raise ValueError("RECORD_SEALING_KEY must be at least 32 characters")
        return v

    @field_validator("password_scrypt_n")
    @classmethod
    def _scrypt_n(cls, v: int) -> int:
        # v & (v - 1) is 0 only for powers of two (16384, 32768, ...)
        if v < 2**14 or v & (v - 1):
            raise ValueError("PASSWORD_SCRYPT_N must be a power of two, at least 16384")
        return v

    # --- Comma-separated settings as lists ---

    @property
    def record_sealing_old_key_list(self) -> list[str]:
        return split_list(self.record_sealing_old_keys)

    @property
    def cors_origin_list(self) -> list[str]:
        return split_list(self.cors_origins)


settings = Settings()
