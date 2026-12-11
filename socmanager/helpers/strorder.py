"""Lexicographical ASCII order-key helpers for custom list ordering in SQLAlchemy models."""

import random

KEY_CHARS = "".join(chr(i) for i in range(33, 127))
MIDDLE_CHAR = KEY_CHARS[len(KEY_CHARS) // 2]
KEY_CHAR_INDEX = {c: i for i, c in enumerate(KEY_CHARS)}


def init_key() -> str:
    return MIDDLE_CHAR


def before_key(key: str) -> str:
    new_key: list[str] = []
    for i, c in enumerate(key):
        if c != KEY_CHARS[0] and (i == len(key) - 1 or not random.randint(0, len(key))):
            new_key.append(KEY_CHARS[KEY_CHAR_INDEX[c] - 1])
            if i == len(key) - 1:
                new_key.append(MIDDLE_CHAR)
            break
        new_key.append(c)
    else:
        raise RuntimeError(f"could not insert a key before '{key}'")
    result = "".join(new_key)
    assert result < key
    return result


def after_key(key: str) -> str:
    new_key: list[str] = []
    for c in key:
        if c != KEY_CHARS[-1] and not random.randint(0, len(key)):
            new_key.append(KEY_CHARS[KEY_CHAR_INDEX[c] + 1])
            break
        new_key.append(c)
    else:
        new_key.append(MIDDLE_CHAR)
    result = "".join(new_key)
    assert key < result
    return result


def middle_key(key1: str, key2: str) -> str:
    assert key1 < key2
    new_key: list[str] = []
    for i, (c1, c2) in enumerate(zip(key1, key2)):
        if c1 == c2:
            new_key.append(c1)
        elif KEY_CHAR_INDEX[c1] + 1 == KEY_CHAR_INDEX[c2]:
            new_key.append(c1)
            new_key.extend(after_key(key1[i + 1 :]))
            break
        else:
            new_key.append(KEY_CHARS[(KEY_CHAR_INDEX[c1] + KEY_CHAR_INDEX[c2]) // 2])
            break
    else:
        if len(key1) > len(key2):
            new_key.extend(after_key(key1[len(key2) :]))
        elif len(key2) > len(key1):
            new_key.extend(before_key(key2[len(key1) :]))
        else:
            raise RuntimeError("identical keys?!")
    result = "".join(new_key)
    assert key1 < result < key2
    return result


def insert(container: object, pos: int, item: object) -> None:
    list_order_name = f"{container.__class__.__name__.lower()}_order"
    items_name = f"{item.__class__.__name__.lower()}s"
    items = getattr(container, items_name)
    if items:
        if pos == 0:
            setattr(item, list_order_name, before_key(getattr(items[0], list_order_name)))
        elif pos >= len(items):
            setattr(item, list_order_name, after_key(getattr(items[-1], list_order_name)))
        else:
            setattr(
                item,
                list_order_name,
                middle_key(
                    getattr(items[pos - 1], list_order_name),
                    getattr(items[pos], list_order_name),
                ),
            )
    else:
        setattr(item, list_order_name, init_key())
    items.insert(pos, item)


def append(container: object, item: object) -> None:
    list_order_name = f"{container.__class__.__name__.lower()}_order"
    items_name = f"{item.__class__.__name__.lower()}s"
    items = getattr(container, items_name)
    if items:
        setattr(item, list_order_name, after_key(getattr(items[-1], list_order_name)))
    else:
        setattr(item, list_order_name, init_key())
    items.append(item)
