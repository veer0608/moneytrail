"""Pushing a reconciled statement into the ledger.

The ledger is a separate service with a Postgres behind it, which CI here does
not have, so these run against a small in-process fake of its HTTP API. The fake
keeps only the behaviour the push relies on: idempotent replays, balances, a
floor on accounts that may not go negative, 401 for a bad key and 404 for an
account the key may not use. The push was also run end to end against the real
ledger; see the README.
"""
from __future__ import annotations

import json
import threading
from dataclasses import replace
from datetime import date
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from moneytrail import cli
from moneytrail.ledger_push import KEY_ENV, Ledger, PushFailed, PushRefused, push, row_key
from moneytrail.models import Direction, Statement, Transaction
from moneytrail.parsers import parse_statement

FIXTURES = Path(__file__).parent / "fixtures"
KEY = "lk_test-key"
BANK, SUSPENSE = 1, 2


class FakeLedger:
    """Just enough of the ledger API to push against, with its rules."""

    def __init__(self):
        self.accounts = {
            BANK: {"id": BANK, "currency": "INR", "allow_negative": False, "balance": 0},
            SUSPENSE: {"id": SUSPENSE, "currency": "INR", "allow_negative": True, "balance": 0},
        }
        self.entries: list[dict] = []
        self.keys: dict[str, tuple[dict, int]] = {}
        self.bodies: list[dict] = []
        self.fail_on_call: int | None = None
        self.calls = 0
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def _send(self, status, payload):
                body = json.dumps(payload).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def _authorised(self):
                if self.headers.get("Authorization") != f"Bearer {KEY}":
                    self._send(401, {"error": "unauthorized", "detail": "bad key"})
                    return False
                return True

            def do_GET(self):
                if not self._authorised():
                    return
                parts = self.path.split("?")[0].strip("/").split("/")
                acct = fake.accounts.get(int(parts[1])) if len(parts) >= 2 and parts[1].isdigit() else None
                if acct is None:
                    return self._send(404, {"error": "not_found", "detail": "account not found"})
                if len(parts) == 3 and parts[2] == "statement":
                    limit = int(self.path.split("limit=")[1]) if "limit=" in self.path else 100
                    mine = [e for e in reversed(fake.entries) if e["account_id"] == acct["id"]]
                    return self._send(200, {"entries": [{"amount": e["amount"], "memo": e["memo"]}
                                                        for e in mine[:limit]]})
                return self._send(200, acct)

            def do_POST(self):
                if not self._authorised():
                    return
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                fake.calls += 1
                if fake.fail_on_call == fake.calls:
                    return self._send(500, {"error": "server_error", "detail": "injected failure"})
                fake.bodies.append(body)
                key = self.headers["Idempotency-Key"]
                if key in fake.keys:
                    earlier, txn = fake.keys[key]
                    if earlier != body:
                        return self._send(409, {"error": "idempotency_conflict", "detail": "key reused"})
                    return self._send(200, {"id": txn})
                src, dst = fake.accounts.get(body["from_account"]), fake.accounts.get(body["to_account"])
                if src is None or dst is None:
                    return self._send(404, {"error": "not_found", "detail": "account not found"})
                if not src["allow_negative"] and src["balance"] < body["amount"]:
                    return self._send(422, {"error": "insufficient_funds", "detail": "not enough"})
                src["balance"] -= body["amount"]
                dst["balance"] += body["amount"]
                fake.entries += [{"account_id": src["id"], "amount": -body["amount"], "memo": body["memo"]},
                                 {"account_id": dst["id"], "amount": body["amount"], "memo": body["memo"]}]
                fake.keys[key] = (body, len(fake.keys) + 1)
                return self._send(201, {"id": len(fake.keys)})

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def balance(self, account):
        return self.accounts[account]["balance"]

    def close(self):
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def fake():
    f = FakeLedger()
    yield f
    f.close()


@pytest.fixture
def ledger(fake):
    return Ledger(fake.url, KEY)


def april():
    return parse_statement(FIXTURES / "hdfc_april_2025.csv")


def made(opening, rows, start=date(2025, 5, 1)):
    """A hand-built statement: rows are signed paise, each with a running balance."""
    txns, balance = [], opening
    for i, signed in enumerate(rows, 1):
        balance += signed
        txns.append(Transaction(row=i, date=start, narration=f"row {i}",
                                direction=Direction.CREDIT if signed > 0 else Direction.DEBIT,
                                amount=abs(signed), balance=balance))
    return Statement(source=Path(f"made-{start}.csv"), bank="HDFC", account_hint="", opening_balance=opening,
                     closing_balance=balance, transactions=tuple(txns), period_start=start, period_end=start)


def run(statement, ledger):
    return push(statement, ledger, account_id=BANK, suspense_id=SUSPENSE)


# ----------------------------------------------------------- what goes in

def test_a_fresh_account_gets_the_opening_balance_then_every_row(fake, ledger):
    statement = april()
    result = run(statement, ledger)
    assert result.opening_posted
    assert (result.posted, result.replayed) == (len(statement.transactions), 0)
    assert fake.balance(BANK) == statement.closing_balance == result.ledger_balance
    assert fake.balance(BANK) + fake.balance(SUSPENSE) == 0  # double entry: what the bank holds, suspense owes


def test_pushing_the_same_statement_again_moves_nothing(fake, ledger):
    run(april(), ledger)
    again = run(april(), ledger)
    assert (again.posted, again.replayed, again.opening_posted) == (0, len(april().transactions), False)
    assert fake.balance(BANK) == april().closing_balance


def test_the_next_statement_chains_on(fake, ledger):
    first = made(10_000, [5_000, -2_000])
    second = made(first.closing_balance, [-1_000, 700], start=date(2025, 6, 1))
    run(first, ledger)
    assert run(second, ledger).posted == 2
    assert fake.balance(BANK) == second.closing_balance


def test_identical_rows_on_one_day_are_both_posted(fake, ledger):
    statement = made(10_000, [-50, -50])  # running balances differ, so the keys do
    assert run(statement, ledger).posted == 2
    same = replace(statement, transactions=tuple(replace(t, balance=None) for t in statement.transactions))
    keys = {row_key(BANK, t, n) for n, t in enumerate(same.transactions, 1)}
    assert len(keys) == 2  # and without a balance column, the occurrence count separates them


def test_the_reference_goes_in_the_memo_not_the_ledgers_reference_field(fake, ledger):
    run(april(), ledger)
    assert all("external_ref" not in body for body in fake.bodies)
    assert all(body["memo"].startswith("2025-04-") for body in fake.bodies[1:])


def test_control_characters_never_reach_the_ledger(fake, ledger):
    statement = made(10_000, [1_000])
    dirty = replace(statement.transactions[0], narration="UPI\x00/tea\tshop\nline two")
    run(replace(statement, transactions=(dirty,)), ledger)
    assert fake.bodies[-1]["memo"] == "2025-05-01 UPI /tea shop line two"


# --------------------------------------------------- refused before posting

def test_a_statement_that_does_not_reconcile_posts_nothing(fake, ledger):
    with pytest.raises(PushRefused, match="did not reconcile"):
        run(parse_statement(FIXTURES / "hdfc_april_2025_dropped_row.csv"), ledger)
    assert fake.bodies == []


def test_a_gap_between_statements_posts_nothing(fake, ledger):
    run(made(10_000, [5_000]), ledger)
    with pytest.raises(PushRefused, match="A statement in between is missing"):
        run(made(99_999, [1_000], start=date(2025, 7, 1)), ledger)
    assert fake.balance(BANK) == 15_000


def test_an_overlapping_statement_posts_only_its_new_rows(fake, ledger):
    first = made(10_000, [5_000, -2_000, 700])
    run(first, ledger)
    # The next download starts two rows back: same rows, same dates and narrations.
    overlap = replace(first, transactions=first.transactions[1:] + made(first.closing_balance, [-300]).transactions,
                      opening_balance=first.transactions[0].balance, closing_balance=first.closing_balance - 300)
    overlap = replace(overlap, transactions=tuple(replace(t, row=i) for i, t in enumerate(overlap.transactions, 1)))
    result = run(overlap, ledger)
    assert (result.replayed, result.posted) == (2, 1)
    assert fake.balance(BANK) == first.closing_balance - 300


def test_a_balance_that_matches_by_coincidence_posts_nothing(fake, ledger):
    run(made(10_000, [5_000]), ledger)  # the ledger holds 15,000
    stranger = made(14_000, [1_000, 2_000], start=date(2025, 8, 1))  # its first row also lands on 15,000
    with pytest.raises(PushRefused, match="latest entries are not this statement's first rows"):
        run(stranger, ledger)
    assert fake.balance(BANK) == 15_000


def test_an_overdrawn_statement_into_an_account_with_a_floor_posts_nothing(fake, ledger):
    with pytest.raises(PushRefused, match="goes overdrawn"):
        run(made(1_000, [-5_000, 10_000]), ledger)
    assert fake.bodies == []


def test_the_suspense_account_must_be_able_to_go_negative(fake, ledger):
    fake.accounts[SUSPENSE]["allow_negative"] = False
    with pytest.raises(PushRefused, match="may go negative"):
        run(april(), ledger)


def test_an_account_the_key_cannot_use_is_named(fake, ledger):
    with pytest.raises(PushRefused, match="not found, or this key may not use it"):
        push(april(), ledger, account_id=99, suspense_id=SUSPENSE)


def test_a_bad_key_is_named(fake):
    with pytest.raises(PushRefused, match="refused the API key"):
        run(april(), Ledger(fake.url, "lk_wrong"))


@pytest.mark.parametrize("url, ok", [
    ("http://127.0.0.1:8090", True), ("http://localhost:8090", True), ("https://ledger.example.com", True),
    ("http://ledger.example.com", False), ("ftp://x", False), ("ledger.example.com", False),
])
def test_plain_http_only_to_this_machine(url, ok):
    if ok:
        Ledger(url, KEY)
    else:
        with pytest.raises(PushRefused):
            Ledger(url, KEY)


def test_no_key_is_refused():
    with pytest.raises(PushRefused, match=KEY_ENV):
        Ledger("http://127.0.0.1:1", "")


# ------------------------------------------------------- stopping part-way

def test_a_push_that_stops_part_way_completes_when_run_again(fake, ledger):
    fake.fail_on_call = 4  # opening, rows 1 and 2, then row 3 fails
    statement = april()
    with pytest.raises(PushFailed, match=f"stopped at row {statement.transactions[2].row}"):
        run(statement, ledger)
    resumed = run(statement, ledger)  # the balance is now neither the opening nor the closing
    assert (resumed.replayed, resumed.posted) == (2, len(statement.transactions) - 2)
    assert fake.balance(BANK) == statement.closing_balance


def test_the_books_disagreeing_afterwards_is_loud(fake, ledger):
    statement = made(10_000, [5_000])
    original = fake.server.RequestHandlerClass.do_POST

    def and_someone_else_posts(handler):
        original(handler)
        fake.accounts[BANK]["balance"] += 1  # a posting the statement knows nothing about

    fake.server.RequestHandlerClass.do_POST = and_someone_else_posts
    with pytest.raises(PushFailed, match="the books disagree"):
        run(statement, ledger)


# --------------------------------------------------------------------- CLI

def test_cli_push(fake, monkeypatch, capsys):
    monkeypatch.setenv(KEY_ENV, KEY)
    code = cli.main(["push", str(FIXTURES / "hdfc_april_2025.csv"), str(FIXTURES / "hdfc_card_july_2025.csv"),
                     "--ledger-url", fake.url, "--account", str(BANK), "--suspense", str(SUSPENSE), "--no-prompt"])
    out = capsys.readouterr().out
    assert code == 0
    assert "card statements are not pushed yet" in out
    assert "the two agree" in out
    assert fake.balance(BANK) == april().closing_balance


def test_cli_push_needs_the_key_in_the_environment(fake, monkeypatch, capsys):
    monkeypatch.delenv(KEY_ENV, raising=False)
    code = cli.main(["push", str(FIXTURES / "hdfc_april_2025.csv"), "--ledger-url", fake.url,
                     "--account", "1", "--suspense", "2", "--no-prompt"])
    assert code == 2 and KEY_ENV in capsys.readouterr().out
    assert fake.bodies == []
