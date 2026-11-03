# SelfUniBot — AI maintenance handoff

Verified: 2026-11-03, after the V5.1 clean-chat fix. This is an existing Persian
Bale university cafeteria bot, not a Telegram bot or a web application.

## Runtime and entry points

- Python 3.11+ language features; verification used Python 3.13 on Windows.
- Dependencies: SQLAlchemy 2, httpx, python-dotenv, jdatetime, Pillow, tzdata;
  pytest for tests. Exact constraints are in `requirements.txt`.
- Current local environment: `venv/Scripts/python.exe` (README also shows `.venv`).
- Run: `venv\Scripts\python.exe main.py`. `--init-db` initializes/migrates the
  configured database; it is not read-only. `--delete-webhook` changes live Bale
  configuration. Normal startup refuses an existing webhook.
- `.env`: `BOT_TOKEN`, `SUPER_ADMIN_IDS`, `DATABASE_URL`, and options in
  `Config.load()`. Do not print or commit secrets, databases, WAL files or backups.
- SQLite only, timezone `Asia/Tehran`, prices in rials. One polling instance per
  database, enforced with a file lock. Do not launch a second production poller.

## Code map

| File / directory | Responsibility |
| --- | --- |
| `main.py` | Trusted private-update parsing, deduplication, polling, maintenance, outbox delivery |
| `navigation.py` | The single UI manager: active message, Back history, tokens, cleanup and delivery fallbacks |
| `handlers/__init__.py` | `Context.respond()` queues navigation; dispatcher invokes one handler |
| `handlers/{users,food,payments,tickets,admin}.py` | Persian pages and form registration |
| `states.py`, `keyboards.py` | Persistent forms, validation, confirmation, shared Back/Home controls |
| `services/` | Registration/profile, reservations, payments, tickets and admin business rules |
| `permissions.py` | Effective roles, permission checks and audit; super-admin IDs come from config |
| `models.py`, `database.py`, `migrations.py` | Schema, SQLite transactions, settings, backups and upgrades |
| `bale_api.py` | Allowlisted Bale HTTP methods, sanitized errors, bounded receipt-image download/hash |

## Navigation contract and V5.1 changes

1. Render interactive pages with `ctx.respond()`, not direct `sendMessage`.
   `Navigation` stores one message ID, current view and up to 25 history entries
   per user. UI and form lifetime is normally 30 minutes.
2. Buttons sent to Bale are opaque `n:<token>:<index>` values. Only the current
   user's issued actions on the active message are accepted. Logical actions
   such as `home`, `back`, `cancel` remain internal. Update offset and callback
   IDs persist; an application lock serializes processing and delivery.
3. Back restores a form step or rerenders a safe read route from `READ_ROUTES`.
   Never put a mutating action in that set. Home clears temporary state and
   builds permitted options; Cancel returns to the nearest non-form page.
   Completed forms are removed from history to prevent re-submission.
4. Standalone `/start`, `/myid`, `/admin`, `/cancel` commands are deleted once
   when possible. Commands with extra text and media/captions are preserved.
   Cleanup metadata is stored in the same navigation outbox item. Superseded
   command pages become internal `cleanupCommand` jobs, so rapid commands are
   cleaned even when only the final menu is delivered.
5. `settings.nav_tail:<user_id>` records whether the active menu is at the known
   end of the chat. Retained input and attempted independent notifications mark
   it false. A command edits the existing menu if it remains latest and command
   deletion succeeds; otherwise the old UI is retired and a fresh menu is sent.
6. Retirement tries `deleteMessage`, then `editMessageReplyMarkup` with an empty
   inline keyboard. If both fail, old buttons still fail server-side validation.
   Only disposable commands and the tracked bot UI are deletion targets.
7. Unsupported/forbidden methods are logged without sensitive payloads and
   cached per chat as `nav_disabled:<method>:<chat_id>` settings. They persist
   across restarts. After confirmed capability/permission restoration, an
   operator may remove the specific flag; restarting alone does not reset it.
8. Edit timeout/429/temporary server errors use bounded outbox backoff (maximum
   12 attempts), not immediate duplicate sends. Ambiguous sends are not blindly
   retried; `_sending` persists before sending. A current signed callback can
   recover a message ID whose send response was lost; `/start` can reopen UI.

`database.enqueue()` and `ctx.photo()` are independent notifications/evidence,
not navigation. Keep them separate. Do not delete receipt images, ticket
records, financial notices or normal user messages during chat cleanup.

## Business and storage invariants

- Schema version is **3**. V1/V2 upgrades back up file databases; V3 adds
  navigation/callback storage. V5.1 uses existing settings and needs no new schema.
- Domain mutations use `Database.transaction()` (`BEGIN IMMEDIATE`, foreign keys,
  WAL). Dispatch uses a savepoint; business changes, outbox and poll offset commit
  together. API work occurs outside database write transactions.
- Registered profiles are locked except authorized edits. Roles are permission
  based; cafeteria manager, finance manager, chef and custom roles coexist.
- Reservations use group tariffs, capacity and deadlines; snapshots preserve old
  prices/group/food/card information. Review/payment/cancellation services enforce
  transitions. Home/Cancel must never call business cancellation implicitly.
- Receipt `file_id`, hash and optional tracking number are persisted. Bank payment
  approval is manual; an image is not proof of receipt of funds. Ticket access is
  checked by owner/department, including before deferred delivery.
- README contains historical descriptions; use current code and this handoff for
  schema and navigation behavior. No production records were changed for V5.1.

## Verification and remaining limits

Final focused run: **65 passed in 21.94 seconds**:

```powershell
.\venv\Scripts\python.exe -m pytest -q tests/test_navigation.py tests/test_handlers.py tests/test_api.py -o faulthandler_timeout=20
```

Coverage includes repeated/batched commands, chat ordering, all roles' navigation,
Back/Cancel, stale/foreign callbacks, duplicate confirmation, restart, API failures,
bounded retries, receipt and reservation preservation, and API payload contracts.
`test_navigation.py` clicks real emitted buttons and includes an ordered fake chat;
the older `Chat` helper in `test_handlers.py` injects issued routes for handler tests
and is not proof that a button is reachable. Syntax compilation and `git diff
--check` passed. The full unrelated suite was not rerun for V5.1.

On this Windows sandbox, asyncio can hang creating its local socket pair; approved
execution outside the sandbox resolved it. Tests use temporary databases and fake
HTTP/API; they do not require the real token.

The [official Bale documentation](https://docs.bale.ai/) was inspected in this
session and documents `sendMessage`, `editMessageText`, `editMessageReplyMarkup`,
`deleteMessage` and `answerCallbackQuery`. Deletion is limited to messages younger
than 48 hours and applicable permissions. Older clients with callback IDs starting
with `1` do not support callback alerts. **No live Bale interaction test was run.**
Unsupported deletion may leave command text visible; failed markup removal may
leave visually clickable but rejected old buttons. Tail tracking covers observed
inputs and this bot's outputs, not unseen history from other tools. There is no
documented send idempotency key: exact-once remote delivery cannot be guaranteed,
and independent notifications retain their existing retry semantics.
