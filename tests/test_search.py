"""Tests for the local memory search core (BM25, CJK, dedup, glossary).

Platform-independent and dependency-free: the ranker never reads the Vault, so
these tests run on any host.  The MCP integration that feeds it access-trimmed
views is covered separately in test_mcp_security.py.
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parents[1]))

from core import search


def main():
    # ---- tokenisation -----------------------------------------------------
    toks = search.tokens("The deployment patches retrieval 生产库 deploy")
    assert "deployment" in toks and "patches" in toks and "retrieval" in toks
    assert "生产库" in toks, toks
    assert "生产" in toks and "产库" in toks, "CJK bigrams missing"
    assert "the" not in toks, "stopwords must be dropped"
    assert all(not (t.isascii() and len(t) < 2) for t in toks)

    # ---- conservative stemmer --------------------------------------------
    assert search.stem("patch") == "patch"
    assert search.stem("patches") == "patch"
    assert search.stem("retrieving") == search.stem("retrieval") == "retriev"
    assert search.stem("decisions") == "decision"
    assert search.stem("search") == "search"  # 'arch' must not be stripped
    assert search.stem("生产库") == "生产库"   # non-ASCII untouched
    assert search.stem("ev-0007") == "ev-0007"

    # ---- IDF: a rare term must outrank a common one ----------------------
    common = search._idf(90, 100)   # appears in 90/100 docs
    rare = search._idf(1, 100)      # appears in 1/100 docs
    assert rare > common > 0
    assert search._idf(0, 100) == 0

    # ---- glossary bridge --------------------------------------------------
    assert "部署" in search.translations("deploy")
    assert "deploy" in search.translations("部署")
    assert "production" in search.translations("生产库")
    assert "记忆" in search.translations("memory")
    # a literal row beats an equally rare translated row
    docs = [
        search.SearchDoc(file="zh.md", subject="部署", text="部署到生产", body="x"),
        search.SearchDoc(file="en.md", subject="deploy", text="deploy to production", body="x"),
    ]
    ranked = search.rank(docs, "deploy", limit=2)
    assert ranked[0].file == "en.md", [d.file for d in ranked]
    zh_first = search.rank(docs, "部署", limit=2)
    assert zh_first[0].file == "zh.md", [d.file for d in zh_first]

    # ---- BM25 ordering: relevant beats irrelevant ------------------------
    docs = [
        search.SearchDoc(file="relevant.md", subject="backup plan", text="backup the vault weekly and verify recovery", body="x"),
        search.SearchDoc(file="noise.md", subject="cooking", text="pasta with tomato and basil", body="x"),
        search.SearchDoc(file="verbose.md", subject="filler", text=("backup " * 1 + "lorem ipsum dolor sit amet " * 40), body="x"),
    ]
    hits = search.rank(docs, "backup recovery", limit=3)
    assert hits[0].file == "relevant.md", [d.file for d in hits]
    assert "noise.md" not in [d.file for d in hits]

    # ---- length normalisation: a long filler row cannot win on volume ----
    short = [search.SearchDoc(file="short.md", subject="recovery", text="recovery steps", body="x")]
    long = [search.SearchDoc(file="long.md", subject="notes", text=("recovery " + "filler " * 200), body="x")]
    assert search.rank(short, "recovery", limit=1)[0].file == "short.md"
    assert search.rank(long, "recovery", limit=1)[0].file == "long.md"
    combined = search.rank(short + long, "recovery", limit=2)
    assert combined[0].file == "short.md", [d.file for d in combined]

    # ---- CJK substring recall (no word boundaries) -----------------------
    cjk = [search.SearchDoc(file="c.md", subject="生产库", text="在生产库上执行破坏性操作前要备份", body="x")]
    assert search.rank(cjk, "生产库", limit=1)[0].file == "c.md"
    assert search.rank(cjk, "备份", limit=1)[0].file == "c.md"   # via bridge 备份->backup? body has 备份
    assert search.rank(cjk, "破坏性", limit=1)[0].file == "c.md"

    # ---- morphology: inflections reach the same row ----------------------
    morph = [search.SearchDoc(file="m.md", subject="retrieval notes", text="how we retrieve memories", body="x")]
    assert search.rank(morph, "retrieving", limit=1)[0].file == "m.md"

    # ---- near-duplicate suppression --------------------------------------
    dups = [
        search.SearchDoc(file=f"d{i}.md", subject="decision", text="rotation drops pinned lessons", body="x")
        for i in range(4)
    ]
    dups.append(search.SearchDoc(file="other.md", subject="decision", text="rotation keeps pinned lessons", body="x"))
    kept = search.rank(dups, "rotation pinned lessons", limit=5)
    files = [d.file for d in kept]
    assert files.count("d0.md") == 1 and files.count("d1.md") == 0, files
    # 'drops' vs 'keeps' differ by a rare token and must NOT be merged
    assert "other.md" in files, files

    # ---- limit bounding and empty inputs ---------------------------------
    assert search.rank([], "anything", limit=5) == []
    assert len(search.rank(docs, "backup", limit=0)) == 0
    assert len(search.rank(docs, "backup", limit=99)) <= 20

    print("search core tests passed")


if __name__ == "__main__":
    main()
