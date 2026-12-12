#!/usr/bin/env python3
"""Small, persistent wallet API. Run with: python3 app.py"""

import json
import os
import sqlite3
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

DB_PATH = os.environ.get("WALLET_DB", "wallet.sqlite3")


def connect():
    db = sqlite3.connect(DB_PATH, timeout=10, isolation_level=None)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys = ON")
    return db


def initialize():
    with connect() as db:
        db.executescript("""
            CREATE TABLE IF NOT EXISTS accounts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                balance_paise INTEGER NOT NULL DEFAULT 0 CHECK(balance_paise >= 0)
            );
            CREATE TABLE IF NOT EXISTS idempotency (
                key TEXT PRIMARY KEY,
                response TEXT NOT NULL
            );
        """)


class ApiError(Exception):
    def __init__(self, status, message):
        self.status, self.message = status, message


def account(db, account_id):
    row = db.execute("SELECT id, balance_paise FROM accounts WHERE id=?", (account_id,)).fetchone()
    if row is None:
        raise ApiError(404, "Account not found")
    return dict(row)


def create_account():
    with connect() as db:
        cur = db.execute("INSERT INTO accounts DEFAULT VALUES")
        return {"id": cur.lastrowid, "balance_paise": 0}


def deposit(account_id, amount):
    if type(amount) is not int or amount <= 0:
        raise ApiError(400, "amount_paise must be a positive integer")
    with connect() as db:
        db.execute("BEGIN IMMEDIATE")
        account(db, account_id)
        db.execute("UPDATE accounts SET balance_paise=balance_paise+? WHERE id=?", (amount, account_id))
        return account(db, account_id)


def transfer(source, destination, amount, key=None):
    if type(amount) is not int or amount <= 0:
        raise ApiError(400, "amount_paise must be a positive integer")
    if source == destination:
        raise ApiError(400, "source and destination must differ")
    with connect() as db:
        db.execute("BEGIN IMMEDIATE")
        if key:
            saved = db.execute("SELECT response FROM idempotency WHERE key=?", (key,)).fetchone()
            if saved:
                return json.loads(saved["response"])
        src, dst = account(db, source), account(db, destination)
        if src["balance_paise"] < amount:
            raise ApiError(409, "Insufficient funds")
        db.execute("UPDATE accounts SET balance_paise=balance_paise-? WHERE id=?", (amount, source))
        db.execute("UPDATE accounts SET balance_paise=balance_paise+? WHERE id=?", (amount, destination))
        result = {"source": account(db, source), "destination": account(db, destination)}
        if key:
            db.execute("INSERT INTO idempotency(key,response) VALUES(?,?)", (key, json.dumps(result)))
        return result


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
        parts = urlparse(self.path).path.strip("/").split("/")
        try:
            if len(parts) == 2 and parts[0] == "accounts":
                with connect() as db:
                    result = account(db, int(parts[1]))
                self.send_json(200, result)
            else:
                raise ApiError(404, "Route not found")
        except ValueError:
            self.send_json(400, {"error": "Account id must be an integer"})
        except ApiError as exc:
            self.send_json(exc.status, {"error": exc.message})

    def do_POST(self):
        parts = urlparse(self.path).path.strip("/").split("/")
        try:
            data = self.body()
            if self.path.rstrip("/") == "/accounts":
                self.send_json(201, create_account())
            elif len(parts) == 3 and parts[0] == "accounts" and parts[2] == "deposit":
                result = deposit(int(parts[1]), data.get("amount_paise"))
                self.send_json(200, result)
            elif self.path.rstrip("/") == "/transfers":
                result = transfer(data.get("source_id"), data.get("destination_id"),
                                  data.get("amount_paise"), self.headers.get("Idempotency-Key"))
                self.send_json(200, result)
            else:
                raise ApiError(404, "Route not found")
        except ValueError:
            self.send_json(400, {"error": "Account ids must be integers"})
        except AttributeError:
            self.send_json(400, {"error": "Request body must be a JSON object"})
        except ApiError as exc:
            self.send_json(exc.status, {"error": exc.message})

    def log_message(self, fmt, *args):
        print("%s - %s" % (self.address_string(), fmt % args))


if __name__ == "__main__":
    initialize()
    host, port = os.environ.get("WALLET_HOST", "127.0.0.1"), int(os.environ.get("PORT", "8000"))
    print(f"Wallet API listening on http://{host}:{port}")
    ThreadingHTTPServer((host, port), Handler).serve_forever()
