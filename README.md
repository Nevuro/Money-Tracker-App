# Money Tracker - Vanilla Version

Simple HTML/CSS/JS frontend with a Python FastAPI backend and a SQLite database.

**The API requires a login.** Every endpoint except `/token`, `/setup`,
`/auth/status` and `/health` needs a bearer token, and every row is scoped to the
signed-in account.

## How to Run

```bash
cd backend
pip install -r requirements.txt
python main.py
```

Then open **http://127.0.0.1:8000**. API docs: **http://127.0.0.1:8000/docs**

It listens on `127.0.0.1` only by default. `MONEY_TRACKER_HOST=0.0.0.0` opens it
to the LAN (and then you want HTTPS in front of it, or a VPN).

## First login

There is one account per installation, and there is no default password. Two
ways to create it, in order of preference:

**1. From the environment (unattended).** Set both variables before the first
start and the account exists before the first request:

```bash
MONEY_TRACKER_USERNAME=mohamed MONEY_TRACKER_PASSWORD='a-good-password' python main.py
```

The account is created only if no account exists yet, so leaving the variables
set is harmless on later starts. On Windows:

```bat
set MONEY_TRACKER_USERNAME=mohamed
set MONEY_TRACKER_PASSWORD=a-good-password
python main.py
```

**2. With the one-time setup token (nothing to configure).** Just start it:

```bash
python main.py
```

The console prints a block like this on the first run:

```
================================================================
No account exists yet. Open the app and use the setup form with this token:
    JFdKyKZV9HNVfGj5zORLmHx3lGnMUbNf
(also written to database/.setup_token)
================================================================
```

Open the app, fill in the token, a username and a password (8 characters or
more) in the setup form, and you are signed in. The token is single use: it is
deleted from disk as soon as the account exists, and `/setup` refuses to run
again (409).

After that, sign in at the login screen. The token lasts
`MONEY_TRACKER_TOKEN_MINUTES` (default 7 days); the 🚪 button signs out.

If you lose the password there is no reset flow: stop the app, delete the
`users` row (or the whole database) and create the account again.

## Configuration

Every value is optional.

| Variable | Default | What it does |
|---|---|---|
| `MONEY_TRACKER_USERNAME` / `MONEY_TRACKER_PASSWORD` | unset | Create the account on first start |
| `MONEY_TRACKER_SECRET` | generated | JWT signing key. Generated once and kept in `database/jwt_secret` (mode 0600) when unset |
| `MONEY_TRACKER_DATABASE_URL` | `sqlite:///<repo>/database/money_tracker.db` | Database. The path is resolved from the code, not the working directory |
| `MONEY_TRACKER_HOST` | `127.0.0.1` | Bind address |
| `MONEY_TRACKER_PORT` | `8000` | Port |
| `MONEY_TRACKER_DEBUG` | `false` | Debug logging |
| `MONEY_TRACKER_RELOAD` | `false` | Auto-reloader (development only; never on a shared network) |
| `MONEY_TRACKER_TOKEN_MINUTES` | `10080` (7 days) | Token lifetime |
| `MONEY_TRACKER_CORS_ORIGINS` | unset | Only needed if you serve the frontend from another origin |

## Money

Amounts are stored as whole **piastres** (1 EGP = 100 piastres) in `INTEGER`
columns (`transactions.amount_c`, `budgets.amount_c`) and summed as integers, so
a total is exact. The API and the UI still speak pounds: `amount` goes out as a
JSON number like `123.45`.

## Database

`database/money_tracker.db` is upgraded in place on start (`backend/migrations.py`,
versioned with `PRAGMA user_version`). Version 1 added the login columns to
`users` and converted the old `amount` FLOAT columns to `amount_c` INTEGER
piastres; it copies the file to `database/backups/pre-v0-<timestamp>.db` first
and compares row counts before committing. Rows written before accounts existed
(`user_id = 'default_user'`) are adopted by the first account that is created.

To start over: stop the app and delete `database/money_tracker.db`.

## Features

- Add/Edit/Delete transactions (income & expense)
- Filter by month, account, category, type
- Charts (expense breakdown + monthly income vs expense)
- Category management (add custom categories)
- Budget management with progress bars and alerts
- Export to JSON/CSV
- All data stored in SQLite database

## Tech Stack

- **Frontend**: Vanilla HTML + CSS + JavaScript + Chart.js
- **Backend**: Python FastAPI + SQLAlchemy + SQLite, `python-jose` + `passlib` for auth

## Default Categories

### Income (دخل)
- مرتب (Salary), عمل حر (Freelance), استثمار (Investment)

### Expense (مصروف)
- أكل (Food), مواصلات (Transport), تسوق (Shopping), فواتير (Bills), صحة (Health), تعليم (Education), ترفيه (Entertainment), أخرى (Other)
