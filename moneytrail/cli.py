"""``python -m moneytrail check <statement>...``

Exits non-zero if any statement fails to reconcile, so this can gate CI the way
CiteRAG's recall floor does.
"""

from __future__ import annotations

import argparse
import getpass
import os
import sys
import webbrowser
from pathlib import Path

from .export import certify, render_certificates, write as write_export
from .insights import by_category, roll_up
from .ledger_push import KEY_ENV, Ledger, PushFailed, PushRefused, push
from .linking import find_transfers, link_card_repayments, summarise_spend
from .models import CardStatement, Statement
from .money import format_paise
from .patterns import find_duplicates, find_recurring, find_refunds
from .query import ask, build_ledger, plural
from .parsers import (
    NoParserFound,
    PasswordRequired,
    UnparseableStatement,
    parse_statement,
    supported_suffixes,
)
from .reconcile import is_tautological, reconcile, reconcile_card
from .report import render

MAX_PASSWORD_ATTEMPTS = 3


def _use_utf8(stream) -> None:
    """Windows consoles default to cp1252, which has no rupee sign.

    Every amount printed here goes through ``format_paise``, so without this
    the first FAILED report on a stock Windows terminal dies inside the codec
    instead of showing the discrepancy it exists to show -- and the failure
    path is the one that matters most.
    """
    try:
        stream.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, OSError):
        # Redirected or wrapped streams may not be reconfigurable. Printing a
        # replacement character beats refusing to start.
        pass


def main(argv: list[str] | None = None) -> int:
    _use_utf8(sys.stdout)
    _use_utf8(sys.stderr)
    parser = argparse.ArgumentParser(prog="moneytrail")
    subcommands = parser.add_subparsers(dest="command", required=True)

    credentials = argparse.ArgumentParser(add_help=False)
    credentials.add_argument(
        "--password",
        help=(
            "password for encrypted PDFs. Prefer leaving this off -- you will be "
            "prompted without echo, which keeps it out of your shell history"
        ),
    )
    credentials.add_argument(
        "--no-prompt",
        action="store_true",
        help="never ask for a password; report locked files and carry on (for CI)",
    )

    common = argparse.ArgumentParser(add_help=False, parents=[credentials])
    common.add_argument("paths", nargs="+", type=Path)

    # `ask` puts the question first, so it needs paths after rather than before.
    ask_command = subcommands.add_parser(
        "ask",
        parents=[credentials],
        help='ask the ledger a question, e.g. "how much did I spend on food in March"',
    )
    ask_command.add_argument("question")
    ask_command.add_argument("paths", nargs="+", type=Path)
    ask_command.add_argument(
        "--model",
        help=(
            "let a model work out what the question means. It picks the query; "
            "the arithmetic is still done here. Falls back to the built-in "
            "parser if no API key is configured"
        ),
    )
    ask_command.add_argument(
        "--provider",
        help="which API to use (default: whichever one has a key set)",
    )

    check = subcommands.add_parser(
        "check",
        parents=[common],
        help="parse statements and verify they reconcile to the paisa",
    )
    check.add_argument(
        "--certificate",
        type=Path,
        help=(
            "also write the certificate to this path. A .pdf suffix renders it "
            "as a page to hand to somebody; anything else writes plain text"
        ),
    )
    export = subcommands.add_parser(
        "export",
        parents=[common],
        help=(
            "write every transaction to one CSV or Excel file, with a "
            "certificate saying whether it reconciles"
        ),
    )
    export.add_argument(
        "--out",
        type=Path,
        default=Path("moneytrail-ledger.csv"),
        help=(
            "where to write it. The suffix picks the format: .csv, .xlsx, or "
            ".xml for a Tally import file (default moneytrail-ledger.csv)"
        ),
    )
    export.add_argument(
        "--bank-ledger",
        help=(
            "for a Tally .xml export: the name of the bank ledger in Tally, "
            "exactly as the company has it. Defaults to a guess from the bank's "
            "name, which Tally will refuse if it does not match"
        ),
    )
    export.add_argument(
        "--certificate",
        type=Path,
        help=(
            "where to write the certificate (default: the export path with "
            ".certificate.txt, unless the export is .xlsx, which carries it as "
            "a second sheet). A .pdf suffix renders it as a page"
        ),
    )
    merchants = subcommands.add_parser(
        "merchants",
        parents=[common],
        help="who you actually paid, rolled up by merchant and category",
    )
    merchants.add_argument(
        "--top", type=int, default=15, help="how many merchants to list (default 15)"
    )
    merchants.add_argument(
        "--unmatched",
        action="store_true",
        help="list the narrations that did not resolve confidently",
    )
    subcommands.add_parser(
        "review",
        parents=[common],
        help="recurring charges, possible duplicates, and refunds that arrived",
    )
    report = subcommands.add_parser(
        "report",
        parents=[common],
        help="write a self-contained HTML page: what reconciled, what is still open",
    )
    report.add_argument(
        "--out",
        type=Path,
        default=Path("moneytrail-report.html"),
        help="where to write the page (default moneytrail-report.html)",
    )
    report.add_argument(
        "--open", action="store_true", dest="open_it", help="open it when done"
    )
    push_command = subcommands.add_parser(
        "push",
        parents=[common],
        help=(
            "post reconciled statements into a double-entry ledger "
            "(github.com/veer0608/ledger), one transfer per row. Sends the "
            "statement to the URL you give, and only then"
        ),
    )
    push_command.add_argument(
        "--ledger-url",
        required=True,
        help=(
            "the ledger's base URL. Required every time, never read from a "
            "setting, so nothing sends a statement anywhere unless you say so. "
            "Plain http only to this machine"
        ),
    )
    push_command.add_argument(
        "--account", type=int, required=True,
        help="the ledger account that is this bank account",
    )
    push_command.add_argument(
        "--suspense", type=int, required=True,
        help=(
            "the ledger account the other side of each row is posted to, for the "
            "accountant to reclassify; one the ledger owner made able to go negative"
        ),
    )
    subcommands.add_parser(
        "spend",
        parents=[common],
        help=(
            "what actually left your control, with card bill repayments matched "
            "to the card purchases they settle"
        ),
    )

    args = parser.parse_args(argv)
    prompt = not args.no_prompt
    if args.command == "check":
        return _check(
            args.paths, args.password, prompt=prompt, certificate=args.certificate
        )
    if args.command == "export":
        return _export(
            args.paths,
            args.password,
            prompt=prompt,
            out=args.out,
            certificate=args.certificate,
            bank_ledger=args.bank_ledger,
        )
    if args.command == "push":
        return _push(
            args.paths,
            args.password,
            prompt=prompt,
            url=args.ledger_url,
            account=args.account,
            suspense=args.suspense,
        )
    if args.command == "merchants":
        return _merchants(
            args.paths,
            args.password,
            prompt=prompt,
            top=args.top,
            unmatched=args.unmatched,
        )
    if args.command == "review":
        return _review(args.paths, args.password, prompt=prompt)
    if args.command == "report":
        return _report(
            args.paths, args.password, prompt=prompt, out=args.out, open_it=args.open_it
        )
    if args.command == "spend":
        return _spend(args.paths, args.password, prompt=prompt)
    if args.command == "ask":
        return _ask(
            args.question,
            args.paths,
            args.password,
            prompt=prompt,
            model=args.model,
            provider=args.provider,
        )
    return 2


def _ask(
    question: str,
    paths: list[Path],
    password: str | None = None,
    *,
    prompt: bool = True,
    show: int = 10,
    model: str | None = None,
    provider: str | None = None,
) -> int:
    statements, failures = _load_all(paths, password, prompt=prompt)
    if statements is None:
        return 2
    if not statements:
        return 1

    ledger = build_ledger(statements)
    answer, parsed_by, note = _interpret(
        question, ledger, model=model, provider=provider
    )

    print(f"> {answer.question}")
    print()
    print(f"  {answer.headline}")
    print()
    print(f"  parsed by {parsed_by}")
    if note:
        print(f"  note: {note}")
    if answer.filters:
        print(f"  filters   {', '.join(answer.filters)}")
    if answer.rows:
        # The rows are the point: an answer you cannot check is worth nothing.
        print(f"  evidence  {plural(answer.evidence, 'row')}")
        for row in answer.rows[:show]:
            txn = row.transaction
            print(
                f"    {txn.date}  {format_paise(txn.amount):>13}  "
                f"{_clip(row.match.name, 22):<22} {_clip(txn.narration, 44)}"
            )
        if answer.evidence > show:
            print(f"    ... and {answer.evidence - show} more")
    for caveat in answer.caveats:
        print(f"  note: {caveat}")

    if failures:
        return 1
    return 0 if answer.understood else 2


def _interpret(
    question, ledger, *, model=None, provider=None
) -> tuple[object, str, str]:
    """Answer the question, and say plainly which parser worked it out.

    Without --model nothing reaches for a network, even with a key sitting in
    the environment: a question asked the way it has always been asked has to
    keep answering the way it always did.
    """
    if not model and not provider:
        return ask(question, ledger), "the built-in parser", ""

    from .interpret import ask_model
    from .llm import build_client

    client = build_client(provider, model)
    if client is None:
        wanted = provider or model
        return (
            ask(question, ledger),
            "the built-in parser",
            f"no API key configured for {wanted!r}, so the built-in parser "
            f"answered this instead",
        )
    return ask_model(question, ledger, client), client.model, ""


def _load_all(
    paths: list[Path], password: str | None, *, prompt: bool
) -> tuple[list | None, int]:
    """Load every statement in `paths`; None means there was nothing to read."""
    targets = _expand(paths)
    if not targets:
        listed = ", ".join(sorted(supported_suffixes()))
        print(f"nothing to read -- no {listed} files found in those paths")
        return None, 0

    statements = []
    failures = 0
    for path in targets:
        statement = _load(path, password, prompt=prompt)
        if statement is None:
            failures += 1
        else:
            statements.append(statement)
    return statements, failures


def _push(
    paths: list[Path],
    password: str | None = None,
    *,
    prompt: bool = True,
    url: str,
    account: int,
    suspense: int,
) -> int:
    """Post each statement, oldest first, and stop at the first that will not go in.

    Order matters because each statement must open where the last one closed.
    The API key comes from the environment, never the command line, so it
    stays out of shell history.
    """
    try:
        ledger = Ledger(url, os.environ.get(KEY_ENV, ""))
    except PushRefused as error:
        print(error)
        return 2
    statements, failures = _load_all(paths, password, prompt=prompt)
    if statements is None:
        return 2
    banks = [s for s in statements if not isinstance(s, CardStatement)]
    for card in (s for s in statements if isinstance(s, CardStatement)):
        print(f"{card.source}\n  SKIPPED -- card statements are not pushed yet\n")
    if not banks:
        return 1
    banks.sort(key=lambda s: (s.period_start is None, s.period_start or s.transactions[0].date))

    for statement in banks:
        print(statement.source)
        try:
            result = push(statement, ledger, account_id=account, suspense_id=suspense)
        except PushRefused as error:
            print(f"  NOT PUSHED -- {error}")
            return 1
        except PushFailed as error:
            print(f"  STOPPED -- {error}")
            return 1
        if result.opening_posted:
            print(f"  opening balance {format_paise(statement.opening_balance)} posted first")
        print(f"  {result.posted} row(s) posted, {result.replayed} already in the ledger")
        for note in result.notes:
            print(f"  caveat: {note}")
        print(f"  ledger account {account} now holds {format_paise(result.ledger_balance)}, "
              f"the statement's closing balance: the two agree")
        print()
    return 1 if failures else 0


def _export(
    paths: list[Path],
    password: str | None = None,
    *,
    prompt: bool = True,
    out: Path = Path("moneytrail-ledger.csv"),
    certificate: Path | None = None,
    bank_ledger: str | None = None,
) -> int:
    """Write the ledger out, and say plainly whether it can be trusted.

    A statement that failed to reconcile is still exported. Withholding the
    data would only push the user back to a converter that cannot tell them
    anything is wrong -- so the file is written, stamped, and the exit code is
    non-zero so a script cannot miss it.
    """
    statements, failures = _load_all(paths, password, prompt=prompt)
    if statements is None:
        return 2
    if not statements:
        return 1

    try:
        certificates = write_export(statements, out, bank_ledger=bank_ledger)
    except ValueError as error:
        print(str(error))
        return 2
    except ImportError:
        print(f"writing {out.suffix} needs openpyxl: pip install 'moneytrail[xlsx]'")
        print("  or export to .csv, which needs nothing installed")
        return 2

    rows = sum(len(statement.transactions) for statement in statements)
    print(f"wrote {out.resolve()}")
    print(f"  {rows} transactions from {len(statements)} statement(s)")
    print("  it contains your financial data -- keep it out of version control")
    if out.suffix.lower() == ".xml":
        print("  in Tally: Gateway of Tally > Import > Transactions, then pick this file")
        print("  the bank ledger must already exist in the company under that exact name")

    if certificate is None and out.suffix.lower() == ".xlsx":
        print("  the certificate is the second sheet of the workbook")
    else:
        proof = certificate or out.with_suffix(out.suffix + ".certificate.txt")
        if not _write_certificate(certificates, proof):
            return 2

    unreconciled = [c for c in certificates if not c.reconciled]
    print()
    if unreconciled:
        print(f"NOT RECONCILED -- {len(unreconciled)} statement(s) did not add up:")
        for item in unreconciled:
            print(f"  {Path(item.source).name}")
            for failure in item.failures:
                print(f"    {failure}")
            for caveat in item.caveats:
                print(f"    caveat: {caveat}")
        print()
        print("The export may be an incomplete copy of the source. Read the")
        print("certificate before filing or importing it anywhere.")
        return 1

    print(f"RECONCILED -- all {len(certificates)} statement(s) add up to the paisa.")
    for item in certificates:
        for caveat in item.caveats:
            print(f"  {Path(item.source).name}: caveat: {caveat}")

    return 1 if failures else 0


def _report(
    paths: list[Path],
    password: str | None = None,
    *,
    prompt: bool = True,
    out: Path = Path("moneytrail-report.html"),
    open_it: bool = False,
) -> int:
    statements, failures = _load_all(paths, password, prompt=prompt)
    if statements is None:
        return 2
    if not statements:
        return 1

    out.write_text(render(statements), encoding="utf-8")
    print(f"wrote {out.resolve()} from {len(statements)} statement(s)")
    print("  it contains your financial data -- *.html is gitignored for that reason")
    if open_it:
        webbrowser.open(out.resolve().as_uri())

    return 1 if failures else 0


def _review(paths: list[Path], password: str | None = None, *, prompt: bool = True) -> int:
    statements, failures = _load_all(paths, password, prompt=prompt)
    if statements is None:
        return 2

    for statement in statements:
        print(_review_report(statement))
        print()

    return 1 if failures else 0


def _review_report(statement: Statement | CardStatement) -> str:
    lines = [str(statement.source), ""]

    recurring = find_recurring(statement)
    lines.append("  recurring charges")
    if not recurring:
        lines.append("    none found -- a cadence needs at least three charges")
    for item in recurring:
        status = "active" if item.active else "stopped"
        lines.append(
            f"    {_clip(item.merchant, 28):<28} {item.cadence:<11}"
            f"{format_paise(item.typical_amount):>13}"
            f"{format_paise(item.annualised):>15} /yr   "
            f"last {item.last_seen}  {status}"
        )

    lines.append("")
    duplicates = find_duplicates(statement)
    lines.append("  possible duplicate charges")
    if not duplicates:
        lines.append("    none found")
    for dup in duplicates:
        when = (
            f"{dup.charges[0].date}"
            if dup.span_days == 0
            else f"{dup.charges[0].date} to {dup.charges[-1].date}"
        )
        settled = (
            "none refunded"
            if not dup.refunded
            else f"{dup.refunded} refunded"
        )
        lines.append(
            f"    {when}  {_clip(dup.merchant, 24):<24} "
            f"{format_paise(dup.amount):>12} x{dup.count}  "
            f"{settled}, {format_paise(dup.exposure)} still out"
        )

    lines.append("")
    refunds = find_refunds(statement)
    lines.append("  refunds that arrived")
    if not refunds:
        lines.append("    none found")
    for loop in refunds:
        lines.append(
            f"    {loop.refund.date}  {_clip(loop.merchant, 24):<24} "
            f"{format_paise(loop.amount):>12}  "
            f"{loop.lag_days} days after the {loop.charge.date} charge"
        )

    lines.append("")
    lines.append(
        "  note: a refund you were owed but never received cannot be detected -- "
        "nothing in a statement records that you asked for one"
    )
    return "\n".join(lines)


def _spend(paths: list[Path], password: str | None = None, *, prompt: bool = True) -> int:
    statements, failures = _load_all(paths, password, prompt=prompt)
    if statements is None:
        return 2
    if not statements:
        return 1

    banks: list[Statement] = [s for s in statements if not isinstance(s, CardStatement)]
    cards: list[CardStatement] = [s for s in statements if isinstance(s, CardStatement)]

    linkage = link_card_repayments(banks, cards)
    transfers = find_transfers(banks)
    spend = summarise_spend(banks, cards, linkage, transfers)

    print(f"{len(banks)} bank statement(s), {len(cards)} card statement(s)")
    print()
    print(f"  bank outflow            {format_paise(spend.bank_outflow):>16}")
    print(
        f"  repayments matched    - {format_paise(spend.matched_repayments):>16}"
        f"   ({len(linkage.matched)} linked to a card statement)"
    )
    print(
        f"  transfers to yourself - {format_paise(spend.internal_transfers):>16}"
        f"   ({len(transfers)} moved between your own accounts)"
    )
    print(f"  card charges          + {format_paise(spend.card_charges):>16}")
    print("  " + "-" * 40)
    print(f"  actually spent          {format_paise(spend.true_outflow):>16}")
    print()
    print(f"  bank inflow             {format_paise(spend.bank_inflow):>16}")
    print(f"  less those transfers  - {format_paise(spend.internal_transfers):>16}")
    print("  " + "-" * 40)
    print(f"  actually received       {format_paise(spend.true_inflow):>16}")
    print()

    if transfers:
        print(
            "  transfers between your own accounts (both narrations shown -- an "
            "exact-amount coincidence would look the same):"
        )
        for transfer in transfers:
            out_txn, in_txn = transfer.out_transaction, transfer.in_transaction
            print(
                f"    {out_txn.date}  {format_paise(transfer.amount):>13}  "
                f"{transfer.out_source.name} -> {transfer.in_source.name}"
                f"{'' if transfer.lag_days == 0 else f' (+{transfer.lag_days}d)'}"
            )
            print(f"        out: {_clip(out_txn.narration, 66)}")
            print(f"         in: {_clip(in_txn.narration, 66)}")
        print()

    if linkage.unmatched:
        print(
            f"  {len(linkage.unmatched)} repayment(s) totalling "
            f"{format_paise(spend.unmatched_repayments)} have no card statement "
            f"behind them, so they stay counted -- the purchases they settled are "
            f"not in front of us:"
        )
        for link in linkage.unmatched:
            txn = link.bank_transaction
            print(
                f"    {txn.date}  {format_paise(txn.amount):>13}  "
                f"{_clip(txn.narration, 58)}"
            )
        print()

    if linkage.orphan_card_payments:
        total = sum(txn.amount for _, txn in linkage.orphan_card_payments)
        print(
            f"  {len(linkage.orphan_card_payments)} card payment(s) totalling "
            f"{format_paise(total)} have no matching bank debit -- settled from an "
            f"account that was not supplied"
        )
        print()

    if spend.complete and cards:
        print("  every card repayment is accounted for by a card statement")

    return 1 if failures else 0


def _merchants(
    paths: list[Path],
    password: str | None = None,
    *,
    prompt: bool = True,
    top: int = 15,
    unmatched: bool = False,
) -> int:
    statements, failures = _load_all(paths, password, prompt=prompt)
    if statements is None:
        return 2

    for statement in statements:
        print(_merchant_report(statement, top=top, unmatched=unmatched))
        print()

    return 1 if failures else 0


def _merchant_report(
    statement: Statement | CardStatement, *, top: int, unmatched: bool
) -> str:
    rollup = roll_up(statement)
    lines = [f"{statement.source}  --  {rollup.transactions} transactions", ""]

    heading = f"  {'merchant':<26} {'category':<14} {'out':>14} {'in':>14}   n"
    lines.append(heading)
    lines.append("  " + "-" * (len(heading) - 2))
    for entry in rollup.entries[:top]:
        lines.append(
            f"  {_clip(entry.name, 26):<26} {_clip(entry.category, 14):<14} "
            f"{_amount(entry.debits):>14} {_amount(entry.credits):>14} "
            f"{entry.count:>3}"
        )
    if len(rollup.entries) > top:
        lines.append(f"  ... and {len(rollup.entries) - top} more")

    lines.append("")
    heading = f"  {'category':<26} {'out':>14} {'in':>14}   n"
    lines.append(heading)
    lines.append("  " + "-" * (len(heading) - 2))
    for category, debits, credits, count in by_category(rollup):
        lines.append(
            f"  {_clip(category, 26):<26} {_amount(debits):>14} "
            f"{_amount(credits):>14} {count:>3}"
        )

    kinds = ", ".join(f"{kind} {count}" for kind, count in rollup.by_kind.most_common())
    sources = ", ".join(
        f"{source} {count}" for source, count in rollup.by_source.most_common()
    )
    lines.append("")
    lines.append(f"  counterparties  {kinds}")
    lines.append(
        f"  named           {rollup.confident}/{rollup.transactions} "
        f"({rollup.coverage:.1%}) from a known merchant -- {sources}"
    )

    remaining = rollup.unclassified
    if remaining and not unmatched:
        lines.append(
            f"  {len(remaining)} unclassified -- rerun with --unmatched to see them"
        )
    elif remaining:
        lines.append(f"  {len(remaining)} unclassified:")
        seen: set[str] = set()
        for match in remaining:
            if match.name in seen:
                continue
            seen.add(match.name)
            lines.append(f"    {_clip(match.name, 34):<34} {match.narration.raw}")

    return "\n".join(lines)


def _amount(paise: int) -> str:
    return format_paise(paise) if paise else "-"


def _clip(text: str, width: int) -> str:
    return text if len(text) <= width else text[: width - 1] + "…"


def _check(
    paths: list[Path],
    password: str | None = None,
    *,
    prompt: bool = True,
    certificate: Path | None = None,
) -> int:
    targets = _expand(paths)
    if not targets:
        listed = ", ".join(sorted(supported_suffixes()))
        print(f"nothing to check -- no {listed} files found in those paths")
        return 2

    failures = 0
    checked: list[Statement | CardStatement] = []
    for path in targets:
        statement = _load(path, password, prompt=prompt)
        if statement is None:
            failures += 1
            continue
        checked.append(statement)

        if isinstance(statement, CardStatement):
            result = reconcile_card(statement)
            print(result.report())
        else:
            result = reconcile(statement)
            print(result.report())
            if is_tautological(statement):
                print(
                    "  note: both endpoints were derived from the rows, so the first "
                    "and last row are not independently checked"
                )
        print()
        if not result.ok:
            failures += 1

    print(f"{len(targets) - failures}/{len(targets)} statements reconciled")

    if certificate is not None and checked:
        print()
        if not _write_certificate([certify(s) for s in checked], certificate):
            return 2

    return 1 if failures else 0


def _write_certificate(certificates, path: Path) -> bool:
    """Write the certificate to `path`, as a page or as text; False if it could not be.

    The suffix picks the form, the same way it does for the export. A PDF is
    the one worth handing to somebody who will not open a terminal, and it is
    never gated on anything: the certificate is the argument for the product,
    so it must not be the part that is missing.
    """
    if path.suffix.lower() == ".pdf":
        try:
            from .certificate import render_pdf

            render_pdf(certificates, path)
        except ImportError:
            print(
                "writing a .pdf certificate needs reportlab: "
                "pip install 'moneytrail[certificate]'"
            )
            print("  or name a .txt path, which writes the same proof as text")
            return False
    else:
        path.write_text(render_certificates(certificates), encoding="utf-8")
    print(f"wrote {path.resolve()}")
    return True


def _load(
    path: Path, password: str | None, *, prompt: bool = True, attempt: int = 1
) -> Statement | CardStatement | None:
    """Parse one file, reporting any failure rather than raising it."""
    try:
        return parse_statement(path, password=password)
    except FileNotFoundError:
        print(f"{path}\n  NOT FOUND -- no file at that path\n")
    except PasswordRequired as exc:
        if prompt and attempt < MAX_PASSWORD_ATTEMPTS:
            entered = _ask_password(path, wrong=exc.wrong)
            if entered is not None:
                return _load(path, entered, prompt=prompt, attempt=attempt + 1)
        print(f"{path}\n  LOCKED -- {exc}\n")
    except (NoParserFound, UnparseableStatement, ValueError) as exc:
        # ValueError is the backstop: parsing is driven entirely by file
        # contents, and no input should ever produce a traceback.
        print(f"{path}\n  UNREADABLE -- {exc}\n")
    return None


def _ask_password(path: Path, *, wrong: bool) -> str | None:
    """Read a password without echoing it. It is never stored or logged."""
    if not _interactive():
        return None
    print(f"{'Wrong password. ' if wrong else ''}{path.name} is encrypted.")
    sys.stdout.flush()  # the prompt must be visible before we block on input
    try:
        entered = getpass.getpass("  password (blank to skip): ")
    except (EOFError, KeyboardInterrupt):
        print()
        return None
    return entered or None


def _interactive() -> bool:
    """True only when there is plausibly a person at the keyboard.

    On Windows getpass reads the console directly rather than stdin, so a
    process that has a console attached but nobody watching will block forever
    even though stdin was redirected. Requiring stdout to be a terminal as well
    is what separates "someone is running this" from "output is going to a
    file or a pipe".
    """
    try:
        return sys.stdin.isatty() and sys.stdout.isatty()
    except (AttributeError, ValueError):  # closed or replaced streams
        return False


def _expand(paths: list[Path]) -> list[Path]:
    """A directory contributes only files a parser might handle.

    A path named explicitly on the command line is always attempted, whatever
    its extension -- if the user pointed at it, they want an answer about it.
    """
    suffixes = supported_suffixes()
    expanded: list[Path] = []
    for path in paths:
        if path.is_dir():
            expanded.extend(
                sorted(
                    child
                    for child in path.rglob("*")
                    if child.is_file() and child.suffix.lower() in suffixes
                )
            )
        else:
            expanded.append(path)

    # Naming a folder and a file inside it would otherwise load that statement
    # twice and double every total it contributes to.
    seen: set[Path] = set()
    unique: list[Path] = []
    for path in expanded:
        key = path.resolve() if path.exists() else path.absolute()
        if key in seen:
            continue
        seen.add(key)
        unique.append(path)
    return unique


if __name__ == "__main__":
    sys.exit(main())
