"""V129: compare a name printed on an SAT score report with Hollihop and MakonBook names.

Score reports print Latin names ("Aziza Karimova"); Hollihop and MakonBook may hold the same
person in Cyrillic, in another order ("Каримова Азиза") or in another spelling
("Karimova Azizakhon", "Rustamov Jasur Ulug'bek o'g'li"). Names are reduced to sets of
Latin tokens and compared order-free, with a little fuzziness for spelling variants.
"""
from __future__ import annotations

import re
import unicodedata
from difflib import SequenceMatcher

_CYRILLIC = {
    "а": "a", "б": "b", "в": "v", "г": "g", "ғ": "g", "д": "d", "е": "e", "ё": "yo", "ж": "j", "з": "z",
    "и": "i", "й": "y", "к": "k", "қ": "q", "л": "l", "м": "m", "н": "n", "о": "o", "п": "p", "р": "r",
    "с": "s", "т": "t", "у": "u", "ў": "o", "ф": "f", "х": "x", "ҳ": "h", "ц": "ts", "ч": "ch", "ш": "sh",
    "щ": "sh", "ъ": "", "ы": "i", "ь": "", "э": "e", "ю": "yu", "я": "ya",
}
# Spelling variants that mean the same sound.
_VARIANTS = (("kh", "x"), ("dzh", "j"), ("dj", "j"), ("iy", "i"), ("yy", "y"), ("ii", "i"), ("aa", "a"), ("ee", "e"))
# Patronymic / honorific parts that are often present on one side only.
_DROP = {"ogli", "ugli", "oglu", "qizi", "kizi", "kyzy", "uly", "ovich", "ovna", "evich", "evna"}


def _latin(text):
    text = unicodedata.normalize("NFKC", str(text or "")).lower()
    text = "".join(_CYRILLIC.get(ch, ch) for ch in text)
    text = re.sub(r"[ʻʼ'`’‘]", "", text)  # o'g'li, G'ulom
    text = unicodedata.normalize("NFKD", text)
    text = "".join(ch for ch in text if not unicodedata.combining(ch))
    for old, new in _VARIANTS:
        text = text.replace(old, new)
    return text


def tokens(name):
    """A set of comparable Latin tokens: "Каримова Азиза" -> {"karimova", "aziza"}."""
    parts = re.findall(r"[a-z]+", _latin(name))
    return {p for p in parts if len(p) > 1 and p not in _DROP}


def normalized(name):
    return " ".join(sorted(tokens(name)))


def _token_score(a, b):
    if a == b:
        return 1.0
    short, long_ = (a, b) if len(a) <= len(b) else (b, a)
    if long_ == short + "a":  # Karimov / Karimova, Aziz / Aziza: brother and sister, not a spelling
        return 0.0
    if len(short) >= 4 and long_.startswith(short) and len(long_) - len(short) >= 3:  # Aziza / Azizaxon
        return 0.95
    return SequenceMatcher(None, a, b).ratio()


def similarity(name_a, name_b):
    """0..1: how sure we are that two names are the same person (needs two matching tokens)."""
    a, b = tokens(name_a), tokens(name_b)
    if len(a) < 2 or len(b) < 2:
        return 0.0
    small, large = (a, b) if len(a) <= len(b) else (b, a)
    best = sorted((max(_token_score(x, y) for y in large) for x in small), reverse=True)
    top_two = best[:2]
    return min(top_two) if len(top_two) == 2 else 0.0


MATCH = 0.86       # both main tokens at least this close
MARGIN = 0.04      # the winner must beat the next different person by this much


def best_match(name, candidates):
    """candidates: iterable of (key, display_name). Returns (key, score, ambiguous)."""
    scored = {}
    for key, display in candidates:
        score = similarity(name, display)
        if score > scored.get(key, 0.0):
            scored[key] = score
    ranked = sorted(scored.items(), key=lambda item: item[1], reverse=True)
    if not ranked or ranked[0][1] < MATCH:
        return None, (ranked[0][1] if ranked else 0.0), False
    if len(ranked) > 1 and ranked[1][1] >= MATCH and ranked[0][1] - ranked[1][1] < MARGIN:
        return None, ranked[0][1], True
    return ranked[0][0], ranked[0][1], False


def split_caption_names(caption):
    """'Aziz Karimov, Dilnoza Yusupova' / one name per line / 'Aziz Karimov va Dilnoza' -> list of names."""
    text = str(caption or "")
    text = re.sub(r"#\w+", " ", text)  # hashtags are not names
    parts = re.split(r"[,;\n/|+]|\s(?:и|va|and|&)\s", text)
    return [" ".join(p.split()) for p in parts if len(tokens(p)) >= 2]


def name_matches(query, name):
    """Search: every word of the query starts a word of the name, in any script ("bek oli" ~ "Олимов Бекзод")."""
    wanted = [w for w in re.findall(r"[a-z]+", _latin(query)) if w]
    if not wanted:
        return False
    have = re.findall(r"[a-z]+", _latin(name))
    return all(any(token.startswith(word) for token in have) for word in wanted)
