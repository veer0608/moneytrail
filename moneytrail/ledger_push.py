"""Post a reconciled statement into a double-entry ledger.

The ledger is github.com/veer0608/ledger: a Postgres ledger with an HTTP API,
API keys and idempotent transfers. moneytrail proves a statement adds up; the
ledger keeps the books. This is the bridge, and it only ever crosses after
the proof:

- **Nothing is posted unless the statement reconciles.** The gate that
  stamps the certificate is the same gate that lets rows into the books.
- **Each row is one transfer** between the client's bank account and a
  suspense account, the same shape as the Tally export: deposits come out of
  suspense, withdrawals go into it, and moving suspense entries to the right
  expense or party is the accountant's judgement, not a guess made here.
- **Every row has an idempotency key** built from the row itself (account,
  date, direction, amount, running balance, narration). Pushing the same
  statement again replays every row and moves nothing.
- **Statements must chain.** The ledger account must be brand new (then one
  opening-balance posting goes in first), or already hold exactly the
  balance after some leading run of this statement's rows: none of them
  (the last statement closed where this one opens), all of them (a re-push),
  or the first few (a push that stopped part-way, or a download that
  overlaps the last one). A balance can match by coincidence, so the
  account's latest entries must also be those rows, by amount and memo.
  Anything else, such as a gap between statements, is refused before a
  single row is posted.
- **The two systems must agree at the end.** After posting, the ledger's
  balance must equal the closing balance the bank printed. If it does not,
  the push says so loudly.

Two things that look like they belong and do not:

- The bank reference (UTR) is written into the memo, not sent as the
  ledger's external_ref. When both sides of one payment are imported, the
  payer's and the payee's statements carry the same UTR, and the ledger's
  one-posting-per-reference rule would refuse the second, correct, posting.
  The row keys already make re-imports safe.
- The statement date is in the memo, not the posting's timestamp. The ledger
  stamps a posting with when it was posted, and has no back-dating, on
  purpose.

Transfers go one HTTP call at a time, so a push that fails half-way leaves
the rows before the failure posted. Running it again is the recovery: those
rows replay, and the rest are posted.

This is the second place a statement leaves the machine, after `ask --model`,
and it follows the same rule: only when explicitly asked. The ledger's URL is
given on the command line every time, never read from the environment or a
config file, so no setting can quietly start sending statements somewhere.
Plain http is allowed only to this machine; anywhere else must be https. The
hosted converter never pushes: it promises no database, and this is one.

Stdlib only: urllib and json, like the rest of the core.
"""

from __future__ import annotations

import hashlib
import json
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field

from .models import Statement, Transaction
from .money import Paise, format_paise
from .reconcile import is_tautological, reconcile

KEY_ENV = "MONEYTRAIL_LEDGER_KEY"
LOCAL_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})


class PushRefused(Exception):
    """The push was stopped before anything was posted."""


class PushFailed(Exception):
    """The push stopped part-way or the books disagree afterwards. Rerunning is safe."""


@dataclass
class PushResult:
    statement: Statement
    posted: int = 0
    replayed: int = 0
    opening_posted: bool = False
    ledger_balance: Paise = 0
    notes: list[str] = field(default_factory=list)

    @property
    def rows(self) -> int:
        return self.posted + self.replayed


class Ledger:
    """A thin client for the ledger API. One instance per base URL and key."""

    def __init__(self, url: str, key: str, timeout: float = 30.0) -> None:
        parts = urllib.parse.urlsplit(url or "")
        if parts.scheme not in ("http", "https") or not parts.hostname:
            raise PushRefused(f"not a ledger URL: {url!r} (expected something like https://ledger.example.com)")
        if parts.scheme == "http" and parts.hostname not in LOCAL_HOSTS:
            raise PushRefused(f"refusing to send a statement over plain http to {parts.hostname}; use https")
        if not key:
            raise PushRefused(f"no ledger API key: set {KEY_ENV} (it is never taken on the command line)")
        self.url = url.rstrip("/")
        self.key = key
        self.timeout = timeout

    def call(self, method: str, path: str, body: dict | None = None,
             idempotency_key: str | None = None) -> tuple[int, dict]:
        headers = {"Authorization": f"Bearer {self.key}", "Accept": "application/json"}
        data = None
        if body is not None:
            headers["Content-Type"] = "application/json"
            data = json.dumps(body).encode()
        if idempotency_key:
            headers["Idempotency-Key"] = idempotency_key
        request = urllib.request.Request(self.url + path, data=data, method=method, headers=headers)
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                return response.status, json.loads(response.read() or b"{}")
        except urllib.error.HTTPError as error:
            try:
                payload = json.loads(error.read() or b"{}")
            except ValueError:
                payload = {}
            return error.code, payload
        except (urllib.error.URLError, OSError) as error:
            raise PushRefused(f"cannot reach the ledger at {self.url}: {getattr(error, 'reason', error)}") from None

    def account(self, account_id: int) -> dict:
        status, payload = self.call("GET", f"/accounts/{account_id}")
        if status == 401:
            raise PushRefused("the ledger refused the API key (missing, unknown or revoked)")
        if status == 404:
            raise PushRefused(f"ledger account {account_id} not found, or this key may not use it")
        if status != 200:
            raise PushRefused(f"ledger account {account_id}: HTTP {status} {payload.get('detail', '')}".rstrip())
        return payload

    def recent(self, account_id: int, limit: int) -> list[dict]:
        """The account's latest entries, newest first (amount and memo among them)."""
        status, payload = self.call("GET", f"/accounts/{account_id}/statement?limit={max(1, min(limit, 1000))}")
        if status != 200:
            raise PushRefused(f"cannot read ledger account {account_id}'s history: HTTP {status}")
        return payload.get("entries", [])

    def transfer(self, key: str, source: int, target: int, amount: Paise, memo: str) -> bool:
        """Post one transfer. True if it is new, False if the ledger replayed an earlier one."""
        status, payload = self.call("POST", "/transfers", {
            "from_account": source, "to_account": target, "amount": amount, "memo": memo,
        }, idempotency_key=key)
        if status in (200, 201):
            return status == 201
        raise PushFailed(f"the ledger refused a transfer ({status} {payload.get('error', '')}): "
                         f"{payload.get('detail', '')}")


def _clean(text: str, limit: int = 500) -> str:
    """One line, no control characters (the ledger refuses them), within the memo limit."""
    return " ".join("".join(ch if ch >= " " else " " for ch in text).split())[:limit]


def row_key(account_id: int, txn: Transaction, occurrence: int) -> str:
    """The idempotency key for one row: the same row always gets the same key.

    The running balance makes two otherwise identical rows (two Rs 50 tea
    payments on one day) distinct; `occurrence` covers formats that print no
    balance at all.
    """
    parts = (account_id, txn.date.isoformat(), txn.direction.value, txn.amount,
             "" if txn.balance is None else txn.balance, _clean(txn.narration), occurrence)
    return "moneytrail-" + hashlib.sha256("|".join(map(str, parts)).encode()).hexdigest()[:40]


def _memo(txn: Transaction) -> str:
    return _clean(f"{txn.date.isoformat()} {txn.narration}")


def _already_in(rows: list[tuple[Paise, str]], opening: Paise, balance: Paise, recent: list[dict]) -> int | None:
    """How many of this statement's rows the ledger already holds, or None if it does not follow on.

    The ledger may hold none of them (the last statement closed where this one
    opens), all of them (a re-push), or the first k (a push that stopped
    part-way, or an earlier statement that overlapped this one). A balance
    alone could match by coincidence, so the account's latest k entries must
    also be exactly rows 1..k, by amount and memo, before any row is posted.
    """
    running = [opening]
    for signed, _ in rows:
        running.append(running[-1] + signed)
    for k in range(len(rows), -1, -1):
        if running[k] != balance:
            continue
        tail = [(entry["amount"], entry.get("memo") or "") for entry in reversed(recent[:k])]
        if tail == rows[:k]:
            return k
    return None


def _keys(statement: Statement, account_id: int) -> list[str]:
    seen: dict[tuple, int] = {}
    keys = []
    for txn in statement.transactions:
        ident = (txn.date, txn.direction, txn.amount, txn.balance, _clean(txn.narration))
        seen[ident] = seen.get(ident, 0) + 1
        keys.append(row_key(account_id, txn, seen[ident]))
    return keys


def push(statement: Statement, ledger: Ledger, *, account_id: int, suspense_id: int) -> PushResult:
    """Post one reconciled statement. Raises PushRefused before posting anything if it should not go in."""
    check = reconcile(statement)
    if not check.ok:
        raise PushRefused(f"{statement.source.name} did not reconcile, so nothing was posted:\n"
                          + "\n".join(f"  [{d.kind}] {d.describe()}" for d in check.discrepancies))
    if account_id == suspense_id:
        raise PushRefused("the bank account and the suspense account must be different accounts")

    account = ledger.account(account_id)
    suspense = ledger.account(suspense_id)
    if not suspense["allow_negative"]:
        raise PushRefused(f"suspense account {suspense_id} must be one that may go negative "
                          f"(the ledger owner makes those: python -m ledger.migrate --system-account)")
    if account["currency"] != suspense["currency"]:
        raise PushRefused(f"account {account_id} is {account['currency']} but suspense {suspense_id} "
                          f"is {suspense['currency']}")

    # A ledger account with a floor cannot follow a statement that goes overdrawn;
    # find that out now, not half-way through posting.
    running = lowest = statement.opening_balance
    for txn in statement.transactions:
        running += txn.signed
        lowest = min(lowest, running)
    if lowest < 0 and not account["allow_negative"]:
        raise PushRefused(f"the statement goes overdrawn (lowest {format_paise(lowest)}), and ledger account "
                          f"{account_id} may not go negative")

    result = PushResult(statement)
    if is_tautological(statement):
        result.notes.append("both endpoints were derived from the rows, so the first and last row "
                            "are not independently checked")
    before = account["balance"]
    rows = [(txn.signed, _memo(txn)) for txn in statement.transactions]
    recent = ledger.recent(account_id, len(rows) + 1)
    if not recent and before == 0 and statement.opening_balance != 0:
        opening = statement.opening_balance
        key = f"moneytrail-opening-{account_id}-{statement.period_start or statement.transactions[0].date}"
        memo = _clean(f"opening balance from {statement.bank} statement {statement.source.name}")
        source, target = (suspense_id, account_id) if opening > 0 else (account_id, suspense_id)
        result.opening_posted = ledger.transfer(key, source, target, abs(opening), memo)
    elif recent and _already_in(rows, statement.opening_balance, before, recent) is None:
        raise PushRefused(
            f"ledger account {account_id} holds {format_paise(before)}, but this statement opens at "
            f"{format_paise(statement.opening_balance)}, and the account's latest entries are not this "
            f"statement's first rows. A statement in between is missing, or this one overlaps one pushed "
            f"from elsewhere. Nothing was posted.")

    for txn, key in zip(statement.transactions, _keys(statement, account_id)):
        source, target = (suspense_id, account_id) if txn.signed > 0 else (account_id, suspense_id)
        try:
            new = ledger.transfer(key, source, target, txn.amount, _memo(txn))
        except PushFailed as error:
            raise PushFailed(f"{error}\n  stopped at row {txn.row}; {result.rows} row(s) before it are in the "
                             f"ledger. Fix the cause and push again: those rows will replay.") from None
        if new:
            result.posted += 1
        else:
            result.replayed += 1

    result.ledger_balance = ledger.account(account_id)["balance"]
    if result.ledger_balance != statement.closing_balance:
        raise PushFailed(f"the books disagree: ledger account {account_id} holds "
                         f"{format_paise(result.ledger_balance)}, the statement closes at "
                         f"{format_paise(statement.closing_balance)}. Something else posted to that account.")
    return result
