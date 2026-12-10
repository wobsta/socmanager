from pathlib import Path


class DefaultConfig:
    BASE_DIR = Path(__file__).resolve().parent.parent
    INSTANCE_NAME = "soc"
    SECRET_KEY = "dev-insecure-secret-key"
    SOC_COOKIE_NAME = "soclogin"
    FROM_EMAIL = "info@schwaebischer-oratorienchor.de"
    DEV = True
    TICKET_SALE_OPEN = False
