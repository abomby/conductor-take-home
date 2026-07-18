import os
from decimal import Decimal
from pathlib import Path

import pytest

import find_largest as fl


def matches(text, page=1):
    return list(fl.scan_page(text, page))


def values(text):
    return [m.value for m in matches(text)]


class TestTokenizer:
    def test_comma_grouped_and_decimal_tokens(self):
        text = "totals were 1,754,801 units and 25,516.623 in value"
        assert Decimal("1754801") in values(text)
        assert Decimal("25516.623") in values(text)

    def test_currency_prefix_is_ignored(self):
        assert values("costing between $250,000 and $6,000,000)") == [
            Decimal("250000"),
            Decimal("6000000"),
        ]

    def test_rejects_alphanumeric_codes(self):
        text = "RDT&E Program Element (PE) 0708055F Project 675329"
        assert values(text) == [Decimal("675329")]

    def test_malformed_comma_grouping_is_not_merged(self):
        assert Decimal("108") not in values("see note 1,08 above")

    def test_plain_integers_and_years(self):
        assert values("FY 2025 budget of 929 contracts") == [
            Decimal("2025"),
            Decimal("929"),
        ]

    def test_sentence_final_period_does_not_truncate(self):
        assert values("The program totaled 6,000,000.") == [Decimal("6000000")]
        assert values("an inventory value of 25,516.623.") == [Decimal("25516.623")]

    def test_rejects_version_like_strings(self):
        assert values("see release 1.2.3 of the software") == []


class TestMultiplierResolution:
    def test_inline_word_multiplier(self):
        (m,) = matches("a total of 9.6 billion for operations")
        assert m.adjusted == Decimal("9600000000")
        assert m.multiplier_source == "inline: 'billion'"

    def test_inline_word_across_whitespace_and_plural(self):
        (m,) = matches("grew to 2,239.3  \nmillions of dollars")
        assert m.adjusted == Decimal("2239300000")

    def test_compact_suffix(self):
        (m,) = matches("a $1.2B contract")
        assert m.adjusted == Decimal("1200000000")
        assert m.multiplier_source == "suffix: 'B'"

    def test_suffix_money_shapes(self):
        (m,) = matches("a $5M contract")  # $-anchored integer
        assert m.adjusted == Decimal("5000000")
        (m,) = matches("grew by 1.2B this year")  # decimal without $
        assert m.adjusted == Decimal("1200000000")

    def test_suffix_kept_at_sentence_end(self):
        (m,) = matches("closed the year at $1.2B.")
        assert m.adjusted == Decimal("1200000000")

    def test_suffix_ignored_on_bare_integer_identifiers(self):
        # "C-5M" is an aircraft, "Fund 9B" an exhibit, "Volume 11B" a citation.
        for text in ["the C-5M fleet", "Impact Fund 9B", "per FMR Volume 11B, Chapter 14"]:
            assert all(m.multiplier == 1 for m in matches(text)), text

    def test_page_cue_applies_to_numbers_on_page(self):
        text = "Undelivered Orders (Dollars in Millions)\nSupply Division\n5,741.3"
        m = matches(text)[-1]
        assert m.adjusted == Decimal("5741300000")
        assert m.multiplier_source == "page cue: 'Dollars in Millions'"

    def test_inline_beats_page_cue(self):
        text = "(Dollars in Thousands)\ncash grew by 9.6 billion this year"
        m = next(x for x in matches(text) if x.value == Decimal("9.6"))
        assert m.adjusted == Decimal("9600000000")

    def test_percentage_never_gets_page_cue(self):
        text = "(Dollars in Millions)\nPurchase Inflation 7.0% on 5,741.3 total"
        by_value = {m.value: m for m in matches(text)}
        assert by_value[Decimal("7.0")].adjusted == Decimal("7.0")
        assert by_value[Decimal("5741.3")].adjusted == Decimal("5741300000")

    def test_page_cue_skips_whole_numbers(self):
        # The p29 shape: a counts table sharing a page with a $M cue. Scaled
        # values carry decimals; exact quantities never inherit the unit.
        text = "(Dollars in Millions)\nNumber of Receipts\n1,754,801\nSupply Division\n5,741.3"
        by_value = {m.value: m for m in matches(text)}
        assert by_value[Decimal("1754801")].adjusted == Decimal("1754801")
        assert by_value[Decimal("5741.3")].adjusted == Decimal("5741300000")

    def test_no_cue_means_multiplier_one(self):
        (m,) = matches("we counted 42 aircraft")
        assert m.multiplier == 1
        assert m.adjusted == Decimal("42")


class TestPageCues:
    @pytest.mark.parametrize(
        "cue, multiplier",
        [
            ("(Dollars in Millions)", 10**6),
            ("(Dollars in Thousands)", 10**3),
            ("(Hours in Thousands)", 10**3),
            ("($ in Billions)", 10**9),
            ("Financial Performance ($M)", 10**6),
            ("Cash ($K)", 10**3),
            ("values are listed in millions", 10**6),
            ("amounts expressed in thousands", 10**3),
            ("(In Millions)", 10**6),
            ("(in thousands of dollars)", 10**3),
            ("(Millions of Dollars)", 10**6),
            ("(Thousands of Dollars)", 10**3),
        ],
    )
    def test_cue_variants(self, cue, multiplier):
        assert fl.find_page_multiplier(cue)[0] == multiplier

    def test_strongest_of_multiple_cues_wins(self):
        text = "(Dollars in Thousands) ... later ... Capital Budget ($M)"
        multiplier, cue = fl.find_page_multiplier(text)
        assert multiplier == 10**6
        assert cue == "($M)"

    def test_plain_prose_is_not_a_cue(self):
        assert fl.find_page_multiplier("operations in thousands of locations")[0] == 1
        # the flipped form only counts inside a parenthesized header
        assert fl.find_page_multiplier("the program saved millions of dollars")[0] == 1


class TestReporting:
    @pytest.mark.parametrize(
        "value, expected",
        [
            (Decimal("3.15") * 10**6, "3,150,000"),
            (Decimal("5741.3"), "5,741.3"),
            (Decimal("1754801") * 10**6, "1,754,801,000,000"),
        ],
    )
    def test_format_number(self, value, expected):
        assert fl.format_number(value) == expected

    def test_report_shows_provenance(self):
        ms = matches("(Dollars in Millions)\nrevenue of 5,741.3")
        report = fl.format_report(
            max(ms, key=lambda m: m.value), max(ms, key=lambda m: m.adjusted)
        )
        assert "5,741,300,000" in report
        assert "× 1,000,000" in report
        assert "page cue" in report


# The target PDF ships in documents/ at the repo root; set TAKE_HOME_PDF
# to point somewhere else.
def test_main_reports_unreadable_file(tmp_path, capsys):
    bad = tmp_path / "not_a.pdf"
    bad.write_text("this is not a pdf")
    assert fl.main([str(bad)]) == 1
    assert "cannot read" in capsys.readouterr().err


PDF_PATH = Path(
    os.environ.get(
        "TAKE_HOME_PDF",
        str(Path(__file__).resolve().parent.parent
            / "documents" / "FY25_Air_Force_Working_Capital_Fund.pdf"),
    )
)


@pytest.mark.skipif(not PDF_PATH.is_file(), reason="target PDF not available")
class TestTargetDocument:
    def test_known_answers(self):
        raw, adjusted, empty_pages = fl.scan_pdf(PDF_PATH)
        assert raw.value == Decimal("6000000")
        assert raw.page == 93
        # p13 "Total Revenue" 30,704.1 under "(Dollars in Millions)" — the
        # genuine scaled maximum once counts stop inheriting page cues.
        assert adjusted.adjusted == Decimal("30704.1") * 10**6
        assert adjusted.page == 13
        assert empty_pages == []
