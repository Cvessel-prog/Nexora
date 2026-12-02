"""Lightweight local memory search for the NEXORA Vault.

A small, dependency-free ranker for the MCP ``search_memory`` surface.  It keeps
the local-first promise: no vector database, no embedding model, no network, no
extra index — just BM25 over the Markdown memories already on disk, with a
conservative English stemmer, CJK bigram recall, near-duplicate suppression, and
a curated English/中文 term bridge.

The design is adapted from the open-source ``protect-context`` recall module
(MIT), reworked for NEXORA's Markdown Vault and its ``ai_access`` boundary:

* Scoring runs **only on an already access-trimmed view**.  Callers pass the text
  a client is allowed to receive (full body for ``allowed``, the explicit
  summary for ``summary-only``).  A ``denied`` / ``local-only`` body never enters
  this module, so hidden text cannot influence a ranking.  This mirrors the
  MCP rule that a summary-only row is searched only through its exposed summary.
* The returned shape is decided by the caller; this module only orders rows.

Everything here is pure, deterministic, and platform-independent so it can be
unit-tested on any host and reused by future local surfaces (for example a Web
search box).  Arithmetic is kept in integer thousandths, mirroring the reference
implementation so scores are stable and testable to the unit.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path

# ---------------------------------------------------------------------------
# Constants (kept aligned with protect-context so behaviour is comparable)
# ---------------------------------------------------------------------------

K1_MILLI = 1500          # BM25 term-frequency saturation
B_MILLI = 750            # BM25 length normalisation
TRANSLATION_WEIGHT_MILLI = 600   # a glossary-bridged hit is a weaker signal

# Near-duplicate tiers (dedup).
COSINE_MILLI = 900       # candidate similarity floor (IDF-weighted cosine)
MIN_SHARED = 2           # below this many shared tokens, cosine is noise
VETO_DF = 2              # a token in <= this many docs is "discriminating"

# Field weights: a subject hit is a deliberate topic signal, the body next.
SUBJECT_WEIGHT = 4
BODY_WEIGHT = 2

MAX_KEYWORDS = 12
QUERY_CAP = 500

_STOPWORDS = frozenset(
    (
        "a", "an", "and", "any", "are", "as", "at", "be", "been", "before",
        "being", "but", "by", "can", "could", "did", "do", "does", "doing",
        "done", "for", "from", "get", "gets", "got", "had", "has", "have",
        "how", "i", "if", "in", "into", "is", "it", "its", "just", "me",
        "more", "most", "my", "no", "not", "now", "of", "on", "once", "only",
        "or", "other", "our", "out", "over", "own", "same", "she", "should",
        "so", "some", "such", "than", "that", "the", "their", "them", "then",
        "there", "these", "they", "this", "those", "through", "to", "too",
        "under", "until", "up", "very", "was", "we", "were", "what", "when",
        "where", "which", "while", "who", "whom", "why", "will", "with",
        "would", "you", "your",
        # 常见中文虚词/助词（单字，避免无意义命中；实词不在此列）
        "的", "了", "和", "是", "在", "我", "你", "他", "她", "它", "我们",
        "你们", "他们", "这", "那", "有", "就", "也", "都", "而", "与", "及",
        "或", "但", "如果", "因为", "所以", "一个", "什么", "怎么", "如何",
    )
)

_CJK_RANGES = (
    (0x3400, 0x4DBF),    # CJK 扩展 A
    (0x4E00, 0x9FFF),    # 基本区
    (0xF900, 0xFAFF),    # 兼容表意
    (0x20000, 0x2A6DF),  # 扩展 B
)

_WORD_RE = re.compile(r"[A-Za-z0-9]+")


# ---------------------------------------------------------------------------
# Tokens
# ---------------------------------------------------------------------------


def _is_cjk(char: str) -> bool:
    code = ord(char)
    return any(low <= code <= high for low, high in _CJK_RANGES)


def _cjk_bigrams(run: str) -> list[str]:
    return [run[i : i + 2] for i in range(len(run) - 1)]


def raw_tokens(text: str) -> list[str]:
    """Split into lowercase word tokens and CJK bigrams.

    ASCII runs are merged into whole words (``mem-2026-`` and ``ev-0007``
    survive); a CJK run is kept whole *and* expanded into bigrams so an
    unsegmented sentence can be matched both by its full run and by adjacent
    pairs.
    """
    if not text:
        return []
    tokens: list[str] = []
    ascii_buf: list[str] = []
    cjk_buf: list[str] = []

    def flush_ascii() -> None:
        if ascii_buf:
            tokens.append("".join(ascii_buf))
            ascii_buf.clear()

    def flush_cjk() -> None:
        if cjk_buf:
            run = "".join(cjk_buf)
            tokens.append(run)
            tokens.extend(_cjk_bigrams(run))
            cjk_buf.clear()

    for char in text.lower():
        if _is_cjk(char):
            flush_ascii()
            cjk_buf.append(char)
        elif char.isalnum() and char.isascii():
            flush_cjk()
            ascii_buf.append(char)
        else:
            flush_ascii()
            flush_cjk()
    flush_ascii()
    flush_cjk()
    return tokens


def tokens(text: str) -> list[str]:
    """Searchable tokens: raw tokens minus stopwords and single ASCII noise."""
    out: list[str] = []
    for token in raw_tokens(text):
        if token in _STOPWORDS:
            continue
        if token.isascii() and len(token) < 2:
            continue
        out.append(token)
    return out


def count_tokens(text: str) -> int:
    """BM25 document length, counted the same way ``tokens`` splits."""
    return len(tokens(text))


# ---------------------------------------------------------------------------
# Conservative English stemmer (adapted from protect-context stem.py, MIT)
# ---------------------------------------------------------------------------

MIN_STEM = 4
_VOWELS = frozenset("aeiou")


def _is_consonant(word: str, index: int) -> bool:
    char = word[index]
    if char in _VOWELS:
        return False
    if char != "y":
        return True
    return index == 0 or not _is_consonant(word, index - 1)


def _doubled_final(word: str) -> bool:
    return len(word) >= 2 and word[-1] == word[-2] and _is_consonant(word, len(word) - 1)


def _cvc(word: str) -> bool:
    if len(word) < 3:
        return False
    return (
        _is_consonant(word, len(word) - 3)
        and not _is_consonant(word, len(word) - 2)
        and _is_consonant(word, len(word) - 1)
        and word[-1] not in "wxy"
    )


def _valid_stem(word: str) -> bool:
    return len(word) >= 2 and any(char in _VOWELS for char in word)


def _after_inflection(word: str) -> str:
    collapse = word[-1] not in "lsz" or len(word) > 5
    if _doubled_final(word) and collapse and len(word) > 3:
        return word[:-1]
    if _cvc(word):
        return word + "e"
    return word


def stem(token: str) -> str:
    """Conservative English suffix stemmer; never mangles non-ASCII tokens.

    ``Retrieving`` -> ``retriev``, ``decisions`` -> ``decision``.  A token that
    is not all ASCII letters is returned unchanged, so a CJK run or ``ev-0007``
    is never altered.
    """
    if not isinstance(token, str):
        return ""
    word = token.strip().lower()
    if len(word) < MIN_STEM or not word.isascii() or not word.isalpha():
        return word

    if (word.endswith("ies") or word.endswith("ied")) and len(word) > 4:
        word = word[:-3] + "y"
    elif word.endswith(("sses", "xes", "zes", "ches", "shes")):
        word = word[:-2]
    elif word.endswith("s") and not word.endswith(("ss", "us", "is")):
        word = word[:-1]

    if word.endswith("ing") and len(word) >= MIN_STEM + 2:
        word = _after_inflection(word[:-3])
    elif word.endswith("ed") and len(word) >= MIN_STEM + 1:
        word = _after_inflection(word[:-2])

    if word.endswith("est") and len(word) > 6:
        word = word[:-3]
    elif word.endswith("er") and len(word) > 6:
        word = word[:-2]
    if word.endswith("ly") and len(word) > MIN_STEM + 1:
        word = word[:-2]
    if word.endswith("al") and len(word) > 7:
        word = word[:-2]

    if word.endswith("e") and len(word) > MIN_STEM:
        word = word[:-1]

    return word if _valid_stem(word) else token.strip().lower()


# ---------------------------------------------------------------------------
# Curated English/中文 term bridge (glossary)
# ---------------------------------------------------------------------------

_CURATED_PATH = Path(__file__).with_name("curated_terms.tsv")
_MIN_BRIDGE_CHARS = 2


@lru_cache(maxsize=1)
def _curated_pairs() -> tuple[tuple[str, str], ...]:
    """(english, 中文) curated pairs, parsed once per process.

    A missing or unreadable file degrades gracefully to an empty bridge: recall
    still works, it just loses the cross-lingual hint.
    """
    try:
        text = _CURATED_PATH.read_text(encoding="utf-8")
    except OSError:
        return ()
    pairs: list[tuple[str, str]] = []
    for raw in text.splitlines():
        line = raw.strip()
        # The header block contains explanatory comments with tabs; skip any
        # comment line whole rather than treating it as a pair.
        if not line or line.startswith("#"):
            continue
        english, _, chinese = line.partition("\t")
        english, chinese = english.strip(), chinese.strip()
        if english and chinese:
            pairs.append((english.casefold(), chinese))
    return tuple(pairs)


def _is_ascii_term(term: str) -> bool:
    return term.isascii()


def _ascii_keyword_matches_english(keyword: str, entry: str) -> bool:
    """ASCII query against an english-side entry: word-start or shared stem."""
    keyword = keyword.casefold()
    entry = entry.casefold()
    start = 0
    while True:
        idx = entry.find(keyword, start)
        if idx < 0:
            break
        if idx == 0 or not entry[idx - 1].isalnum():
            return True
        start = idx + 1
    stemmed_entry = stem(entry)
    return stemmed_entry != "" and stemmed_entry == stem(keyword)


def _cjk_keyword_matches_chinese(keyword: str, entry: str) -> bool:
    """CJK query against a 中文-side entry: substring in either direction.

    Chinese has no word starts, and a shorter query (``生产``) should reach a
    more specific term (``生产库``) and vice versa.
    """
    keyword = keyword.casefold()
    entry = entry.casefold()
    if not keyword or not entry:
        return False
    return keyword in entry or entry in keyword


def translations(keyword: str) -> tuple[str, ...]:
    """Curated counterparts of ``keyword`` in the other language.

    Symmetric: ``生产库`` -> ``production database``/``production`` and
    ``deploy`` -> ``部署``.  An ASCII keyword matches english-side entries; a
    CJK keyword matches 中文-side entries.  The keyword itself is never
    returned, so a case-only pair cannot self-match.
    """
    folded = keyword.casefold().strip()
    if len(folded) < _MIN_BRIDGE_CHARS:
        return ()
    keyword_is_ascii = _is_ascii_term(keyword)
    seen = {folded}
    found: list[str] = []
    for english, chinese in _curated_pairs():
        if keyword_is_ascii:
            if not _ascii_keyword_matches_english(keyword, english):
                continue
            candidate = chinese
        else:
            if not _cjk_keyword_matches_chinese(keyword, chinese):
                continue
            candidate = english
        key = candidate.casefold()
        if key in seen:
            continue
        seen.add(key)
        found.append(candidate)
    return tuple(found)


# ---------------------------------------------------------------------------
# BM25 scoring (integer thousandths, Lucene IDF)
# ---------------------------------------------------------------------------


def _idf(df: int, total: int) -> int:
    """Lucene IDF in thousandths, always non-negative."""
    if df <= 0 or total <= 0:
        return 0
    value = math.log(1.0 + (total - df + 0.5) / (df + 0.5))
    return math.floor(value * 1000.0 + 0.5)


def _bm25_term(idf_milli: int, tf: int, length: int, average: int) -> int:
    """One BM25 term score, integer-only, in thousandths."""
    if idf_milli <= 0 or tf <= 0 or average <= 0:
        return 0
    norm = (1000 - B_MILLI) + (B_MILLI * length) // average
    denominator = tf * 1000 + (K1_MILLI * norm) // 1000
    if denominator <= 0:
        return 0
    return (idf_milli * tf * (1000 + K1_MILLI)) // denominator


def _word_start_hit(haystack: str, keyword: str) -> bool:
    """True when ``keyword`` starts an ASCII word in ``haystack``.

    A CJK keyword is matched as a substring instead: an unsegmented script has
    no word starts to find, and the mid-word noise this guard stops requires an
    ASCII word structure that Chinese does not have.
    """
    if not keyword:
        return False
    haystack = haystack.casefold()
    if not keyword.isascii():
        return keyword.casefold() in haystack
    start = 0
    while True:
        idx = haystack.find(keyword, start)
        if idx < 0:
            return False
        if idx == 0 or not haystack[idx - 1].isalnum():
            return True
        start = idx + 1


def _term_in(text: str, keyword: str, keyword_stem: str) -> bool:
    """Word-start match or shared stem."""
    if _word_start_hit(text, keyword):
        return True
    return keyword_stem != "" and keyword_stem in _stems_of(text)


_STEM_CACHE_MAX = 4096


@lru_cache(maxsize=_STEM_CACHE_MAX)
def _stems_of(text: str) -> frozenset[str]:
    return frozenset(stem(token) for token in raw_tokens(text))


def _field_tf(text: str, keyword: str, keyword_stem: str) -> int:
    """Term frequency of one keyword in one field (word-start or stem hit)."""
    total = 0
    for token in tokens(text):
        if token == keyword or _word_start_hit(token, keyword):
            total += 1
            continue
        if keyword_stem and stem(token) == keyword_stem:
            total += 1
    return total


# ---------------------------------------------------------------------------
# Near-duplicate suppression (adapted from protect-context dedup.py, MIT)
# ---------------------------------------------------------------------------


def _idf_float(document_frequency: int, total: int) -> float:
    return math.log(1.0 + total / (document_frequency + 0.5))


def _tfidf_cosine(left: list[str], right: list[str], df_lookup: dict[str, int], total: int) -> float:
    left_w = {token: _idf_float(df_lookup.get(token, 0), total) for token in set(left)}
    right_w = {token: _idf_float(df_lookup.get(token, 0), total) for token in set(right)}
    dot = 0.0
    norm_left = 0.0
    for token, weight in left_w.items():
        norm_left += weight * weight
        other = right_w.get(token)
        if other is not None:
            dot += weight * other
    norm_right = sum(weight * weight for weight in right_w.values())
    if norm_left == 0.0 or norm_right == 0.0:
        return 0.0
    return dot / math.sqrt(norm_left * norm_right)


def _normalized(text: str) -> str:
    kept: list[str] = []
    for char in text.lower():
        if char.isalnum():
            kept.append(char)
        elif kept and kept[-1] != " ":
            kept.append(" ")
    return "".join(kept).strip()


def _classify(left: str, right: str, df_lookup: dict[str, int], total: int) -> str:
    canonical_left = _normalized(left)
    if canonical_left != "" and canonical_left == _normalized(right):
        return "exact"
    tokens_left, tokens_right = tokens(left), tokens(right)
    if len(set(tokens_left) & set(tokens_right)) < MIN_SHARED:
        return "none"
    similarity = _tfidf_cosine(tokens_left, tokens_right, df_lookup, total)
    if similarity * 1000.0 < COSINE_MILLI:
        return "none"
    only_left = set(tokens_left) - set(tokens_right)
    only_right = set(tokens_right) - set(tokens_left)
    if any(df_lookup.get(token, 0) <= VETO_DF for token in only_left | only_right):
        return "none"
    return "candidate"


def _suppress_duplicates(texts: list[str], keep: int) -> list[int]:
    """Indexes of ``texts`` to keep, best-first, with near-duplicates dropped."""
    if keep <= 0:
        return []
    token_lists = [tokens(text) for text in texts]
    df: dict[str, int] = {}
    for document in token_lists:
        for token in set(document):
            df[token] = df.get(token, 0) + 1
    total = max(1, len(texts))
    kept: list[int] = []
    for index, text in enumerate(texts):
        if len(kept) >= keep:
            break
        if any(_classify(texts[chosen], text, df, total) != "none" for chosen in kept):
            continue
        kept.append(index)
    return kept


# ---------------------------------------------------------------------------
# Public entry point
# ---------------------------------------------------------------------------


@dataclass
class SearchDoc:
    """One memory as the ranker sees it — already access-trimmed by the caller."""

    file: str
    text: str
    subject: str = ""
    body: str = ""
    # Optional per-doc reuse reinforcement (mirrors protect-context's uses bonus).
    uses: int = 0
    # Carry-through payload so the caller can rebuild its response shape.
    payload: dict = field(default_factory=dict)


def _keywords(query: str) -> list[str]:
    if not query:
        return []
    raw = query[:QUERY_CAP].casefold()
    found: list[str] = []
    seen: set[str] = set()
    for part in raw.split():
        if not part or part in seen or part in _STOPWORDS:
            continue
        seen.add(part)
        found.append(part)
        if len(found) >= MAX_KEYWORDS:
            break
    return found


def rank(docs: list[SearchDoc], query: str, *, limit: int = 8) -> list[SearchDoc]:
    """Rank ``docs`` by BM25 over the query, collapsing near-duplicates.

    The caller supplies already access-trimmed text; this function never reads
    the Vault, never applies policy, and never invents content.  Returns at most
    ``limit`` docs, best-first, with restatements of one memory collapsed.
    """
    limit = max(0, min(int(limit), 20))
    if limit == 0 or not docs:
        return []

    keywords = _keywords(query)
    kw_stems = [stem(keyword) for keyword in keywords]
    alternates = [translations(keyword) for keyword in keywords]
    alternate_stems = [tuple(stem(alt) for alt in group) for group in alternates]

    def doc_length(doc: SearchDoc) -> int:
        return max(1, count_tokens(doc.subject) * SUBJECT_WEIGHT + count_tokens(doc.text))

    lengths = [doc_length(doc) for doc in docs]
    average = max(1, sum(lengths) // len(lengths))

    def df_for(term: str, term_stem: str) -> int:
        return sum(1 for doc in docs if _field_tf(doc.subject + "\n" + doc.text, term, term_stem) > 0)

    idf = [_idf(df_for(term, term_stem), len(docs)) for term, term_stem in zip(keywords, kw_stems, strict=True)]

    def score_doc(doc: SearchDoc, length: int, floor: int | None = None) -> int | None:
        if not keywords:
            return 0
        score = 0
        hits = 0
        for index, keyword in enumerate(keywords):
            keyword_stem = kw_stems[index]
            raw_hit = (
                _field_tf(doc.subject, keyword, keyword_stem) * SUBJECT_WEIGHT
                + _field_tf(doc.text, keyword, keyword_stem) * BODY_WEIGHT
            )
            translated = False
            if raw_hit == 0:
                best = 0
                for alternate, alternate_stem in zip(alternates[index], alternate_stems[index], strict=True):
                    candidate = (
                        _field_tf(doc.subject, alternate, alternate_stem) * SUBJECT_WEIGHT
                        + _field_tf(doc.text, alternate, alternate_stem) * BODY_WEIGHT
                    )
                    best = max(best, candidate)
                if best > 0:
                    raw_hit, translated = best, True
            if raw_hit == 0:
                continue
            hits += 1
            term = _bm25_term(idf[index], raw_hit, length, average)
            score += (term * TRANSLATION_WEIGHT_MILLI) // 1000 if translated else term
        if floor is None:
            floor = 1 if len(keywords) < 3 else 2
        if hits < floor:
            return None
        return score + min(doc.uses, 8) * 10

    scored = [(doc, score_doc(doc, lengths[i])) for i, doc in enumerate(docs)]
    ranked = [(doc, score) for doc, score in scored if score is not None]
    ranked.sort(key=lambda item: item[1], reverse=True)

    texts = [doc.subject + "\n" + doc.text for doc, _ in ranked]
    keep_indexes = _suppress_duplicates(texts, limit)
    return [ranked[index][0] for index in keep_indexes]
