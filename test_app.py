import os
import sqlite3
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
import json

import app


class QuietHandler(app.Handler):
    def log_message(self, fmt, *args):
        pass


class WalletApiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tempdir = tempfile.TemporaryDirectory()
        app.DB_PATH = os.path.join(cls.tempdir.name, "test.sqlite3")
        app.initialize()
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), QuietHandler)
        cls.server_thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.server_thread.start()
        cls.port = cls.server.server_address[1]

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.server_thread.join()
        cls.tempdir.cleanup()

    def http_request(self, method, path, data=None, headers=None):
        conn = HTTPConnection("127.0.0.1", self.port, timeout=5)
        request_headers = dict(headers or {})
        body = None
        if data is not None:
            body = json.dumps(data)
            request_headers["Content-Type"] = "application/json"
        conn.request(method, path, body, request_headers)
        response = conn.getresponse()
        result = json.loads(response.read())
        conn.close()
        return response.status, result

    def new_account(self):
        return app.create_account()["id"]

    def test_http_routes_return_expected_status_and_json(self):
        status, source = app.dispatch("POST", "/accounts")
        self.assertEqual(status, 201)
        status, destination = app.dispatch("POST", "/accounts")
        self.assertEqual(status, 201)

        status, deposited = app.dispatch("POST", f"/accounts/{source['id']}/deposit",
                                         {"amount_paise": 250})
        self.assertEqual(status, 200)
        self.assertEqual(deposited["balance_paise"], 250)

        status, moved = app.dispatch("POST", "/transfers", {
            "source_id": source["id"], "destination_id": destination["id"], "amount_paise": 100
        }, {"Idempotency-Key": "route-test"})
        self.assertEqual(status, 200)
        self.assertEqual(moved["source"]["balance_paise"], 150)
        self.assertEqual(moved["destination"]["balance_paise"], 100)

        status, balance = app.dispatch("GET", f"/accounts/{destination['id']}")
        self.assertEqual(status, 200)
        self.assertEqual(balance["balance_paise"], 100)
        self.assertEqual(app.dispatch("GET", "/health"), (200, {"status": "ok"}))

    def test_http_routes_return_json_errors(self):
        status, error = app.dispatch("POST", "/transfers", {
            "source_id": 99999, "destination_id": 99998, "amount_paise": 1
        })
        self.assertEqual(status, 404)
        self.assertEqual(error, {"error": "Account not found"})
        self.assertEqual(app.dispatch("GET", "/missing"), (404, {"error": "Route not found"}))

    def test_transfer_succeeds_and_moves_exact_amount(self):
        source, destination = self.new_account(), self.new_account()
        app.deposit(source, 1000)
        result = app.transfer(source, destination, 375)
        self.assertEqual(result["source"]["balance_paise"], 625)
        self.assertEqual(result["destination"]["balance_paise"], 375)
        self.assertGreater(result["transfer_id"], 0)

    def test_transfer_without_funds_is_refused_without_balance_changes(self):
        source, destination = self.new_account(), self.new_account()
        with self.assertRaises(app.ApiError) as error:
            app.transfer(source, destination, 1)
        self.assertEqual(error.exception.status, 409)
        with app.connect() as db:
            self.assertEqual(app.account(db, source)["balance_paise"], 0)
            self.assertEqual(app.account(db, destination)["balance_paise"], 0)

    def test_invalid_ids_and_integer_overflow_are_rejected(self):
        with self.assertRaises(app.ApiError) as error:
            app.deposit("1", 10)
        self.assertEqual(error.exception.status, 400)

        account_id = self.new_account()
        with app.connect() as db:
            db.execute("UPDATE accounts SET balance_paise=? WHERE id=?", (app.MAX_INTEGER, account_id))
        with self.assertRaises(app.ApiError) as error:
            app.deposit(account_id, 1)
        self.assertEqual(error.exception.status, 409)
        with app.connect() as db:
            self.assertEqual(app.account(db, account_id)["balance_paise"], app.MAX_INTEGER)

    def test_existing_idempotency_table_is_migrated(self):
        path = os.path.join(self.tempdir.name, "legacy.sqlite3")
        with sqlite3.connect(path) as db:
            db.execute("CREATE TABLE idempotency (key TEXT PRIMARY KEY, response TEXT NOT NULL)")
        original_path, app.DB_PATH = app.DB_PATH, path
        try:
            app.initialize()
            with app.connect() as db:
                columns = {row["name"] for row in db.execute("PRAGMA table_info(idempotency)")}
            self.assertIn("request", columns)
        finally:
            app.DB_PATH = original_path

    def test_idempotency_and_concurrent_transfers_preserve_total(self):
        source, a, b = self.new_account(), self.new_account(), self.new_account()
        app.deposit(source, 100)
        app.transfer(source, a, 40, "once")
        app.transfer(source, a, 40, "once")
        with self.assertRaises(app.ApiError) as error:
            app.transfer(source, b, 40, "once")
        self.assertEqual(error.exception.status, 409)

        def move(destination):
            return app.transfer(source, destination, 20)

        with ThreadPoolExecutor(max_workers=2) as pool:
            list(pool.map(move, (a, b)))
        with app.connect() as db:
            balances = [app.account(db, i)["balance_paise"] for i in (source, a, b)]
        self.assertEqual(sum(balances), 100)
        self.assertEqual(balances, [20, 60, 20])

    def test_transfer_history_is_append_only_and_idempotent(self):
        source, destination = self.new_account(), self.new_account()
        app.deposit(source, 100)
        first = app.transfer(source, destination, 25, "history-once")
        replay = app.transfer(source, destination, 25, "history-once")
        self.assertEqual(first["transfer_id"], replay["transfer_id"])
        self.assertEqual(first["created_at"], replay["created_at"])

        outgoing = app.transaction_history(source)
        incoming = app.transaction_history(destination)
        self.assertEqual(len(outgoing), 1)
        self.assertEqual(outgoing[0]["direction"], "outgoing")
        self.assertEqual(outgoing[0]["counterparty_id"], destination)
        self.assertEqual(incoming[0]["direction"], "incoming")
        self.assertEqual(incoming[0]["counterparty_id"], source)
        with app.connect() as db:
            with self.assertRaises(sqlite3.IntegrityError):
                db.execute("UPDATE transfers SET amount_paise=1 WHERE id=?", (first["transfer_id"],))

    def test_real_http_server_contract(self):
        status, source = self.http_request("POST", "/accounts")
        self.assertEqual(status, 201)
        status, destination = self.http_request("POST", "/accounts")
        self.assertEqual(status, 201)
        status, deposited = self.http_request("POST", f"/accounts/{source['id']}/deposit",
                                              {"amount_paise": 50})
        self.assertEqual(status, 200)
        self.assertEqual(deposited["balance_paise"], 50)
        status, moved = self.http_request("POST", "/transfers", {
            "source_id": source["id"], "destination_id": destination["id"], "amount_paise": 20
        }, {"Idempotency-Key": "http-transfer"})
        self.assertEqual(status, 200)
        self.assertEqual(moved["source"]["balance_paise"], 30)
        status, replay = self.http_request("POST", "/transfers", {
            "source_id": source["id"], "destination_id": destination["id"], "amount_paise": 20
        }, {"Idempotency-Key": "http-transfer"})
        self.assertEqual(status, 200)
        self.assertEqual(replay["transfer_id"], moved["transfer_id"])
        status, refused = self.http_request("POST", "/transfers", {
            "source_id": source["id"], "destination_id": destination["id"], "amount_paise": 31
        })
        self.assertEqual(status, 409)
        self.assertEqual(refused["error"], "Insufficient funds")
        status, history = self.http_request("GET", f"/accounts/{source['id']}/transactions?limit=10")
        self.assertEqual(status, 200)
        self.assertEqual(history["transactions"][0]["transfer_id"], moved["transfer_id"])
        self.assertEqual(self.http_request("GET", "/health"), (200, {"status": "ok"}))


if __name__ == "__main__":
    unittest.main()
