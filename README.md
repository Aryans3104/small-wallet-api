# Small wallet API

A small Python 3 wallet service. Balances and amounts are integer paise. SQLite persists data across restarts; transfer updates and their append-only history record commit in one write transaction. WAL mode lets readers continue while a writer is active.

## Run

```sh
python3 app.py
```

The API listens at `http://127.0.0.1:8000`. Set `PORT` to change the port, `WALLET_HOST` to change the bind address, or `WALLET_DB` to choose the SQLite file. `POST /accounts` needs no request body.

## Public demo deployment

The repository includes a Render Blueprint in `render.yaml`. Create a Blueprint deployment from this repository to get a public HTTPS URL. The free web service sleeps after 15 minutes without traffic and takes about a minute to wake; its local SQLite file is lost on sleep, restart, or redeploy, so the demo starts with empty accounts again. The API has no authentication and is intended only for fake-balance demonstrations. Persistent disk storage requires paid compute.

## Endpoints

- `POST /accounts` — create an account; returns `id` and `balance_paise`.
- `POST /accounts/{id}/deposit` — JSON `{"amount_paise": 500}`.
- `POST /transfers` — JSON `{"source_id": 1, "destination_id": 2, "amount_paise": 125}`.
- `GET /accounts/{id}` — read an account and its balance.
- `GET /accounts/{id}/transactions?limit=20` — read up to 100 recent transfers, newest first.
- `GET /health` — lightweight health check; returns `{"status": "ok"}`.

The transaction history response includes each transfer ID, `incoming`/`outgoing` direction, counterparty ID, amount, and UTC timestamp. Each successful transfer and its balance changes are committed together; history rows reject updates and deletes.

Transfers with an `Idempotency-Key` header are applied once; an identical retry returns the original result, while reusing a key for different transfer details returns HTTP 409. IDs and amounts must be positive integers expressed in paise. Errors use a JSON `error` field: invalid input returns HTTP 400, missing accounts return 404, and insufficient funds or an account balance limit return 409. Existing databases are migrated to store idempotency request details.

## Check

```sh
python3 -m unittest -v
```

GitHub Actions runs the same suite on pushes and pull requests.

For a local throughput sample, run `python3 benchmark.py --transfers 1000`. It uses a temporary database, checks that balances and ledger rows remain consistent, and reports the median transfer rate across three runs. Results depend on the machine and are not a CI performance target.

## One thing I'd change

For a larger service, I would add authentication and request-level authorization so clients can access only their own accounts.


## Try it with curl

This shell example creates two accounts, deposits 1,000 paise, transfers 250 paise, then reads the source balance and history.

```sh
BASE_URL=${BASE_URL:-http://127.0.0.1:8000}
source=$(curl -sS -X POST "$BASE_URL/accounts")
destination=$(curl -sS -X POST "$BASE_URL/accounts")
source_id=$(printf '%s' "$source" | python3 -c 'import json,sys; print(json.load(sys.stdin)["id"])')
destination_id=$(printf '%s' "$destination" | python3 -c 'import json,sys; print(json.load(sys.stdin)["id"])')
curl -sS -X POST "$BASE_URL/accounts/$source_id/deposit" -H 'Content-Type: application/json' -d '{"amount_paise":1000}'
curl -sS -X POST "$BASE_URL/transfers" -H 'Content-Type: application/json' -H "Idempotency-Key: $(python3 -c 'import uuid; print(uuid.uuid4())')" -d "{\"source_id\":$source_id,\"destination_id\":$destination_id,\"amount_paise\":250}"
curl -sS "$BASE_URL/accounts/$source_id"
curl -sS "$BASE_URL/accounts/$source_id/transactions?limit=20"
```

For the live demo, prefix the block with `BASE_URL=https://small-wallet-api-iv7q.onrender.com`. Free demo data may reset after sleep or restart.
