from pathlib import Path
import sys


class DefaultConfig:
    BASE_DIR = Path(__file__).resolve().parent.parent
    DATABASE_URL = "postgresql+psycopg:///soc"
    INSTANCE_NAME = "soc"
    SECRET_KEY = "dev-insecure-secret-key"
    SOC_COOKIE_NAME = "soclogin"
    FROM_EMAIL = "info@schwaebischer-oratorienchor.de"
    DEV = True
    ADMIN_ONLY_LOGIN = True
    UPGRADE_LEGACY_PASSWORDS = False
    TICKET_SALE_OPEN = False
    SUBSCRIPTION_INITIAL = 50
    SUBSCRIPTION_ANNUAL = 20
    RECORDING_PRICE = 10
    PHOTO_PATH = BASE_DIR.parent / "photos"
    SPOOL_PATH = BASE_DIR.parent / "var" / "spool" / "socmanager"
    THUMB_PATH = SPOOL_PATH / "thumb"
    MID_PATH = SPOOL_PATH / "mid"
    TILE_PATH = SPOOL_PATH / "tiles"
    FACE_MODELS_PATH = (
        Path(sys.prefix).resolve().parent
        if sys.prefix != sys.base_prefix
        else BASE_DIR
    ) / "models"
    FACE_DET_THRESHOLD = 0.35
    FACE_ONNX_THREADS = 2
    THUMB_SIZE = 150
    MID_SIZE = 750
    TILE_SIZE = 256
    RECORDING_PATH = BASE_DIR.parent / "cds"
    HTPASSWD_BIN = "/usr/bin/htpasswd"
    SUBSCRIPTION_PASSWDFILE = SPOOL_PATH / "webdav-passwd"
    BANK_CLEANUP_RETENTION_DAYS = 14
    SEPA_CREDITOR_NAME = "Schwäbischer Oratorienchor e.V."
    SEPA_CREDITOR_IBAN = "DE14731500000030209605"
    SEPA_CREDITOR_BIC = "BYLADEM1MLM"
    SEPA_CREDITOR_ID = "DE95ZZZ00001496812"
