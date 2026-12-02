"""Compare observed product names without synthesizing missing text."""
import re
import unicodedata


def product_key(value):
    return "".join(unicodedata.normalize("NFKC", value).casefold().split())


def extended_name(base, candidates):
    """Use a longer observation only when the matching observations agree."""
    prefix = product_key(base)
    matches = [(key, value) for value in candidates if (key := product_key(value)).startswith(prefix)
               and len(key) > len(prefix)]
    if matches:
        longest, value = max(matches)
        if all(longest.startswith(key) for key, _ in matches):
            return value
    return base


def needs_product_name(title):
    value = unicodedata.normalize("NFKC", title or "").strip()
    return not value or value.count("(") > value.count(")") or bool(re.search(r"(?:…|\.{3})$", value))
