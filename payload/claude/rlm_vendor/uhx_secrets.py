"""What looks like a secret: one rule for the host (journal, kept outputs) and the kernel (state(), snapshots).

Known limits: a short or word-like password is recognised by its variable's name only, and a secret under a neutral name
only by its form (sk-, ghp_, AKIA, JWT, private key).
"""
import re

# Values that follow a secret's name, and keys known by their prefix.
SECRET = re.compile(r"""(?i)((?:pass(?:word|wd|phrase)?|secret|token|api[_-]?key|access[_-]?key)\w*["']?(?:\s*[=:]\s*|(?<=password)\s+|(?<=token)\s+(?=\S{20}))["']?"""
                    r"""|bearer\s+|authorization:\s*(?:basic\s+)?)(?!bearer\b)([^\s"'&;|]{6,})|\b(?:sk|pk|rk)-[\w-]{16,}|\bgh[pousr]_\w{16,}|\bAKIA\w{12,}|\beyJ[\w-]{16,}\.[\w.-]+""")

# Names of variables, dict keys and environment variables that hold one.
_NAME = re.compile(r"(?i)(?:^|_)pass(?:phrase)?(?:$|_|\d)|password|passwd|secret|token|api_?key|access_?key|private_?key")
# In a pickle, the byte before a string is its length, which may look like a letter: \x8c, C and z announce it.
_KEYS = re.compile(rb"(?s)(?:(?<![A-Za-z0-9_-])|(?<=[\x8cCzZ].))(?:(?:sk|pk|rk)-(?=[\w-]*\d)[\w-]{16,}|gh[pousr]_\w{16,}|AKIA\w{12,}|eyJ[\w-]{16,}\.[\w.-]+)"
                   rb"|-----BEGIN [A-Z ]*PRIVATE KEY-----")
_WORDS = ("pass", "secret", "token", "key", "bearer", "authorization", "sk-", "pk-", "rk-", "gh", "akia", "eyj")  # one per way SECRET can match
_KEY_STARTS = (b"sk-", b"pk-", b"rk-", b"ghp_", b"gho_", b"ghu_", b"ghs_", b"ghr_", b"AKIA", b"eyJ", b"-----BEGIN ")


def masked(text: str) -> str:
    return SECRET.sub(lambda m: f"{m[1] or ''}***", text)


def _random(value: str) -> bool:
    """Made by a machine: `token = get_token(x)` in a source file must stay readable, and "hello" must not count as a key."""
    return (12 <= len(value) <= 10_000 and re.fullmatch(r"[\w+/=.~-]+", value) is not None and value[0] not in "/.~"
            and any(c.isdigit() for c in value) and any(c.isalpha() for c in value))


def masked_keys(text: str) -> tuple[str, int]:
    """Only what is surely a key, in a text to be read again exactly; and how many were masked."""
    low = text.lower()
    if not any(word in low for word in _WORDS):  # most outputs: 10x faster than the regex
        return text, 0
    count = 0

    def hide(m):
        nonlocal count
        if not _random(m[2] or m[0]):
            return m[0]
        count += 1
        return f"{m[1] or ''}***"
    return SECRET.sub(hide, text), count


def find(ns: dict, environ) -> tuple[set[int], set[bytes]]:
    """(ids of the variables that are secrets by their name, values to look for in everything else)."""
    ids, values = set(), set()

    def look(name, value, depth) -> bool:
        if isinstance(value, dict):
            if depth and len(value) <= 1000:
                for k, v in list(value.items()):
                    look(k, v, depth - 1)
            return False
        if not isinstance(name, str) or not isinstance(value, (str, bytes)) or len(value) < 6 or not _NAME.search(name):
            return False
        text = value if isinstance(value, str) else value.decode("latin-1")
        if _random(text.strip()):
            values.add(text.strip().encode("utf-8", "replace"))
        return True

    for name, value in list(ns.items()):
        if look(name, value, 3):
            ids.add(id(value))
    for name, value in environ.items():
        look(name, value, 0)
    return ids, values


def holds(blob, values: set[bytes]) -> bool:
    if any(v in blob for v in values):
        return True
    for start in _KEY_STARTS:  # the regex runs only where one of these is found: ~9 ms per MB, mostly these searches
        at = blob.find(start)
        while at >= 0:
            if _KEYS.match(blob, at):
                return True
            at = blob.find(start, at + 1)
    return False
