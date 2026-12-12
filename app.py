#!/usr/bin/env python3
"""Small, persistent wallet API. Run with: python3 app.py"""

import json
import os
import sqlite3
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

DB_PATH = os.environ.get("WALLET_DB", "wallet.sqlite3")
MAX_INTEGER = 2**63 - 1
SQLITE_HAS_RETURNING = sqlite3.sqlite_version_info >= (3, 35, 0)


@contextmanager
def connect():
    db = sqlite3.connect(DB_PATH, timeout=10, isolation_level=None)
    db.row_factory = sqlite3.Row
    try:
        db.execute("PRAGMA foreign_keys = ON")
        yield db
        if db.in_transaction:
            db.commit()
    except Exception:
        if db.in_transaction:
            db.rollback()
        raise
    finally:
        db.close()


def initialize():
    with connect() as db:
        db.execute("PRAGMA journal_mode = WAL")
        db.executescript("""
            CREATE TABLE IF NOT EXISTS accounts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                balance_paise INTEGER NOT NULL DEFAULT 0 CHECK(balance_paise >= 0)
            );
            CREATE TABLE IF NOT EXISTS idempotency (
                key TEXT PRIMARY KEY,
                request TEXT NOT NULL DEFAULT '',
                response TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS transfers (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                source_id INTEGER NOT NULL REFERENCES accounts(id),
                destination_id INTEGER NOT NULL REFERENCES accounts(id),
                amount_paise INTEGER NOT NULL CHECK(amount_paise > 0),
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );
            CREATE INDEX IF NOT EXISTS transfers_source_history_idx
                ON transfers(source_id, id DESC);
            CREATE INDEX IF NOT EXISTS transfers_destination_history_idx
                ON transfers(destination_id, id DESC);
            CREATE TRIGGER IF NOT EXISTS transfers_no_update
            BEFORE UPDATE ON transfers
            BEGIN
                SELECT RAISE(ABORT, 'transfer history is append-only');
            END;
            CREATE TRIGGER IF NOT EXISTS transfers_no_delete
            BEFORE DELETE ON transfers
            BEGIN
                SELECT RAISE(ABORT, 'transfer history is append-only');
            END;
        """)
        columns = {row["name"] for row in db.execute("PRAGMA table_info(idempotency)")}
        if "request" not in columns:
            db.execute("ALTER TABLE idempotency ADD COLUMN request TEXT NOT NULL DEFAULT ''")


class ApiError(Exception):
    def __init__(self, status, message):
        self.status, self.message = status, message


def validate_account_id(account_id):
    if type(account_id) is not int or account_id <= 0:
        raise ApiError(400, "account id must be a positive integer")


def account(db, account_id):
    validate_account_id(account_id)
    row = db.execute("SELECT id, balance_paise FROM accounts WHERE id=?", (account_id,)).fetchone()
    if row is None:
        raise ApiError(404, "Account not found")
    return dict(row)


def change_balance(db, account_id, delta):
    if SQLITE_HAS_RETURNING:
        row = db.execute(
            "UPDATE accounts SET balance_paise=balance_paise+? WHERE id=? "
            "RETURNING id, balance_paise",
            (delta, account_id),
        ).fetchone()
        if row is None:
            raise ApiError(404, "Account not found")
        return dict(row)
    db.execute("UPDATE accounts SET balance_paise=balance_paise+? WHERE id=?", (delta, account_id))
    return account(db, account_id)


def create_account():
    with connect() as db:
        cur = db.execute("INSERT INTO accounts DEFAULT VALUES")
        return {"id": cur.lastrowid, "balance_paise": 0}


def deposit(account_id, amount):
    validate_account_id(account_id)
    if type(amount) is not int or amount <= 0 or amount > MAX_INTEGER:
        raise ApiError(400, "amount_paise must be a positive integer")
    with connect() as db:
        db.execute("BEGIN IMMEDIATE")
        current = account(db, account_id)
        if current["balance_paise"] > MAX_INTEGER - amount:
            raise ApiError(409, "Balance limit exceeded")
        return change_balance(db, account_id, amount)


def transfer(source, destination, amount, key=None):
    validate_account_id(source)
    validate_account_id(destination)
    if type(amount) is not int or amount <= 0 or amount > MAX_INTEGER:
        raise ApiError(400, "amount_paise must be a positive integer")
    if key is not None and (not key or len(key) > 255):
        raise ApiError(400, "Idempotency-Key must contain 1 to 255 characters")
    if source == destination:
        raise ApiError(400, "source and destination must differ")
    request = None
    if key is not None:
        request = json.dumps({
            "source_id": source,
            "destination_id": destination,
            "amount_paise": amount,
        }, sort_keys=True, separators=(",", ":"))
    with connect() as db:
        db.execute("BEGIN IMMEDIATE")
        if key is not None:
            saved = db.execute("SELECT request, response FROM idempotency WHERE key=?", (key,)).fetchone()
            if saved:
                if saved["request"] and saved["request"] != request:
                    raise ApiError(409, "Idempotency-Key was already used for a different request")
                return json.loads(saved["response"])
        src, dst = account(db, source), account(db, destination)
        if src["balance_paise"] < amount:
            raise ApiError(409, "Insufficient funds")
        if dst["balance_paise"] > MAX_INTEGER - amount:
            raise ApiError(409, "Balance limit exceeded")
        source_after = change_balance(db, source, -amount)
        destination_after = change_balance(db, destination, amount)
        if SQLITE_HAS_RETURNING:
            cur = db.execute(
                "INSERT INTO transfers(source_id,destination_id,amount_paise) VALUES(?,?,?) "
                "RETURNING id, created_at",
                (source, destination, amount),
            )
            row = cur.fetchone()
            transfer_id, created_at = row["id"], row["created_at"]
        else:
            cur = db.execute(
                "INSERT INTO transfers(source_id,destination_id,amount_paise) VALUES(?,?,?)",
                (source, destination, amount),
            )
            transfer_id = cur.lastrowid
            created_at = db.execute("SELECT created_at FROM transfers WHERE id=?",
                                     (transfer_id,)).fetchone()["created_at"]
        result = {"transfer_id": transfer_id, "created_at": created_at,
                  "source": source_after, "destination": destination_after}
        if key is not None:
            db.execute("INSERT INTO idempotency(key,request,response) VALUES(?,?,?)",
                       (key, request, json.dumps(result)))
        return result


def transaction_history(account_id, limit=20):
    validate_account_id(account_id)
    if type(limit) is not int or not 1 <= limit <= 100:
        raise ApiError(400, "limit must be between 1 and 100")
    with connect() as db:
        account(db, account_id)
        rows = db.execute("""
            SELECT id, source_id, destination_id, amount_paise, created_at
            FROM transfers
            WHERE source_id=? OR destination_id=?
            ORDER BY id DESC
            LIMIT ?
        """, (account_id, account_id, limit)).fetchall()
    return [{
        "transfer_id": row["id"],
        "direction": "outgoing" if row["source_id"] == account_id else "incoming",
        "counterparty_id": row["destination_id"] if row["source_id"] == account_id else row["source_id"],
        "amount_paise": row["amount_paise"],
        "created_at": row["created_at"],
    } for row in rows]


def dispatch(method, path, data=None, headers=None):
    """Route an HTTP request and return its status and JSON response body."""
    parsed = urlparse(path)
    query = parse_qs(parsed.query)
    path = parsed.path.rstrip("/") or "/"
    parts = path.strip("/").split("/")
    headers = headers or {}

    try:
        if method == "GET" and path == "/health":
            return 200, {"status": "ok"}
        if method == "GET" and len(parts) == 3 and parts[0] == "accounts" and parts[2] == "transactions":
            try:
                account_id = int(parts[1])
                limit = int(query.get("limit", ["20"])[0])
            except ValueError:
                raise ApiError(400, "account id and limit must be integers")
            return 200, {"account_id": account_id,
                         "transactions": transaction_history(account_id, limit)}
        if method == "GET" and len(parts) == 2 and parts[0] == "accounts":
            try:
                account_id = int(parts[1])
            except ValueError:
                raise ApiError(400, "Account id must be an integer")
            with connect() as db:
                return 200, account(db, account_id)
        if method == "POST" and path == "/accounts":
            return 201, create_account()
        if method == "POST" and len(parts) == 3 and parts[0] == "accounts" and parts[2] == "deposit":
            if not isinstance(data, dict):
                raise ApiError(400, "Request body must be a JSON object")
            try:
                account_id = int(parts[1])
            except ValueError:
                raise ApiError(400, "Account id must be an integer")
            return 200, deposit(account_id, data.get("amount_paise"))
        if method == "POST" and path == "/transfers":
            if not isinstance(data, dict):
                raise ApiError(400, "Request body must be a JSON object")
            return 200, transfer(data.get("source_id"), data.get("destination_id"),
                                 data.get("amount_paise"), headers.get("Idempotency-Key"))
        raise ApiError(404, "Route not found")
    except ApiError as exc:
        return exc.status, {"error": exc.message}


class Handler(BaseHTTPRequestHandler):
    def send_json(self, status, payload):
        data = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def body(self):
        try:
            return json.loads(self.rfile.read(int(self.headers.get("Content-Length", "0"))))
        except (ValueError, json.JSONDecodeError):
            raise ApiError(400, "Request body must be valid JSON")

    def do_GET(self):
        status, result = dispatch("GET", self.path)
        self.send_json(status, result)

    def do_POST(self):
        try:
            route = urlparse(self.path).path.rstrip("/") or "/"
            parts = route.strip("/").split("/")
            needs_body = route == "/transfers" or (
                len(parts) == 3 and parts[0] == "accounts" and parts[2] == "deposit"
            )
            body = self.body() if needs_body else None
        except ApiError as exc:
            self.send_json(exc.status, {"error": exc.message})
            return
        status, result = dispatch("POST", self.path, body, self.headers)
        self.send_json(status, result)

    def log_message(self, fmt, *args):
        print("%s - %s" % (self.address_string(), fmt % args))


if __name__ == "__main__":
    initialize()
    host, port = os.environ.get("WALLET_HOST", "127.0.0.1"), int(os.environ.get("PORT", "8000"))
    print(f"Wallet API listening on http://{host}:{port}")
    ThreadingHTTPServer((host, port), Handler).serve_forever()
