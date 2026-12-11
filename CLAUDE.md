# moneytrail

A local-first bank-statement ledger that provably balances. README.md covers why
reconciliation comes before categorisation; this file is how to work in it.

## Layout

- `moneytrail/`: the package (`cli.py`, `llm.py`, `export.py`, `tally.py`, parsers, reconciliation)
- `moneytrail/ledger_push.py`: `push`, posting reconciled statements into
  github.com/veer0608/ledger over its HTTP API
- `moneytrail/certificate.py`: the certificate rendered as a PDF page, the one
  artefact that is meant to be forwarded to somebody
- `moneytrail/parsers/words.py`: grid recovery for PDFs that draw no table
- `moneytrail/web.py`: the hosted front-end's core, framework-free; `api.py` is
  the FastAPI layer and `static/index.html` the single page
- `tests/`: 571 tests, run from the repo root
- `evals/`: `runner.py` and `questions.yaml` (the golden set), plus saved run JSON
- `statements/`: sample inputs
- `scripts/`: fixture builders
- `render.yaml`: the deploy, described by the repo rather than by dashboard clicks

## Commands

Run from the repo root. Python 3.11.

```bash
pip install -e ".[dev]"     # pytest + pdfplumber + openpyxl + reportlab + pyyaml
python -m pytest -q         # 571 tests
moneytrail --help           # console script, defined in pyproject.toml
python -m moneytrail.api    # the hosted front-end on :8000, needs the web extra
```

## The dependency rule is a feature, not an accident

`dependencies = []`. The core parses CSV and reconciles with **nothing installed**,
and `llm.py` speaks HTTP over the standard library so `ask --model` works on a bare
install. Everything else is an extra: `pdf`, `xlsx`, `certificate`, `formats`,
`evals`, `web`, `dev`. `pdf` and `certificate` are not the same tier and must not be
merged: pdfplumber takes a statement apart, reportlab draws a page, and nobody
exporting a CSV should install a rendering engine to do it.

`web.py` holds the hosted front-end's reasoning and imports no framework; `api.py`
is the only file that imports FastAPI. Keep it that way, and note that `api.py`
deliberately omits `from __future__ import annotations`, because FastAPI resolves
handler annotations against module globals and postponed evaluation breaks it.

Before adding an import, check which tier it lands in. Moving a dependency into the
core would break the claim the README makes, and that claim is a large part of why
this project reads well.

## What not to break

- **Reconciliation runs before categorisation.** The chain check walks the
  running-balance column and localises a fault to a line number; the totals check
  catches faults the chain cannot see, including rows lost off the end. If a parse
  silently drops a row, every total built on it is wrong and nothing else in the
  product will say so. Do not reorder this.
- **Statements never leave the machine** in the CLI, absolutely. No telemetry, no
  upload, no default that sends a statement anywhere. A model is only called when
  explicitly asked, and `push` only sends to a ledger URL typed on the command
  line that run: no environment variable or config file may supply it, because
  either would be a default that sends statements somewhere. Plain http is
  refused anywhere but this machine. The hosted front-end is the one deliberate exception and makes
  the weaker promise it can actually keep: the bytes live inside a single request,
  in a `TemporaryDirectory` removed before the response is written, and there is no
  database, no logging of content, and no second request that could see them. Do
  not add storage, a queue, or a job id: each would break that sentence, and the
  sentence is the reason anyone would trust it over a converter that keeps files.
  This is why both downloads -- the workbook and the certificate PDF -- ride home
  base64 inside the response that produced them and are handed to the browser as
  a Blob. A `/download/<id>` endpoint would be the obvious tidy-up and is exactly
  the change that cannot be made: it requires the file to still exist after the
  request that made it.
- **The deterministic path is gated at 100%.** CI holds the regex parser at 100% on
  the questions it was built for, and never gates on a model.
- **The PDF passes run most-informed first, and the order is load-bearing.**
  Ruling, then `words.py`, then pdfplumber's whitespace clustering. That last one
  finds a header often enough to *look* like it worked while splitting "HDFC BANK"
  across two columns and losing the running-balance column, which costs the chain
  check and leaves the statement reporting RECONCILED on half the evidence.
  Succeeding worse is not succeeding sooner. Do not move it earlier.
- **In `words.py`, a row is not a line.** Banks wrap narrations over several lines
  and put the date and the amounts on whichever they like. HDFC prints the date
  first and the money on the next line; ICICI centres the dated line inside the
  narration, so text arrives above *and* below the figures. A row starts at a
  dated line and absorbs its neighbours. Narration printed above a dated line
  attaches to the transaction before it: that misplaces words, never money, and
  the reconciliation gate catches it if that is ever untrue.
- **Thresholds in `words.py` are measured, not assumed.** Word spaces and column
  gaps are two populations that are obvious within a line and not comparable
  between them. On a real HDFC header they are 1.8pt and 12.7pt; a fixed 12.0 sat
  0.7pt from merging two money columns and losing a side of the ledger.
- **Prose about balances is not a balance row.** HDFC prints "Closing balance
  includes funds earmarked for hold" under *every* page. A cross-column label
  only marks an endpoint when the row also carries a figure. Otherwise the parse
  stops on page one and silently discards everything after it. In `words.py` the
  same rule drops it entirely rather than passing it on, because a row with no
  date and no figures is indistinguishable from a wrapped narration downstream
  and gets glued onto the last transaction.
- **The CI fixture list is checked by a test.** A hand-maintained list drifts, and
  it did: five fixtures including both word-position PDFs sat unlisted while their
  unit tests passed, so that whole path could have broken with CI green. Adding a
  fixture means naming it in `ci.yml` or exempting it with a reason.
- **The v1 API speaks integers.** `/api/v1/reconcile` returns amounts as a count
  of paise and dates as ISO, never a formatted rupee string. A caller handed
  "₹1,234.00" has to parse a decimal out of it and will eventually use a float,
  which is the one thing this project's promise cannot survive. `amounts_in` names
  the unit in every response. The page's own `/api/export` keeps its display shape;
  do not merge the two.
- **Text between a column header and the first dated row is dropped.** A wrapped
  narration belongs to a transaction and there is not one yet, so what sits there
  is a section label. HDFC prints the cardholder's name and CKYC id exactly there,
  in the narration column, one line-height above the first row: attaching it put a
  person's name and identity number into a ledger row.
- **A summary box is not a table.** Its headings sit on one line and the figures
  on the next, aligned by position alone, so splitting it by the transaction
  table's columns puts every value in the wrong cell. `words.read_labelled_values`
  pairs a label with the nearest *amount or date* beneath it whose x-extent
  overlaps, with "amount or date" mattering because headings wrap, and "PAYMENTS/CREDITS"
  continues as "RECEIVED" on the line below.
- **The rounding tolerance is on the summary check only.** Issuers round the
  total they bill: HDFC computes ₹19,375.19 and charges ₹19,375.00. That check
  compares the issuer's own published figures to each other and says nothing
  about completeness, so a sub-rupee gap is reported as a note. The row checks
  stay exact to the paisa: they are the completeness proof, and a tolerance
  there would let a missing transaction hide inside it.
- **The rupee sign arrives as the letter C.** Indian banks embed a rupee font and
  map the symbol onto an ASCII codepoint. HDFC's card statements use `ITFRupee`,
  where the glyph drawn at `C` *is* `₹`. `words.py` restores it from the font,
  which is the only thing that knows. Do not "fix" this by treating a bare C
  before digits as currency: a reference number like `C123456` would silently
  become an amount.
- **Date order is inferred per file, never configured.** `03/04` is undecidable
  alone and usually decidable across a statement: a component above twelve
  cannot be a month, and failing that, statements run forwards. This is the one
  reading the reconciliation gate cannot check: dates play no part in the
  arithmetic, so an American statement read day-first passes every check with
  every date below the twelfth silently wrong. A file that contradicts itself
  raises. A genuinely undecidable one is marked `assumed` on the certificate
  rather than downgraded, because a third of short statements are undecidable
  and colouring them all amber would teach people to ignore amber.
- **Three checks, not two.** Where a bank prints its own column totals (Axis
  labels the row `TRANSACTION TOTAL`) they are parsed into `stated_debits` /
  `stated_credits` and compared. This is not redundant with the other two: when
  both endpoints are derived, a row lost off the *end* takes the closing balance
  with it, and chain and totals both pass on a statement missing a transaction.
  `None` means not stated, never zero.
- **Format differences are normalised, not enumerated.** The alias tables in
  `parsers/table.py` are a losing game on their own: they already carried
  `balance (inr)` with a space, which matched nothing ICICI actually writes.
  Currency suffixes are stripped in `normalise_header` instead. `(Dr)`/`(Cr)`
  must survive that strip -- they name a direction, not a unit.
- **The served page contains no absolute URL.** Every outbound link -- the shop,
  the repository -- is handed to it at runtime by `/api/pricing`. Keeping the rule
  mechanical is the point: "this page loads nothing from anywhere else" stays
  checkable by reading the file rather than by trusting whoever added the link.
  There is a test. Do not hardcode a URL to make something simpler.
- **A missing renderer costs a button, never a reconciliation.** `certificate`
  is an optional extra, so `web._certificate_pdf` absorbs `ImportError` and
  returns no bytes; the page keys its download button off whether bytes arrived.
  The absorption is scoped to `ImportError` deliberately -- anything else going
  wrong while drawing the proof is a bug worth surfacing, not a button worth
  quietly hiding. `render.yaml` installs `formats`, which carries reportlab, so
  the hosted instance always has it.
- **The certificate is never paywalled, and the gate never touches the CLI.**
  `licence.py` charges for volume -- one statement at a time free, batches with a
  key -- because the certificate is the whole argument for the product and a free
  tier without it is one more silent converter. With no `MONEYTRAIL_GUMROAD_PRODUCT_ID`
  set, everything is unlocked: self-hosting this repo must never meet a paywall.
  Gumroad answers `success: true` for a refunded purchase, so `read_gumroad` checks
  the refund, dispute, chargeback and subscription fields separately; treating
  success as "has paid" is the most expensive bug available in that file.
- **The certificate renderers compute nothing.** `certificate.py` draws the page
  and `export.py` writes the text and the workbook sheet, and all three read the
  same `Certificate` from `certify()`. The one sentence that states the verdict
  lives in `export.headline` for the same reason: three renderers wording it three
  slightly different ways is a verdict nobody can quote back to you. If a renderer
  ever needs to decide whether something reconciled, the decision is in the wrong
  file. The single exception is deliberate and marked: the page colours the two
  endpoints red when `computed_closing != stated_closing`, which is a comparison of
  two recorded fields, and it is keyed on that rather than on the verdict because a
  statement can fail its own stated column totals while the endpoints agree exactly.
- **On the page, the rupee sign is a font problem, not a string problem.**
  reportlab's built-in Helvetica has no glyph at U+20B9 and draws a box. A system
  font is embedded when one can be found, and `_draws_rupee` checks the loaded face
  actually maps the codepoint rather than trusting the filename -- font files under
  the same name differ between Windows releases. With no such font the page spells
  `INR`, which is legible; a box is not, and a silently dropped currency mark on an
  Indian statement is worse than either.
- **The account hint is read from the preamble only, and never printed in full.**
  Two patterns, in order: a number the bank masked itself, then a number it
  printed whole behind an `Account No :` label, which `mask_account` cuts to the
  last four. HDFC's net-banking export uses the second form, which is why a real
  three-month statement reconciled and still said `account -`. Widening the
  search past the preamble is the obvious fix and is wrong: on that same file
  every masked-looking string in the grid is a *card* number inside a narration
  (`ATW-478119XXXXXX7204`, `IB BILLPAY DR-HDFCH1-...`), so a grid-wide search
  names a card that has nothing to do with the account, on the one line of the
  certificate that says what was checked. Reproducing the full number is equally
  wrong: the certificate is made to be forwarded.
- **The Tally export never creates or alters the bank ledger.** `tally.py`
  names it and nothing more. It already exists in the client's company with an
  opening balance, and a master of the same name in an import can alter it. A
  wrong name is the safe failure: Tally refuses the vouchers and names the
  missing ledger. The only master the file creates is the suspense ledger,
  under a name (`Bank Statement Suspense`) chosen so it cannot collide. Entries
  go to suspense rather than guessed expense ledgers for the same reason: a
  guess posted into somebody's books is indistinguishable from a decision.
  The format is built from Tally's documented schema and has **not yet been
  imported into a real Tally company**; say so until it has.
- **An unverifiable parse is not a pass.** A card statement that prints no totals
  has no discrepancies precisely because nothing could be compared. `export.py`
  requires at least one check to have *run* before it stamps `RECONCILED`, and
  there is a test for it. Treating "no discrepancies" as success would make the
  certificate worthless on exactly the statements that need it most.

## Environment

Machine-wide constraints (PowerShell, no Docker, Groq's invisible daily cap) live in
`~/.claude/CLAUDE.md` and are not repeated here.

## Worth adding

This repo has no `.claude/skills/`, unlike schemablind, citerag and agencydesk. The
eval-running discipline in `schemablind/.claude/skills/run-eval` applies almost
verbatim here and is worth porting.
