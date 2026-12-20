"""Name normalisation and similarity, as a screening vendor would do it.

Normalisation: lower case, diacritics and special letters folded, punctuation
removed, common transliteration digraphs canonicalised, repeated letters
collapsed. Similarity: exact token-set match = 1.0; one name's tokens a strict
subset of the other's (a dropped middle name) = 0.95; otherwise a token
alignment: each token pairs with its most similar token in the other name, pairs
under Jaro-Winkler 0.85 count as zero, and the sum is divided by the longer
name's token count.
"""

from __future__ import annotations

import re
import unicodedata
from functools import lru_cache

__all__ = [
    "SUBSET_SCORE",
    "best_similarity",
    "canonical_forms",
    "canonical_name",
    "canonical_tokens",
    "jaro_winkler",
    "name_similarity",
]

SUBSET_SCORE = 0.95
TOKEN_MATCH_MIN = 0.85

_SPECIAL = str.maketrans(
    {
        "ø": "o",
        "æ": "ae",
        "œ": "oe",
        "ß": "ss",
        "đ": "d",
        "ð": "d",
        "ł": "l",
        "þ": "th",
        "ı": "i",
    }
)

# Applied in order to each token. Every rule maps a variant spelling to one
# canonical spelling, so "Wolkanov"/"Volkanov" or "Yousef"/"Iusef" compare equal.
_DIGRAPHS: tuple[tuple[str, str], ...] = (
    ("sch", "sh"),
    ("tch", "ch"),
    ("kh", "h"),
    ("ph", "f"),
    ("ck", "k"),
    ("ou", "u"),
    ("ee", "i"),
    ("oo", "u"),
    ("w", "v"),
    ("y", "i"),
    ("q", "k"),
)

_PUNCT_DELETE = re.compile(r"[\-'’`.]")
_NON_ALNUM = re.compile(r"[^a-z0-9 ]+")
_REPEATS = re.compile(r"(.)\1+")


def _fold(text: str) -> str:
    text = text.lower().translate(_SPECIAL)
    decomposed = unicodedata.normalize("NFKD", text)
    return "".join(ch for ch in decomposed if not unicodedata.combining(ch))


def _canon_token(token: str) -> str:
    for src, dst in _DIGRAPHS:
        token = token.replace(src, dst)
    return _REPEATS.sub(r"\1", token)


def canonical_tokens(name: str, *, split_hyphens: bool = False) -> list[str]:
    """Canonical tokens of a name, in written order.

    Hyphens and apostrophes are deleted ("Al-Rashuf" -> "alrashuf"), or with
    ``split_hyphens`` turned into token breaks ("al", "rashuf").
    """
    return list(_canonical_tokens(name, split_hyphens))


@lru_cache(maxsize=1 << 16)
def _canonical_tokens(name: str, split_hyphens: bool) -> tuple[str, ...]:
    # Memoised: every case builds fresh mock sources, which re-index the whole world.
    text = _fold(name)
    if split_hyphens:
        text = re.sub(r"[\-'’`]", " ", text)
    text = _NON_ALNUM.sub(" ", _PUNCT_DELETE.sub("", text))
    return tuple(_canon_token(t) for t in text.split() if t)


def canonical_forms(name: str) -> list[list[str]]:
    """One or two tokenisations: hyphens deleted, and (if different) hyphens split."""
    joined = canonical_tokens(name)
    split = canonical_tokens(name, split_hyphens=True)
    return [joined] if split == joined else [joined, split]


def best_similarity(forms_a: list[list[str]], forms_b: list[list[str]]) -> float:
    """Best ``name_similarity`` over every pair of tokenisations."""
    return max(name_similarity(a, b) for a in forms_a for b in forms_b)


def canonical_name(name: str) -> str:
    """Canonical form, order-independent (tokens sorted)."""
    return " ".join(sorted(canonical_tokens(name)))


def jaro_winkler(s1: str, s2: str, prefix_scale: float = 0.1) -> float:
    if s1 == s2:
        return 1.0
    l1, l2 = len(s1), len(s2)
    if not l1 or not l2:
        return 0.0
    window = max(0, max(l1, l2) // 2 - 1)
    m1 = [False] * l1
    m2 = [False] * l2
    matches = 0
    for i, ch in enumerate(s1):
        lo, hi = max(0, i - window), min(i + window + 1, l2)
        for j in range(lo, hi):
            if not m2[j] and s2[j] == ch:
                m1[i] = m2[j] = True
                matches += 1
                break
    if not matches:
        return 0.0
    half_transpositions = 0
    k = 0
    for i in range(l1):
        if m1[i]:
            while not m2[k]:
                k += 1
            if s1[i] != s2[k]:
                half_transpositions += 1
            k += 1
    t = half_transpositions / 2
    jaro = (matches / l1 + matches / l2 + (matches - t) / matches) / 3
    prefix = 0
    for a, b in zip(s1[:4], s2[:4], strict=False):
        if a != b:
            break
        prefix += 1
    return jaro + prefix * prefix_scale * (1 - jaro)


def name_similarity(a: list[str] | str, b: list[str] | str) -> float:
    """Similarity in 0..1 between two names (or their canonical token lists)."""
    ta = canonical_tokens(a) if isinstance(a, str) else a
    tb = canonical_tokens(b) if isinstance(b, str) else b
    if not ta or not tb:
        return 0.0
    if sorted(ta) == sorted(tb) or "".join(ta) == "".join(tb):
        return 1.0
    sa, sb = set(ta), set(tb)
    small, big = (sa, sb) if len(sa) <= len(sb) else (sb, sa)
    if len(small) >= 2 and small < big:
        return SUBSET_SCORE
    # Token alignment: each token of the shorter name takes its best unused partner
    # in the longer name; a pair counts only if Jaro-Winkler >= TOKEN_MATCH_MIN.
    # The sum is divided by the longer name's token count, so a shared first name
    # alone scores 0.5 for two-token names.
    short, long_ = (ta, tb) if len(ta) <= len(tb) else (tb, ta)
    used: set[int] = set()
    total = 0.0
    for t in short:
        best, best_j = 0.0, -1
        for j, u in enumerate(long_):
            if j in used:
                continue
            s = jaro_winkler(t, u)
            if s > best:
                best, best_j = s, j
        if best >= TOKEN_MATCH_MIN:
            total += best
            used.add(best_j)
    return total / len(long_)
