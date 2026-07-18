"""Find the largest number in a PDF, both raw and adjusted for unit guidance.

"Adjusted" means applying the document's own natural-language unit statements:
a table headed "(Dollars in Millions)" makes 3.15 mean 3,150,000, and inline
phrases like "9.6 billion" multiply the number they follow.

Pipeline: extract page text (PyMuPDF) -> tokenize numbers (regex) ->
resolve a multiplier per number (inline cue > page cue > 1) -> track both
maxima with provenance so every answer is auditable back to a page.

Usage: python3 find_largest.py path/to/document.pdf
"""
from __future__ import annotations

import argparse
import re
import sys
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Iterator

import pymupdf

# One multiplier vocabulary for every cue form; look up with .lower().rstrip("s")
# so "Millions", "thousand", and the compact "M" all normalize to a key.
MULTIPLIERS = {
    "thousand": 10**3, "k": 10**3,
    "million": 10**6,  "m": 10**6,
    "billion": 10**9,  "b": 10**9,
    "trillion": 10**12,
}

# A number is comma-grouped (1,754,801 / 25,516.623), a plain decimal, or a
# plain integer, optionally carrying a compact suffix ($1.2B). The guards
# reject tokens glued to word characters — identifiers like the program
# element "0708055F" — and version-like continuations ("1.2.3"), while a
# sentence-final period is fine: "totaled 6,000,000." parses whole instead
# of backtracking to a phantom 6,000. The same pass captures the token's
# unit context — an inline word ("9.6 billion", possibly line-wrapped and
# plural) or a trailing "%" — for resolve_multiplier to rank.
NUMBER_RE = re.compile(
    r"""
    (?<![\w.])
    (?P<number>
        \d{1,3}(?:,\d{3})+(?:\.\d+)?
      | \d+\.\d+
      | \d+
    )
    (?P<suffix>[KMB])?
    (?!\w|\.\d)
    (?: \s* (?i: (?P<word> thousand|million|billion|trillion ) s? ) \b )?
    (?: \s* (?P<pct> % ) )?
    """,
    re.VERBOSE,
)

# Table headers and prose that scope a unit to the surrounding page:
# "(Dollars in Millions)", "($ in Thousands)", "(Hours in Thousands)",
# "amounts listed in millions", the noun-less header "(In Millions)",
# the flipped header "(Millions of Dollars)", and compact forms like "($M)".
PAGE_CUE_RE = re.compile(
    r"""
    (?:
        (?: \$ | dollars? | hours? | amounts? | expressed | stated | listed | shown | presented ) \s+
      | (?<= \( ) \s*
    )
    in \s+
    (?P<word> thousands? | millions? | billions? | trillions? )
    | (?<= \( ) \s*                                   # flipped form, headers only —
      (?P<word2> thousands? | millions? | billions? | trillions? )
      \s+ of \s+ (?: dollars? | hours? )              # prose "saved millions of dollars" stays inert
    | \( \s* \$ \s* (?P<suffix>[KMB]) \s* \)
    """,
    re.IGNORECASE | re.VERBOSE,
)


@dataclass
class NumberMatch:
    value: Decimal
    token: str
    page: int
    context: str
    multiplier: int
    multiplier_source: str

    @property
    def adjusted(self) -> Decimal:
        return self.value * self.multiplier


def find_page_multiplier(text: str) -> tuple[int, str | None]:
    """Return the strongest unit cue on the page and the text that stated it.

    When a page carries several cues, the largest multiplier wins: we are
    hunting a maximum, and the document itself licenses that unit somewhere
    on the page. See DESIGN.md section 4.2.
    """
    best, best_cue = 1, None
    for m in PAGE_CUE_RE.finditer(text):
        cue_word = m.group("word") or m.group("word2") or m.group("suffix")
        multiplier = MULTIPLIERS[cue_word.lower().rstrip("s")]
        if multiplier > best:
            best, best_cue = multiplier, re.sub(r"\s+", " ", m.group(0)).strip()
    return best, best_cue


def resolve_multiplier(
    match: re.Match, page_multiplier: int, page_cue: str | None
) -> tuple[int, str]:
    """Pick the multiplier for one number. Precedence: inline > page cue > 1.

    This is the seam where a table-scoped strategy would plug in later.
    """
    if word := match.group("word"):
        return MULTIPLIERS[word.lower()], f"inline: {word.lower()!r}"

    if suffix := match.group("suffix"):
        # A suffix reads as a unit only on money-shaped tokens: $-prefixed or
        # carrying a decimal ("$5M", "$1.2B", "1.2B"). A bare integer glued to
        # a letter is a name, not a value — the C-5M aircraft, the exhibit
        # "Fund 9B", the citation "FMR Volume 11B".
        money = "." in match.group("number") or (
            match.start() > 0 and match.string[match.start() - 1] == "$"
        )
        if money:
            return MULTIPLIERS[suffix.lower()], f"suffix: {suffix!r}"
        return 1, "none (bare-integer suffix reads as an identifier)"

    if match.group("pct"):
        return 1, "none (percentage; page cue not applied)"

    if page_multiplier > 1:
        # Scaled tables print fractional values ("5,741.3" in a $M table) —
        # that is the point of stating a unit. Whole integers are exact
        # quantities ("Number of Receipts: 1,754,801") and never inherit the
        # page's unit. See DESIGN.md §4.2, option D.
        if "." in match.group("number"):
            return page_multiplier, f"page cue: {page_cue!r}"
        return 1, "none (whole number; page cue not applied)"
    return 1, "none"


def context_snippet(match: re.Match, radius: int = 60) -> str:
    snippet = match.string[max(0, match.start() - radius) : match.end() + radius]
    return re.sub(r"\s+", " ", snippet).strip()


def scan_page(text: str, page_number: int) -> Iterator[NumberMatch]:
    page_multiplier, page_cue = find_page_multiplier(text)
    for m in NUMBER_RE.finditer(text):
        multiplier, source = resolve_multiplier(m, page_multiplier, page_cue)
        yield NumberMatch(
            value=Decimal(m.group("number").replace(",", "")),
            token=m.group(0),
            page=page_number,
            context=context_snippet(m),
            multiplier=multiplier,
            multiplier_source=source,
        )


def scan_pdf(path: str | Path) -> tuple[NumberMatch | None, NumberMatch | None, list[int]]:
    """Single pass over the document tracking both maxima.

    Returns (largest_raw, largest_adjusted, pages_without_text).
    """
    matches: list[NumberMatch] = []
    empty_pages: list[int] = []

    # PyMuPDF over pdfplumber: several pages render their text twice at a
    # ~2.7pt offset (fake bold). pdfplumber interleaves the two copies —
    # "MILCON (3300)" extracts as "MMIILLCCOONN ((33330000))" — minting
    # phantom numbers; PyMuPDF collapses the duplicates. See DESIGN.md §3.
    with pymupdf.open(path) as doc:
        for page_number, page in enumerate(doc, start=1):
            text = page.get_text()
            if text.strip():
                matches.extend(scan_page(text, page_number))
            else:
                empty_pages.append(page_number)

    if not matches:
        return None, None, empty_pages
    return (
        max(matches, key=lambda m: m.value),
        max(matches, key=lambda m: m.adjusted),
        empty_pages,
    )


def format_number(value: Decimal) -> str:
    text = f"{value:,f}"
    return text.rstrip("0").rstrip(".") if "." in text else text


def format_report(largest_raw: NumberMatch, largest_adjusted: NumberMatch) -> str:
    lines = [
        f"Largest raw number:      {format_number(largest_raw.value)}",
        f'  page {largest_raw.page}: "…{largest_raw.context}…"',
        "",
        f"Largest adjusted number: {format_number(largest_adjusted.adjusted)}",
    ]
    if largest_adjusted.multiplier > 1:
        lines.append(
            f"  = {format_number(largest_adjusted.value)} × "
            f"{largest_adjusted.multiplier:,}   ({largest_adjusted.multiplier_source})"
        )
    lines.append(f'  page {largest_adjusted.page}: "…{largest_adjusted.context}…"')
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Find the largest raw and unit-adjusted number in a PDF."
    )
    parser.add_argument("pdf", type=Path, help="path to the PDF document")
    args = parser.parse_args(argv)

    if not args.pdf.is_file():
        print(f"error: no such file: {args.pdf}", file=sys.stderr)
        return 1

    try:
        largest_raw, largest_adjusted, empty_pages = scan_pdf(args.pdf)
    except (pymupdf.FileDataError, ValueError) as exc:
        # Corrupt/non-PDF input raises FileDataError; encrypted documents
        # raise ValueError during page access.
        print(f"error: cannot read {args.pdf}: {exc}", file=sys.stderr)
        return 1

    # Warn before the no-numbers check: for a fully scanned/image PDF this
    # warning *is* the diagnosis.
    if empty_pages:
        print(
            f"warning: {len(empty_pages)} page(s) had no extractable text "
            f"(e.g. scanned images): {empty_pages[:10]}",
            file=sys.stderr,
        )

    if largest_raw is None or largest_adjusted is None:
        print(f"error: no numbers found in {args.pdf}", file=sys.stderr)
        return 1

    print(format_report(largest_raw, largest_adjusted))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
