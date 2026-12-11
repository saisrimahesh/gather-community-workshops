# Gather Community Workshops

A beginner-friendly event booking app built with Python, SQLite, and a static HTML/CSS/JavaScript frontend. Guests can discover workshops and reserve seats; hosts can create events and manage attendance; admins can approve events.

## Features

- Account registration and sign-in with hashed passwords
- Workshop search, filters, saved events, and seat availability
- Reservations, cancellation rules, host cancellation, and check-in
- SQLite persistence with safe parameterized queries
- Duplicate active reservation protection and concurrent last-seat handling
- Demo payment choices only; no real card processing
- Responsive pages with retry and empty states

## Requirements

- Python 3.10 or newer
- Install the development test dependency:

```powershell
python -m pip install -r requirements.txt
```

## Run locally

From the project directory:

```powershell
$env:GATHER_PORT = '8002'
python server.py
```

Open <http://127.0.0.1:8002/>. The database defaults to `%LOCALAPPDATA%\Gather\gather.db` on Windows. Set `GATHER_DATABASE` to use another location. For a fresh database, an administrator can be bootstrapped by setting `GATHER_ADMIN_EMAIL` and `GATHER_ADMIN_PASSWORD` before the first server start. Keep real credentials in environment variables; do not commit them.

## Run tests

```powershell
python -m pytest -q
```

The tests use temporary SQLite databases and an ephemeral local HTTP server.

## Project layout

- `server.py` — HTTP API, SQLite schema/migrations, authentication, reservations, and validation
- `index.html` — static frontend
- `test_server.py` — API and concurrency tests
- `requirements.txt` — development test dependency
- `REPORT.md` — QA summary and verification notes

## Learning and contribution

Issues and pull requests are welcome. Start by describing the change, then add or update a test when behavior changes. This project is a learning demo: payment options are simulated and must not be used to collect or process real payment details.

## License

MIT; see [LICENSE](LICENSE).
