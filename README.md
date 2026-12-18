# Employee Backend

Python backend API built with Flask. It returns a list of employees for the React frontend.

## Run locally

```bash
python3 -m venv .venv
. .venv/bin/activate
pip install -r requirements.txt
export DATABASE_URL=postgresql://username:password@host:5432/database_name
python app.py
```

The API runs on `http://localhost:4000`.

## API routes

- `GET /api/employees`
- `GET /api/employees/:id`
- `POST /api/employees`
- `PUT /api/employees/:id`
- `DELETE /api/employees/:id`

- `GET /api/employees/:id/files`, `POST /api/employees/:id/files` (multipart field `file`)
- `GET /api/employees/:id/files/:name/link` (a link that opens the file for an hour), `DELETE /api/employees/:id/files/:name`
- `POST /api/queue/messages` (`{"text": "…"}`), `GET /api/queue/events`, `GET /api/queue/stats`
- `GET /api/integrations` (whether a bucket, a queue and a Cache are connected)
- `GET /api/cache/stats` (hits, misses, hit rate, memory used), `DELETE /api/cache` (removes this app's cached keys)

## DeployKar storage bucket and message queue

On the DeployKar canvas, wire a storage bucket and a queue to this backend and keep the suggested
variable names, then restart it:

- `DEPLOYKAR_STORAGE_URL`, `DEPLOYKAR_STORAGE_TOKEN`: employee files are stored under `employees/<id>/`
- `DEPLOYKAR_QUEUE_URL`, `DEPLOYKAR_QUEUE_TOKEN`: adding, editing or deleting an employee and uploading
  or deleting a file each publish a message; a consumer thread in the backend receives them, records
  them in the `queue_events` table and acknowledges them

Both are optional: without them the employee API works as before. `MAX_UPLOAD_BYTES` (default 10 MB)
caps uploads, and `QUEUE_CONSUMER=off` stops the consumer thread.

## DeployKar Cache (Redis-compatible)

Wire a Cache to this backend on the DeployKar canvas and keep the suggested variable name `REDIS_URL`
(`rediss://…`, TLS), then restart it. Reads then go through the Cache:

- `GET /api/employees`, `GET /api/employees/:id` and `GET /api/employees/:id/files` are cached for
  `CACHE_TTL_SECONDS` (default 300). The `X-Cache` response header says `HIT`, `MISS` or `OFF`.
- Adding, editing or deleting an employee, and uploading or deleting a file, remove the cached copies
  it changes, so the next read comes from Postgres. Keys start with `CACHE_KEY_PREFIX`
  (default `employee-backend:`), and the app clears its own keys when it starts.
- The Cache is optional and never takes the API down: if it is not wired, full or not answering
  (`CACHE_TIMEOUT_SECONDS`, default 0.5), requests read Postgres and the Cache is tried again after
  `CACHE_RETRY_SECONDS` (default 30). Keys a write could not remove meanwhile are cleared before the
  Cache is used again.

## Database

- Backend reads employees from Postgres using `DATABASE_URL`
- On startup it creates the `employees` table if it does not exist
- It also seeds the table with the current sample employee data
- Connection is configured to work with PgBouncer-style pooled Postgres connections

## GitHub push

```bash
git init
git add .
git commit -m "Initial backend commit"
git branch -M main
git remote add origin <your-backend-repo-url>
git push -u origin main
```
