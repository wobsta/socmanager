import secrets

_LOWER = "abcdefghijkmnopqrstuvwxyz"
_UPPER = "ABCDEFGHJKLMNPQRSTUVWXYZ"
_DIGITS = "23456789"
_ALPHANUM = _LOWER + _UPPER + _DIGITS


def generate() -> str:
    return f"{secrets.randbelow(10000):04d}"


def generate_alphanumeric() -> str:
    while True:
        chars = [secrets.choice(_ALPHANUM) for _ in range(4)]
        if (
            any(c in _LOWER for c in chars)
            and any(c in _UPPER for c in chars)
            and any(c in _DIGITS for c in chars)
        ):
            return "".join(chars)
