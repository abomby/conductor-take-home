# Design: Largest Number in a PDF

Design doc for the ConductorAI take-home: find the largest numerical value in a large PDF, both **raw** and **adjusted** for natural-language unit guidance (e.g., a table headed "(Dollars in Millions)" makes `3.15` mean `3,150,000`).

Target document: `FY25_Air_Force_Working_Capital_Fund.pdf` (114 pages, ~190K chars of extractable text). The solution must generalize to similar documents.

## 1. Requirements

**Functional**

- Output the greatest raw numeric value found in the document.
- Output the greatest adjusted value, applying unit guidance stated in the document (table headers like "(Dollars in Millions)", inline phrases like "9.6 billion").
- For each result, report enough provenance (page, original token, applied multiplier, surrounding text) that a human can audit the answer.

**Non-functional**

- Runtime under 1 minute (prompt requirement); no external API calls — fully self-contained.
- Judged on functionality and readability; must be explainable line-by-line in a follow-up interview.
- Will be run against *other* similar documents — prefer simple rules that degrade predictably over clever rules tuned to this one file.

**Constraints**

- ~3 hours of implementation time. This drives the central scoping decision in §4.
- Python (default suggested by the prompt), open-source deps allowed.

## 2. Document reconnaissance (what the tool must actually handle)

Findings from scanning the target PDF (these ground every decision below):

- **Unit cues are pervasive and varied**: 52 occurrences of "in millions" (mostly as the table header "(Dollars in Millions)"), 18 of "in thousands" (including non-dollar units: "(Hours in Thousands)"), plus compact header forms like "Financial Performance ($M)".
- **Inline spelled-out multipliers**: 74 occurrences of `<number> million/billion` in prose, e.g. "9.6 billion", "1,088.6 million", including with thousands separators ("2,239.3 million").
- **Number formats**: thousands separators (`1,754,801`), decimals (`25,516.623`), currency prefixes (`$6,000,000`), percentages (`7.0%`), leading-dot decimals (`.000`), accounting-style contexts, fiscal years (`FY 2025`), footnote markers glued to labels (`Requisitions1`), and alphanumeric codes that must **not** parse as numbers (`0708055F`, program element IDs) — including bare integers glued to a unit letter that are names, not amounts: the exhibit label `Fund 9B` (~34×) and the citation `FMR Volume 11B`, which must not read as $9B/$11B.
- **The critical ambiguity — cue scope**: page 29 contains *two* tables: "Supply Undelivered Orders **($M)**" and "Supply Item Quantity Requirements" (raw counts). A page-level multiplier turns "Number of Receipts: 1,754,801" into $1.75 **trillion** — the cue belongs to the other table. This one page defines the design trade-off in §4. The scope investigation (§4.2) later surfaced two more shapes of the same problem: p13 mixes headcount rows ("Civilian End Strength 35,110") into a dollars-in-millions summary table, and p93's prose `$6,000,000` inherits a stray "(Dollars in Thousands)" cue from an unrelated table on the page.
- **Largest raw candidate**: `6,000,000` (p93, prose: "costing between $250,000 and $6,000,000").
- **Largest genuinely-scaled candidate**: `30,704.1` — p13 "Total Revenue" under "(Dollars in Millions)" → ≈ **$30.7B**. (An earlier draft assumed the p46–47 inventory figure `25,516.623` → $25.5B was the genuine winner; the scope investigation in §4.2 superseded it.)

## 3. High-level design

A single-pass pipeline over pages; no storage, no services — this is a CLI tool.

```mermaid
flowchart TD
    PDF[/"document.pdf"/] --> EXTRACT["<b>scan_pdf</b><br/>PyMuPDF page.get_text()<br/>one string per page"]
    EXTRACT --> EMPTY{"page has<br/>text?"}
    EMPTY -- "no" --> WARN[/"stderr warning<br/>(scanned page?)"/]
    EMPTY -- "yes" --> CUE["<b>find_page_multiplier</b><br/>strongest unit cue on the page<br/>'(Dollars in Millions)' &rarr; 10&#8310;"]
    CUE --> TOKENIZE["<b>NUMBER_RE</b> tokenizer<br/>accept: 1,754,801 &middot; 25,516.623 &middot; $1.2B<br/>reject: 0708055F &middot; 1.2.3"]

    subgraph RESOLVE["resolve_multiplier — per number, precedence top to bottom"]
        INLINE{"inline word follows?<br/>'9.6 billion'"}
        INLINE -- "no" --> SUFFIX{"money-shaped<br/>K/M/B suffix?<br/>'$1.2B' yes &middot; 'Fund 9B' no"}
        SUFFIX -- "no" --> PCT{"followed<br/>by '%' ?"}
        PCT -- "no" --> PAGE{"page cue, and token<br/>has a decimal part?"}
    end

    TOKENIZE --> INLINE
    INLINE -- "yes" --> M_WORD["&times; word multiplier"]
    SUFFIX -- "yes" --> M_SUF["&times; suffix multiplier"]
    PCT -- "yes" --> M_ONE["&times; 1"]
    PAGE -- "yes" --> M_PAGE["&times; page multiplier"]
    PAGE -- "no" --> M_ONE

    M_WORD --> MATCH["NumberMatch<br/>value &middot; token &middot; page &middot; context<br/>multiplier &middot; source"]
    M_SUF --> MATCH
    M_PAGE --> MATCH
    M_ONE --> MATCH
    MATCH --> ARGMAX["<b>track argmax</b><br/>raw: max value<br/>adjusted: max value &times; multiplier"]
    ARGMAX --> REPORT[/"stdout report<br/>with provenance"/]
```

**Data model** (plain dataclasses, no persistence):

```python
@dataclass
class NumberMatch:
    value: Decimal        # parsed numeric value — exact, no float drift at trillion scale
    token: str            # original text, e.g. "25,516.623"
    page: int             # 1-based
    context: str          # ±60 chars around the match, for the report
    multiplier: int       # applied adjustment (1 if none)
    multiplier_source: str # "inline: 'billion'" | "page cue: '(Dollars in Millions)'" | "none"

    @property
    def adjusted(self) -> Decimal: return self.value * self.multiplier
```

The tokenizer and the resolver are pure functions over strings — the unit-testable core. `resolve_multiplier` is deliberately isolated behind one function signature so the scoping strategy (§4) can be swapped without touching the rest.

**Library choice — text extraction**

| Option | Measured on target | Notes |
|---|---|---|
| **PyMuPDF** (chosen) | 0.44s / 114 pages | Collapses double-rendered "fake bold" glyphs correctly (see below); AGPL — acceptable here, would revisit for commercial use |
| pdfplumber | 4.7s / 114 pages | MIT; `extract_tables()` upgrade path — but disqualified by a correctness defect found during implementation (below) |
| pypdf | not measured | Weakest layout fidelity on dense financial tables |

*Revised during implementation.* The original draft chose pdfplumber (MIT license, table-extraction upgrade path). Testing against the target document found pages whose text is rendered twice at a ~2.7pt offset (fake-bold): pdfplumber orders the overlapping glyphs positionally and **interleaves the two copies** — "MILCON (3300)" extracts as "MMIILLCCOONN ((33330000))", minting a phantom `3,330,000` that (×1e6) becomes a false adjusted maximum. Its `dedupe_chars()` cannot fix this: the duplicate offset (~2.7pt) is *larger* than the spacing of legitimate adjacent narrow glyphs ("ll" ≈ 1.6pt), so any tolerance that removes the duplicates also corrupts real words — including cue words like "Millions". PyMuPDF collapses the duplicate runs and extracts the region cleanly, so correctness decides the choice.

## 4. Deep dive: the two hard problems

### 4.1 Number tokenization

Regex-based, applied to page text:

```
(?<![\w.])  (  \d{1,3}(?:,\d{3})+(?:\.\d+)?   # comma-grouped: 1,754,801 / 25,516.623
             | \d+\.\d+                        # plain decimal: 5741.3
             | \d+                             # plain integer
             )  [KMB]?                         # compact suffix: $1.2B
             (?!\w|\.\d)
             (\s*(thousand|million|billion|trillion)s?\b)?   # inline word: "9.6 billion"
             (\s*%)?                                         # percentage marker
```

The single pass also captures the token's unit *context* — a trailing inline word (possibly line-wrapped, possibly plural) or a `%` — so `resolve_multiplier` is pure precedence logic over named groups, with no second look at the text.

Decisions encoded in the boundaries:

- The lookbehind rejects tokens glued to word characters or a dot on the left — alphanumeric codes (`0708055F`), the `15` inside `3.15`. The trailing guard `(?!\w|\.\d)` rejects glued letters and version-like continuations (`1.2.3`) but deliberately admits a sentence-final period: `totaled 6,000,000.` parses as 6,000,000, where a symmetric `[\w.]` guard would silently backtrack it to a phantom 6,000.
- A compact suffix is honored as a unit only on **money-shaped** tokens — `$`-prefixed or containing a decimal (`$5M`, `1.2B`). A bare integer glued to K/M/B is a name, not a value: the target doc's exhibit label `Fund 9B` and citation `FMR Volume 11B` would otherwise mint phantom $9B/$11B candidates. The same rule covers hyphenated designators (`C-5M`) with no special case.
- Comma groups must be well-formed groups of three; `1,08` doesn't parse as 108.
- `$` and `(` prefixes are simply outside the token — currency is ignored (unit is irrelevant per the prompt), and negatives can never win a max, so accounting parentheses need no handling.

### 4.2 Multiplier resolution — precedence and scope

**Precedence (highest wins, never combined):**

1. **Inline word multiplier**: token immediately followed by `thousand|million|billion|trillion` → that multiplier ("9.6 billion" → 9.6e9). Also compact suffixes `K/M/B` directly attached to money-shaped tokens ("$1.2B" — see §4.1).
2. **Page-scoped cue**: the page contains a header cue matching `(dollars|$|hours|amounts|…) in (thousands|millions|billions)`, the noun-less parenthesized form `(In Millions)`, the flipped parenthesized form `(Millions of Dollars)`, or compact `($K/$M/$B)`. If several distinct cues appear on one page, take the **max** multiplier (deliberate: we're hunting a maximum, and picking the max cue can only be "wrong" in the direction the document itself licenses somewhere on that page).
3. **No cue**: multiplier 1.

Two semantic guards on page cues: a token immediately followed by `%` never receives a page multiplier — "7.0%" on a $M page is not 7 million of anything — and neither does a **whole integer** (the decimal gate, option D below): scaled values are printed with fractional parts, exact quantities aren't.

**Scope — the decision that matters.** Four options; A–C were weighed at design time, D came out of the post-implementation scope investigation below. **What ships is B + D**: page-level scope with the decimal gate.

| | Strategy | Outcome on target doc | Cost | Verdict |
|---|---|---|---|---|
| A | Document-level: one cue anywhere adjusts everything | Every count in 114 pages ×1e6; meaningless | trivial | Rejected — degrades worst |
| **B** | **Page-level**: cue applies to all numbers on its page | Alone: adjusted max ≈ **$1.75T** (p29 "Number of Receipts" 1,754,801 ×1e6 — a count caught by the neighboring table's $M cue) | ~30 min | **Shipped** as the scope mechanism, with D layered on |
| C | Table-scoped: detect tables, attach each cue to its own table's cells | Adjusted max ≈ **$35.1B — still a phantom** (p13 headcount; see below) | +5s runtime, prototype ~20 lines with PyMuPDF `find_tables()` | Measured and rejected: the wrong abstraction, not just the expensive one |
| **D** | **Decimal gate**: a page cue applies only to tokens carrying a decimal part | Adjusted max ≈ **$30.7B** (p13 "Total Revenue" — genuine) | ~3 lines, no runtime cost | **Shipped**, layered on B (adopted after review) |

#### Scope strategies, measured

Prototyping C and D against the target document surfaced **three distinct misattribution shapes**, not one:

| Page | What happens under bare page scoping (B alone) | Root cause |
|---|---|---|
| p29 | "Number of Receipts" `1,754,801` ×10⁶ → $1.75T | cue belongs to the neighboring table |
| p13 | "Civilian End Strength" `35,110` ×10⁶ → $35.1B | counts and dollars are *rows of the same table* under one "(Dollars in Millions)" header |
| p93 | prose `$6,000,000` ×10³ → $6B | a table's "(Dollars in Thousands)" cue leaks onto surrounding prose |

The p13 case is the decisive one: **even perfect table detection cannot fix it**, because the cue's true scope is the *row*, not the table. Measured specifics of the C prototype (PyMuPDF `find_tables()`, numbers bucketed by table bbox): it finds both p29 tables correctly (fixing that page), but finds **zero** tables on p46 (borderless — the genuine candidates there need a page-level fallback anyway), leaves the cue outside every detected table on 28 pages (requiring an inheritance heuristic on top), keeps the p13 phantom, and adds ~5s of runtime. Heading-based scoping was also probed and is dead on arrival in this genre: table titles and body text share the same 12pt font, and "bold" is fake-bold double-rendering (§3).

D comes from a formatting regularity visible in the recon data: **values stated "in millions/thousands" are printed with fractional parts** (`5,741.3`, `25,516.623`, `30,704.1` — that's the point of scaling them), while exact quantities are whole integers (`1,754,801`, `35,110`, `929`). Gating the page cue on "token contains a decimal point" — the same shape as the existing `%` guard — fixes all three pages at once. Auditing every integer the gate strips found zero genuine losses in this document. Its failure mode is one-directional and predictable: a genuine whole-number cell in a $M table counts raw (under-adjustment), never a phantom. The general lesson: in this document genre, **unit-cue scope is row-semantic, not spatial**, and a number's own formatting is the cheapest reliable proxy for row semantics.

What ships is **B + D**. The prompt's own example ("where the document states that values are listed in millions...") describes B's contextual rule; D closes B's count-misattribution failures while staying one sentence long and mechanically explainable. Degradation remains predictable: D eliminates the phantom class observed in this document (whole-integer counts inheriting a unit), leaving two residual modes — *under*-adjustment (a genuine whole-number cell in a $M table counts raw), and the narrower *over*-adjustment of decimal-bearing non-dollar values on a cue page (a ratio like `45.7` under a $B header; §4.3). The provenance output (§5) shows exactly which cue was applied — or withheld — for every token, so a reviewer immediately sees *why* the adjusted number is what it is.

`resolve_multiplier()` is the single seam where D plugged in — and where C would, if column-header units (§9) ever justify building table structure.

### 4.3 Edge cases — explicit decisions

| Case | Decision |
|---|---|
| Years ("FY 2025"), page numbers, footnote indices | No special-casing. They parse as numbers but can never win either max (2025×1e6 ≪ both winners). Filtering them adds rules without changing output. |
| Percentages | Counted raw; excluded from page-cue adjustment (§4.2). |
| Whole integers on cue pages ("Number of Receipts 1,754,801") | Counted raw; never inherit the page cue (decimal gate, §4.2 D) — scaled values carry fractional parts, exact quantities don't. |
| Decimal-bearing non-dollar values on a cue page ("ratio 45.7" under a $B header) | Residual over-adjustment risk — the decimal gate types number *shape*, not semantics. No cheap shape rule exists; row-label semantics or table structure (§9.2) is the real fix, and the provenance line exposes it when it happens. |
| Spelled-out "percent" ("7.0 percent") | Only the `%` symbol is guarded; a spelled-out percentage on a cue page over-adjusts. Small magnitudes; accepted. |
| Year + prose multiplier ("In 2019 thousands of airmen") | The inline-word rule fires (→ 2,019,000). No occurrences in the target document; small magnitudes; accepted. |
| Prose that matches a cue ("results shown in thousands of communities") | Sets a page cue; decimal-bearing tokens on that page over-adjust ×10³. Accepted — the noun list that admits it is what also catches genuine prose cues ("values are listed in millions"). |
| European number formats ("1.754.801,25") | Out of scope: the tokenizer assumes US conventions; such tokens fragment or drop. A locale mode would be needed for non-US documents. |
| Corrupt, non-PDF, or encrypted input | Friendly one-line error on stderr and exit 1, caught in `main` (verified against a text file renamed .pdf and an AES-encrypted PDF). |
| Negative / parenthesized accounting values | Ignored — negatives can't be the max. |
| Spelled-out numbers ("two million") | Out of scope; none observed as max candidates. |
| Scientific notation | Out of scope; not present in this document genre. |
| Scanned/image-only pages | Out of scope (no OCR). Target PDF has a full text layer. If a page yields no text, warn on stderr rather than silently returning 0. |
| Footnote digits glued onto numbers by extraction (`851` + fn `2` → `8512`) | Accepted risk, noted in README; no plausible-magnitude filtering (any cap we pick is arbitrary and hurts generalization). |
| Double-rendered "fake bold" text (found on p32 during implementation) | Handled by extraction-library choice: PyMuPDF collapses the duplicate glyph runs; pdfplumber interleaves them into phantom numbers — the deciding factor in §3. |
| Compact suffix on identifier-like tokens ("C-5M" aircraft, exhibit "Fund 9B", "FMR Volume 11B") | Suffix is a unit only on money-shaped tokens ($-prefixed or decimal); a bare integer glued to K/M/B counts raw. Real stakes: "FMR Volume 11B" (p77) would otherwise become an $11B adjusted candidate. |
| Sentence-final period ("totaled 6,000,000.") | Trailing guard rejects only `\w` and `.digit`, so the full number parses; a symmetric `[\w.]` guard would truncate it to 6,000 via backtracking. |

## 5. Output & results

Results on the target document:

| Result | Value | Provenance | Notes |
|---|---|---|---|
| Largest raw | **6,000,000** | p93 — "costing between $250,000 and $6,000,000" | prose dollars, no adjustment |
| Largest adjusted | **30,704,100,000** | p13 — "Total Revenue" 30,704.1 × 10⁶, page cue "(Dollars in Millions)" | the genuine scaled maximum; counts like p29's "Number of Receipts 1,754,801" stay raw under the decimal gate (§4.2 D) |

Plain stdout, both answers with full provenance:

```
Largest raw number:      6,000,000
  page 93: "…costing between $250,000 and $6,000,000) and are designed…"

Largest adjusted number: 30,704,100,000
  = 30,704.1 × 1,000,000   (page cue: 'Dollars in Millions')
  page 13: "…FY 2025 Total Revenue T 28,239.2 29,176.6 30,704.1 Cost of Goods Sold…"
```

The provenance line is the design's answer to "we may ask you to walk through it": every output is auditable back to a page and a cue.

## 6. Performance

Single pass, O(total characters). Measured on the target document with the final implementation (Apple Silicon, Python 3.14):

| Metric | Measured |
|---|---|
| End-to-end `scan_pdf` | **0.49 s** — against a 60 s budget, ~120× headroom |
| — PDF text extraction (PyMuPDF) | 0.44 s (~90% of runtime) |
| — tokenize + resolve + argmax | 0.05 s |
| Document | 114 pages · 13.0 MB · 188,977 chars extracted |
| Number tokens scanned | 5,671 |
| — by multiplier source | 3,863 page-cue · 74 inline word · 28 money suffix · 1,706 unadjusted (incl. 1,170 integers the decimal gate keeps raw) |
| Peak memory | ~110 MB (dominated by PyMuPDF; the text pipeline streams page by page) |

Extraction dominates, so the library benchmark in §3 (PyMuPDF 0.44s vs pdfplumber 4.7s) is effectively the whole performance story. No parallelism, no caching — they'd add complexity for a problem that's already two orders of magnitude under budget.

## 7. Testing

- **Unit tests (pytest)** on the pure functions with string fixtures: tokenizer cases from §4.1's decision list (comma groups, codes, decimals, `%`), multiplier precedence cases from §4.2 (inline beats page cue, max-of-multiple-cues, no-cue).
- **Integration smoke test** against the real PDF (ships in `documents/` so reviewers can run it immediately; overridable via `TAKE_HOME_PDF`, auto-skipped if absent): asserts the two known answers. This is the regression net for any tokenizer change.
- **Generalization spot-check** before submitting: run against one other DoD budget PDF and eyeball the provenance output for sanity.

## 8. Repo layout

```
largest-number/
  find_largest.py    # single module, ~230 lines: extract / tokenize / resolve / report
  tests/test_find_largest.py
  README.md          # how to run, the two answers for the target doc, known limitations (§4.2 B, §4.3)
  requirements.txt   # pymupdf
```

Single module on purpose: the reviewer reads top-to-bottom in one sitting; the pipeline stages are functions, not packages.

Run: `python3 find_largest.py path/to/document.pdf`

## 9. What I'd revisit as it grows

1. **Whole-number scaled tables** — the decimal gate (shipped, §4.2 D) means a "(Dollars in Millions)" table printed without decimal places would count raw. Not observed in the target document; if it appears on a real one, the narrow fix is a row-label vocabulary or table structure for that case, behind the same `resolve_multiplier()` seam.
2. **Column-header units** — some tables put units in a column header ("Cost ($M)") rather than the title; needs table structure (option C machinery), which the §4.2 measurements show is only worth building for this narrower purpose, not for cue scoping.
3. **OCR fallback** (pytesseract) for scanned documents, gated on empty text extraction.
4. **Cue vocabulary** — the cue regex is the most likely thing to need a new pattern on an unseen document (the `($000)` thousands convention, non-English documents); it's one line to extend and the unit tests make extension safe.
