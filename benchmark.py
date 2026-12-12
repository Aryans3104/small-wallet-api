#!/usr/bin/env python3
"""Repeatable local SQLite transfer throughput check; run: python3 benchmark.py"""

import argparse
import os
import statistics
import sqlite3
import tempfile
import time

import app


def run_batch(database_path, transfer_count):
    app.DB_PATH = database_path
    app.initialize()
    source = app.create_account()["id"]
    destination = app.create_account()["id"]
    starting_balance = transfer_count + 100
    app.deposit(source, starting_balance)
    app.deposit(destination, starting_balance)
    for _ in range(10):
        app.transfer(source, destination, 1)
        app.transfer(destination, source, 1)

    started = time.perf_counter()
    for index in range(transfer_count):
        from_id, to_id = ((source, destination) if index % 2 == 0
                          else (destination, source))
        app.transfer(from_id, to_id, 1)
    elapsed = time.perf_counter() - started

    with app.connect() as db:
        total = sum(row[0] for row in db.execute("SELECT balance_paise FROM accounts"))
        recorded = db.execute("SELECT COUNT(*) FROM transfers").fetchone()[0]
    if total != 2 * starting_balance or recorded != transfer_count + 20:
        raise RuntimeError("Benchmark integrity check failed")
    return elapsed


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--transfers", type=int, default=1000,
                        help="number of transfers in each timed run (default: 1000)")
    parser.add_argument("--runs", type=int, default=3,
                        help="number of timed runs (default: 3)")
    args = parser.parse_args()
    if args.transfers <= 0 or args.runs <= 0:
        parser.error("--transfers and --runs must be positive")

    original_db_path = app.DB_PATH
    try:
        with tempfile.TemporaryDirectory() as tmp:
            durations = [run_batch(os.path.join(tmp, f"run-{index}.sqlite3"), args.transfers)
                         for index in range(args.runs)]
    finally:
        app.DB_PATH = original_db_path

    median = statistics.median(durations)
    print(f"SQLite {sqlite3.sqlite_version}; transfers/run={args.transfers}; runs={args.runs}")
    print(f"median={median:.3f}s; throughput={args.transfers / median:.0f} transfers/s")
    print("run times=" + ", ".join(f"{duration:.3f}s" for duration in durations))


if __name__ == "__main__":
    main()
