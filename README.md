# Largest number in a PDF

Finds the greatest numerical value in a PDF document, two ways:

- **Raw** — the largest number as written.
- **Adjusted** — the largest value after applying the document's own unit guidance: a table headed "(Dollars in Millions)" makes `3.15` mean `3,150,000`, and inline phrases like "9.6 billion" multiply the number they follow.

Built for the ConductorAI take-home. Design rationale, trade-offs, and known limitations are in [DESIGN.md](DESIGN.md).

## Run

```bash
python3 -m venv venv && source venv/bin/activate
pip install -r requirements.txt
python3 find_largest.py path/to/document.pdf
```

Runs in well under a second on the 114-page target document.

## Output for the target document

```
Largest raw number:      6,000,000
  page 93: "…ojects are smaller in scale (costing between $250,000 and $6,000,000)…"

Largest adjusted number: 30,704,100,000
  = 30,704.1 × 1,000,000   (page cue: 'Dollars in Millions')
  page 13: "…FY 2025 Total Revenue T 28,239.2 29,176.6 30,704.1 Cost of Goods Sold…"
```

Every answer carries provenance — page, original token, and the unit cue that was applied — so it can be audited back to the document.

## How it works

Single pass over the pages (PyMuPDF text extraction): a regex tokenizes numbers (comma-grouped, decimals, compact suffixes like `$1.2B`, while rejecting alphanumeric codes like `0708055F`), then each number gets a multiplier with precedence **inline phrase > page-level cue > 1**. Two shape rules keep the cues honest: compact suffixes only count as units on money-shaped tokens ($-prefixed or decimal), so identifier-like labels — the exhibit "Fund 9B", the citation "FMR Volume 11B" — don't mint phantom billions; and page cues only apply to decimal-bearing numbers, so exact quantities like "Number of Receipts 1,754,801" never inherit a "(Dollars in Millions)" header. Both maxima are tracked with their context.

## Known limitations

- **Unit cues are page-scoped with a decimal gate, not table-parsed.** A cue like "(Dollars in Millions)" applies only to decimal-bearing numbers on its page: scaled tables print fractional values (`5,741.3`), while whole integers ("Number of Receipts 1,754,801", "Civilian End Strength 35,110") are exact quantities and stay raw. Two residual trade-offs (measured in DESIGN.md §4.2–4.3): a genuine $M table whose cells are printed without decimals counts raw (under-adjustment), and a decimal-bearing non-dollar value — a ratio, a rate — on a cue page can still over-adjust. Table detection was prototyped and rejected with evidence: unit scope in this genre is row-semantic, not spatial.
- Percentages never receive a page multiplier; spelled-out numbers ("two million"), scientific notation, and scanned/OCR-only pages are out of scope. Pages with no extractable text are reported on stderr.

## Tests

```bash
pip install pytest
pytest
```

38 tests: tokenizer rules (including sentence-final periods and identifier-like suffix tokens), multiplier precedence (including the page-cue decimal gate), cue-phrase variants, report formatting, CLI error handling on unreadable files, plus an integration test that asserts the known answers on the target PDF. The target PDF ships in `documents/`, so a fresh clone runs all 38 tests — integration included — out of the box (point `TAKE_HOME_PDF` elsewhere to test another document; the integration test auto-skips if the file is missing).
