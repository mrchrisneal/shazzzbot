import re

import pytest

from shazzzbot import paging


def body(pages, header="", footer=""):
    return "".join(page[len(header):len(page) - len(footer) if footer else None] for page in pages)


@pytest.mark.parametrize("lines", [[], [""], ["first", "second"], ["a  b\tc\nnext"],
                                   ["x" * 5000], ["a" * 1500, "b" * 4000, "last"],
                                   ["\\*_~|`[]<>()#>+.-@everyone" * 300], [chr(0x10000) * 4000]])
def test_paging_is_lossless_and_counts_all_wrappers_in_utf16(lines):
    header, footer = "Heading:\n", "\nEnd"
    pages = paging.pages(lines, header, footer)
    assert body(pages, header, footer) == paging.escape("\n".join(lines))
    assert all(paging.units(p) <= 2000 for p in pages)
    assert all(p.startswith(header) and p.endswith(footer) for p in pages)


def test_whole_rows_stay_whole_when_they_fit_and_overlong_rows_use_the_remaining_room():
    pages = paging.pages(["a" * 1800, "b" * 300], "Header\n")
    assert len(pages) == 2 and "a" * 1800 in pages[0] and "b" * 300 in pages[1]
    assert body(pages, "Header\n") == "a" * 1800 + "b" * 300
    pages = paging.pages(["a" * 10, "b" * 4000])
    assert paging.units(pages[0]) == 2000


def test_escapes_and_neutralized_mentions_are_not_split_at_a_page_boundary():
    for text in ("`" * 4000, "@" * 4000, "\\" * 4000):
        pages = paging.pages([text], "H")
        assert body(pages, "H") == paging.escape(text)
        for page in pages:
            assert not page.endswith("@") and not re.search(r"(?<!\\)(?:\\\\)*\\$", page)
    assert "@everyone" not in paging.escape("@everyone <@123> **bold** [x](url)")


def test_escaping_remains_safe_at_new_page_starts_and_keeps_whitespace():
    text = " # heading\n> quote\n- item\n+ item\n1. item\n2) item\n\t  spacing  "
    out = paging.escape(text)
    assert all("\\" + c in out for c in "#>-+.)")
    assert out.endswith("\t  spacing  ")
    assert paging.pages(["safe \\`value\\`"], escaped=True) == ["safe \\`value\\`"]


@pytest.mark.parametrize("header,footer", [("x" * 1998, ""), ("", "x" * 2000), (chr(0x10000) * 999, "")])
def test_wrappers_that_leave_no_room_for_a_complete_atom_are_refused(header, footer):
    with pytest.raises(ValueError, match="wrappers"):
        paging.pages(["value"], header, footer)


def test_empty_and_final_backslash_atoms_are_kept():
    assert list(paging._atoms("")) == []
    assert list(paging._atoms("a\\")) == ["a", "\\"]


def test_later_pages_never_start_with_a_blank_line():
    out = paging.pages(["x" * 1500, "y" * 1500, "z" * 10], "H\n")
    assert len(out) == 2 and all(not page.removeprefix("H\n").startswith("\n") for page in out)
