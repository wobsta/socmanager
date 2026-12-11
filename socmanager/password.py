import hashlib
import hmac
import os

SCRYPT_N = 16384
SCRYPT_R = 8
SCRYPT_P = 1
SCRYPT_DKLEN = 32


def hash_password_scrypt(raw_password: str) -> tuple[str, str]:
    salt_bytes = os.urandom(16)
    dk = hashlib.scrypt(
        raw_password.encode("utf-8"),
        salt=salt_bytes,
        n=SCRYPT_N,
        r=SCRYPT_R,
        p=SCRYPT_P,
        dklen=SCRYPT_DKLEN,
    )
    return salt_bytes.hex(), f"scrypt${SCRYPT_N}${SCRYPT_R}${SCRYPT_P}${dk.hex()}"


def hash_password_legacy_md5(raw_password: str) -> tuple[str, str]:
    salt_hex = os.urandom(16).hex()
    digest = hashlib.md5(f"{salt_hex}{raw_password}".encode("utf-8")).hexdigest()
    return salt_hex, digest


def hash_password_for_storage(
    raw_password: str, *, use_scrypt: bool = False
) -> tuple[str, str]:
    if use_scrypt:
        return hash_password_scrypt(raw_password)
    return hash_password_legacy_md5(raw_password)


def verify_password(
    raw_password: str, salt: str | None, stored_passwd: str | None
) -> tuple[bool, bool]:
    """Verify password against scrypt or legacy MD5.

    Returns (is_valid, needs_scrypt_upgrade).
    """
    if not salt or not stored_passwd:
        return False, False

    if stored_passwd.startswith("scrypt$"):
        parts = stored_passwd.split("$")
        if len(parts) != 5:
            return False, False
        try:
            n, r, p = int(parts[1]), int(parts[2]), int(parts[3])
            expected = bytes.fromhex(parts[4])
            salt_bytes = bytes.fromhex(salt)
        except ValueError:
            return False, False
        dk = hashlib.scrypt(
            raw_password.encode("utf-8"),
            salt=salt_bytes,
            n=n,
            r=r,
            p=p,
            dklen=len(expected),
        )
        return hmac.compare_digest(dk, expected), False

    legacy_digest = hashlib.md5(
        f"{salt}{raw_password}".encode("utf-8")
    ).hexdigest()
    if hmac.compare_digest(legacy_digest, stored_passwd):
        return True, True
    return False, False
