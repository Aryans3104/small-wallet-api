# Small wallet API

A small Python 3 wallet service. Balances and amounts are integer paise. SQLite persists data across restarts; transfer updates run in a write transaction so concurrent transfers cannot spend the same funds.

## Run

```sh
python3 app.py
```

The API listens at `http://127.0.0.1:8000`. Set `PORT` to change the port, `WALLET_HOST` to change the bind address, or `WALLET_DB` to choose the SQLite file. `POST /accounts` needs no request body.

## Endpoints

- `POST /accounts` — create an account; returns `id` and `balance_paise`.
- `POST /accounts/{id}/deposit` — JSON `{"amount_paise": 500}`.
- `POST /transfers` — JSON `{"source_id": 1, "destination_id": 2, "amount_paise": 125}`.
- `GET /accounts/{id}` — read an account and its balance.
- `GET /health` — lightweight health check; returns `{"status": "ok"}`.

Transfers with an `Idempotency-Key` header are applied once; an identical retry returns the original result, while reusing a key for different transfer details returns HTTP 409. IDs and amounts must be positive integers expressed in paise. Errors use a JSON `error` field: invalid input returns HTTP 400, missing accounts return 404, and insufficient funds or an account balance limit return 409. Existing databases are migrated to store idempotency request details.

## Check

```sh
python3 -m unittest -v
```

GitHub Actions runs the same suite on pushes and pull requests.

## One thing I'd change

For a larger service, I would add authentication and request-level authorization so clients can access only their own accounts.
