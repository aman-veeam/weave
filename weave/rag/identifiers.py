"""Split code identifiers into words, so a keyword search for "restore pvc" finds `restorePvc` (RAG-PLAN A.6.2).

Postgres' `simple` full-text parser keeps `restorePvc` as the single lexeme `restorepvc`. We write our own text for a
second tsvector column: every identifier-like token as one lower-case word (separators removed, so `restore_pvc` and
`restorePvc` both become `restorepvc`), followed by its parts (`restore`, `pvc`). The same function expands the query,
so both sides speak the same vocabulary. Parts shorter than two characters are dropped: `k8s` stays `k8s` and does not
leave the noise words `k` and `8` in every Kubernetes chunk.
"""
import re

TOKEN = re.compile(r"[^\W_]+(?:[_-][^\W_]+)*")  # one identifier: letters and digits, joined by _ or -
# HTTPServer2 -> HTTP, Server, 2. Letters outside A-Z count as lower case, so other scripts stay whole words.
PIECE = re.compile(r"[A-Z]+(?=[A-Z][a-z])|[A-Z]?[^\W\dA-Z_]+|[A-Z]+|\d+")
MIN_PART = 2
# Question words carry no information about code, and in an OR search they match almost every chunk. Only the query
# side drops them: the chunks keep every word, so `is` or `the` stay searchable as identifiers inside code.
STOPWORDS = frozenset("a an and are as at be by can do does for from has have how i if in is it its my of on or our "
                      "should that the their there this to was we what when where which who why will with you your".split())


def split_identifier(token: str) -> list[str]:
    """Lower-case words inside one identifier: camelCase, PascalCase, snake_case, kebab-case, acronyms and digits."""
    return [p.lower() for p in PIECE.findall(token)]


def expand(token: str) -> list[str]:
    """The word for the whole token, then its parts (when it has more than one)."""
    parts = split_identifier(token)
    whole = "".join(parts)
    if len(parts) < 2:
        return [whole] if whole else []
    return [whole, *(p for p in parts if len(p) >= MIN_PART)]


def identifier_text(*texts: str) -> str:
    """Space-separated words for `to_tsvector('simple', ...)`: every identifier in the texts, whole and split."""
    return " ".join(w for text in texts for token in TOKEN.findall(text) for w in expand(token))


def query_terms(query: str) -> list[str]:
    """The distinct words a query searches for, in the same vocabulary as `identifier_text`, without question words."""
    return list(dict.fromkeys(w for token in TOKEN.findall(query) for w in expand(token) if w not in STOPWORDS))


def query_identifiers(query: str) -> list[str]:
    """The whole-token words of the query's compound identifiers (`AUTH_MAX_LOGIN_ATTEMPTS` -> `authmaxloginattempts`).
    A chunk holding one of them contains the identifier itself, not just its common parts (`auth`, `login`), so the
    keyword list ranks it first. Plain words are not compound and give nothing here."""
    return list(dict.fromkeys(w for token in TOKEN.findall(query)
                              if len(parts := split_identifier(token)) > 1 for w in ["".join(parts)]))
