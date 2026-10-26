import pytest

from researchflow.services.identity import (
    normalize_doi,
    normalize_title,
    parse_arxiv_id,
)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("https://doi.org/10.1234/ABC", "10.1234/abc"),
        ("doi:10.5555/XYZ.1", "10.5555/xyz.1"),
        (" 10.1000/182 ", "10.1000/182"),
        ("not-a-doi", None),
        ("", None),
    ],
)
def test_normalize_doi(raw, expected):
    assert normalize_doi(raw) == expected


def test_parse_arxiv_id_keeps_base_and_version():
    parsed = parse_arxiv_id("https://arxiv.org/abs/2501.01234v2")
    assert parsed is not None
    assert parsed.base == "2501.01234"
    assert parsed.version == 2


def test_parse_arxiv_id_strips_pdf_suffix():
    parsed = parse_arxiv_id("arXiv:hep-th/9901001v1")
    assert parsed is not None
    assert parsed.base == "hep-th/9901001"
    assert parsed.version == 1


def test_normalize_title_is_for_comparison_only():
    assert normalize_title("  Long—Term   Memory! ") == "long term memory"
