import csv
import io
import uuid
from datetime import date

from researchflow.services.exports import (
    CSV_HEADERS,
    ExportPaper,
    render_bibtex,
    render_csv,
    render_ris,
)


def make_paper(**overrides) -> ExportPaper:
    values = {
        "watch_paper_id": uuid.uuid4(),
        "paper_id": uuid.uuid4(),
        "title": "Agents & Memory_Test",
        "abstract": "Line one\nLine two",
        "authors": ["Ada Lovelace", "Alan Turing"],
        "publication_date": date(2025, 1, 2),
        "venue": "Journal of Testing",
        "url": "https://example.org/paper",
        "doi": "10.1000/xyz_1",
        "arxiv_id": "2501.00001",
        "sources": ["arxiv", "openalex"],
        "status": "BORDERLINE",
        "decision_source": "AUTO",
        "auto_decision": "BORDERLINE",
        "auto_rationale": "It might be relevant.",
        "auto_confidence": "MEDIUM",
        "criteria_hit": ["agent memory"],
        "human_note": None,
    }
    values.update(overrides)
    return ExportPaper(**values)


def test_csv_has_utf8_bom_and_parseable_columns():
    paper = make_paper(title='Quoted, title "with" commas', human_note="人工：纳入")
    content = render_csv([paper])

    assert content.startswith("﻿")
    rows = list(csv.DictReader(io.StringIO(content.lstrip("﻿"))))
    assert len(rows) == 1
    assert rows[0]["Title"] == 'Quoted, title "with" commas'
    assert rows[0]["Authors"] == "Ada Lovelace; Alan Turing"
    assert rows[0]["Inclusion Status"] == "BORDERLINE"
    assert rows[0]["Human Note"] == "人工：纳入"
    assert rows[0]["Sources"] == "arxiv; openalex"


def test_ris_contains_endnote_fields_and_finished_record():
    content = render_ris([make_paper()])

    assert "TY  - JOUR\n" in content
    assert "TI  - Agents & Memory_Test\n" in content
    assert content.count("AU  - ") == 2
    assert "PY  - 2025\n" in content
    assert "DA  - 2025-01-02\n" in content
    assert "DO  - 10.1000/xyz_1\n" in content
    assert "AN  - arXiv:2501.00001\n" in content
    assert "AB  - Line one Line two\n" in content
    assert "ResearchFlow status: BORDERLINE" in content
    assert content.count("ER  - ") == 1


def test_bibtex_escapes_fields_and_includes_arxiv_metadata():
    paper = make_paper(title="Memory & {agents}_100% #1", venue=None)
    content = render_bibtex([paper])

    assert content.startswith("@misc{")
    assert r"Memory \& \{agents\}\_100\% \#1" in content
    assert "archivePrefix = {arXiv}" in content
    assert "eprint = {2501.00001}" in content
    assert "author = {Ada Lovelace and Alan Turing}" in content
    assert "howpublished = {arXiv preprint}" in content


def test_bibtex_citation_keys_remain_unique_for_similar_papers():
    first = make_paper(title="Same title", authors=["Ada Lovelace"])
    second = make_paper(title="Same title", authors=["Ada Lovelace"])
    content = render_bibtex([first, second])

    keys = [
        line[line.index("{", line.index("@")) + 1 : line.index(",")]
        for line in content.splitlines()
        if line.startswith("@")
    ]
    assert len(keys) == 2
    assert keys[0] != keys[1]


def test_empty_exports_are_valid():
    content = render_csv([])
    assert content.startswith("﻿")
    rows = list(csv.reader(io.StringIO(content.lstrip("﻿"))))
    assert rows == [list(CSV_HEADERS)]
    assert render_ris([]) == ""
    assert render_bibtex([]) == ""
