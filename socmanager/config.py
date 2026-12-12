from pathlib import Path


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
    RECORDING_PATH = BASE_DIR.parent / "cds"
    HTPASSWD_BIN = "/usr/bin/htpasswd"
    SUBSCRIPTION_PASSWDFILE = (
        BASE_DIR.parent / "var" / "spool" / "socmanager" / "webdav-passwd"
    )
    BANK_CLEANUP_RETENTION_DAYS = 14
    SEPA_CREDITOR_NAME = "Schwäbischer Oratorienchor e.V."
    SEPA_CREDITOR_IBAN = "DE14731500000030209605"
    SEPA_CREDITOR_BIC = "BYLADEM1MLM"
    SEPA_CREDITOR_ID = "DE95ZZZ00001496812"
