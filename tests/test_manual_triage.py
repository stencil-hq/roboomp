"""parse_issue_ref against github.com and configured forge web URLs."""

from __future__ import annotations

import pytest

from robomp.manual_triage import InvalidIssueRef, parse_issue_ref


@pytest.mark.parametrize(
    "ref",
    [
        "o/r#7",
        "https://github.com/o/r/issues/7",
        "http://github.com/o/r/issues/7",
        "github.com/o/r/issues/7",
        "https://www.github.com/o/r/issues/7/",
        "  https://github.com/o/r/issues/7?x=1#frag  ",
    ],
)
def test_github_forms_still_parse(ref: str) -> None:
    assert parse_issue_ref(ref) == ("o/r", 7)


@pytest.mark.parametrize(
    ("web_url", "ref"),
    [
        ("https://ghe.corp.example", "https://ghe.corp.example/o/r/issues/7"),
        ("https://ghe.corp.example/", "ghe.corp.example/o/r/issues/7#c"),
        ("https://git.example.com:3000", "http://git.example.com:3000/o/r/issues/7"),
        ("https://git.example.com:3000", "https://git.example.com/o/r/issues/7"),
        ("https://example.com/forge", "https://www.example.com/forge/o/r/issues/7"),
    ],
)
def test_custom_forge_urls_parse(web_url: str, ref: str) -> None:
    assert parse_issue_ref(ref, web_url=web_url) == ("o/r", 7)


@pytest.mark.parametrize(
    ("web_url", "ref"),
    [
        ("https://git.example.com", "https://other.example.com/o/r/issues/7"),
        ("https://git.example.com", "https://git.example.com/o/r/pull/7"),
        ("https://git.example.com", "https://git.example.com/o/r/pulls/7"),
        ("https://git.example.com", "https://git.example.com/o/r/issues/"),
        ("https://example.com/forge", "https://example.com/o/r/issues/7"),
        ("https://git.example.com:3000", "https://git.example.com:4000/o/r/issues/7"),
    ],
)
def test_mismatched_or_non_issue_refs_rejected(web_url: str, ref: str) -> None:
    with pytest.raises(InvalidIssueRef, match="git.example.com|example.com/forge"):
        parse_issue_ref(ref, web_url=web_url)
