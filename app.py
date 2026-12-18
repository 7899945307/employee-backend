import logging
import os

from flask import Flask, jsonify, request
from flask_cors import CORS
from psycopg import connect
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from werkzeug.utils import secure_filename

import deploykar_cache as cache
import deploykar_queue as queue
import deploykar_storage as storage

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")

# Uploads larger than this are refused before they reach the bucket (Hobby buckets take files up to 10 MB)
MAX_UPLOAD_BYTES = int(os.getenv("MAX_UPLOAD_BYTES", str(10 * 1024 * 1024)))

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = MAX_UPLOAD_BYTES + 64 * 1024  # room for the multipart envelope
CORS(app)

SEED_EMPLOYEES = [
    {
        "name": "Ava Johnson",
        "role": "Frontend Developer",
        "department": "Engineering",
        "email": "ava.johnson@example.com",
        "location": "Bengaluru",
    },
    {
        "name": "Noah Smith",
        "role": "Backend Developer",
        "department": "Engineering",
        "email": "noah.smith@example.com",
        "location": "Pune",
    },
    {
        "name": "Emma Brown",
        "role": "HR Manager",
        "department": "People Operations",
        "email": "emma.brown@example.com",
        "location": "Hyderabad",
    },
    {
        "name": "manish kulkarni developer thunnya",
        "role": "Product Designer",
        "department": "Design",
        "email": "liam.davis@example.com",
        "location": "Mumbai",
    },
]


def get_database_url():
    database_url = os.getenv("DATABASE_URL")
    if not database_url:
        raise RuntimeError("DATABASE_URL environment variable is required.")
    return database_url


def get_connection():
    return connect(get_database_url(), row_factory=dict_row, prepare_threshold=None)


def init_db():
    with get_connection() as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                """
                CREATE TABLE IF NOT EXISTS employees (
                    id SERIAL PRIMARY KEY,
                    name TEXT NOT NULL,
                    role TEXT NOT NULL,
                    department TEXT NOT NULL,
                    email TEXT NOT NULL UNIQUE,
                    location TEXT NOT NULL
                )
                """
            )

            cursor.executemany(
                """
                INSERT INTO employees (name, role, department, email, location)
                VALUES (%(name)s, %(role)s, %(department)s, %(email)s, %(location)s)
                ON CONFLICT (email) DO UPDATE SET
                    name = EXCLUDED.name,
                    role = EXCLUDED.role,
                    department = EXCLUDED.department,
                    location = EXCLUDED.location
                """,
                SEED_EMPLOYEES,
            )

            # Messages the queue consumer has processed (message_id makes redeliveries harmless)
            cursor.execute(
                """
                CREATE TABLE IF NOT EXISTS queue_events (
                    id SERIAL PRIMARY KEY,
                    message_id TEXT NOT NULL UNIQUE,
                    event_type TEXT NOT NULL,
                    body JSONB NOT NULL,
                    received_count INTEGER NOT NULL DEFAULT 1,
                    sent_at TIMESTAMPTZ,
                    processed_at TIMESTAMPTZ NOT NULL DEFAULT now()
                )
                """
            )


def fetch_employees():
    with get_connection() as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                """
                SELECT id, name, role, department, email, location
                FROM employees
                ORDER BY id
                """
            )
            return cursor.fetchall()


def fetch_employee(employee_id):
    with get_connection() as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                """
                SELECT id, name, role, department, email, location
                FROM employees
                WHERE id = %s
                """,
                (employee_id,),
            )
            return cursor.fetchone()


def validate_employee_payload(payload):
    required_fields = ["name", "role", "department", "email", "location"]
    missing_fields = [field for field in required_fields if not str(payload.get(field, "")).strip()]
    if missing_fields:
        return {"error": f"Missing required fields: {', '.join(missing_fields)}"}
    return None


# ─── Cache keys (read through the DeployKar Cache when one is wired) ─


def list_key():
    return "employees:all"


def employee_key(employee_id):
    return f"employees:{employee_id}"


def files_key(employee_id):
    return f"employees:{employee_id}:files"


def with_cache_header(response, status):
    response.headers["X-Cache"] = status
    return response


def cached_employee(employee_id):
    return cache.cached(employee_key(employee_id), lambda: fetch_employee(employee_id))


@app.get("/api/employees")
def get_employees():
    employees, status = cache.cached(list_key(), fetch_employees)
    return with_cache_header(jsonify(employees), status)


@app.get("/api/employees/<int:employee_id>")
def get_employee(employee_id):
    employee, status = cached_employee(employee_id)
    if not employee:
        return jsonify({"error": "Employee not found."}), 404
    return with_cache_header(jsonify(employee), status)


@app.post("/api/employees")
def create_employee():
    payload = request.get_json(silent=True) or {}
    validation_error = validate_employee_payload(payload)
    if validation_error:
        return jsonify(validation_error), 400

    with get_connection() as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                """
                INSERT INTO employees (name, role, department, email, location)
                VALUES (%s, %s, %s, %s, %s)
                RETURNING id, name, role, department, email, location
                """,
                (
                    payload["name"].strip(),
                    payload["role"].strip(),
                    payload["department"].strip(),
                    payload["email"].strip(),
                    payload["location"].strip(),
                ),
            )
            employee = cursor.fetchone()
        connection.commit()

    cache.delete(list_key())
    queue.publish_quietly("employee.created", employee)
    return jsonify(employee), 201


@app.put("/api/employees/<int:employee_id>")
def update_employee(employee_id):
    payload = request.get_json(silent=True) or {}
    validation_error = validate_employee_payload(payload)
    if validation_error:
        return jsonify(validation_error), 400

    with get_connection() as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                """
                UPDATE employees
                SET name = %s,
                    role = %s,
                    department = %s,
                    email = %s,
                    location = %s
                WHERE id = %s
                RETURNING id, name, role, department, email, location
                """,
                (
                    payload["name"].strip(),
                    payload["role"].strip(),
                    payload["department"].strip(),
                    payload["email"].strip(),
                    payload["location"].strip(),
                    employee_id,
                ),
            )
            employee = cursor.fetchone()
        connection.commit()

    if not employee:
        return jsonify({"error": "Employee not found."}), 404

    cache.delete(list_key(), employee_key(employee_id))
    queue.publish_quietly("employee.updated", employee)
    return jsonify(employee)


@app.delete("/api/employees/<int:employee_id>")
def delete_employee(employee_id):
    with get_connection() as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                """
                DELETE FROM employees
                WHERE id = %s
                RETURNING id
                """,
                (employee_id,),
            )
            deleted = cursor.fetchone()
        connection.commit()

    if not deleted:
        return jsonify({"error": "Employee not found."}), 404

    cache.delete(list_key(), employee_key(employee_id), files_key(employee_id))
    removed_files = 0
    if storage.configured():
        try:
            for file in storage.list_files(files_prefix(employee_id)):
                storage.delete_file(file["path"])
                removed_files += 1
        except storage.StorageError as error:
            app.logger.warning("files of employee %s not removed: %s", employee_id, error.message)

    queue.publish_quietly("employee.deleted", {"id": employee_id, "files_removed": removed_files})
    return jsonify({"message": "Employee deleted successfully.", "id": employee_id})


# ─── Errors as JSON ──────────────────────────────────────────────────


class ApiError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status
        self.message = message


@app.errorhandler(ApiError)
@app.errorhandler(storage.StorageError)
@app.errorhandler(queue.QueueError)
def integration_error(error):
    status = error.status if 400 <= error.status < 600 else 502
    return jsonify({"error": error.message}), status


@app.errorhandler(413)
def too_large(_error):
    return jsonify({"error": f"Files can be at most {MAX_UPLOAD_BYTES // (1024 * 1024)} MB."}), 413


# ─── Integrations: what DeployKar has connected to this backend ──────


@app.get("/api/integrations")
def integrations():
    return jsonify({
        "storage": {"connected": storage.configured(), "bucket": storage.bucket_name(),
                    "max_upload_bytes": MAX_UPLOAD_BYTES},
        "queue": {"connected": queue.configured(), "queue": queue.queue_name(),
                  "consumer_running": consumer.running, "consumer_error": consumer.last_error,
                  "handled": consumer.handled},
        "cache": {"connected": cache.configured(), "host": cache.host(), "ttl_seconds": cache.TTL_SECONDS},
    })


# ─── Employee files, kept in the DeployKar storage bucket ────────────


def files_prefix(employee_id):
    return f"employees/{employee_id}/"


def require_employee(employee_id):
    if not cached_employee(employee_id)[0]:
        raise ApiError(404, "Employee not found.")


@app.get("/api/employees/<int:employee_id>/files")
def list_employee_files(employee_id):
    require_employee(employee_id)
    prefix = files_prefix(employee_id)

    def load():
        files = storage.list_files(prefix)
        return [
            {"name": f["path"][len(prefix):], "size": f["size"], "content_type": f.get("content_type"),
             "uploaded_at": f.get("uploaded_at")}
            for f in sorted(files, key=lambda f: f.get("uploaded_at") or "", reverse=True)
        ]

    files, status = cache.cached(files_key(employee_id), load)
    return with_cache_header(jsonify(files), status)


@app.post("/api/employees/<int:employee_id>/files")
def upload_employee_file(employee_id):
    require_employee(employee_id)
    upload = request.files.get("file")
    if not upload or not upload.filename:
        return jsonify({"error": "Choose a file to upload."}), 400
    name = secure_filename(upload.filename) or "file"
    data = upload.read()
    if len(data) > MAX_UPLOAD_BYTES:
        return too_large(None)
    saved = storage.put_file(files_prefix(employee_id) + name, data, upload.mimetype)
    cache.delete(files_key(employee_id))
    queue.publish_quietly("employee.file_uploaded", {"employee_id": employee_id, "name": name, "size": saved["size"]})
    return jsonify({"name": name, "size": saved["size"], "content_type": upload.mimetype}), 201


@app.get("/api/employees/<int:employee_id>/files/<path:name>/link")
def employee_file_link(employee_id, name):
    require_employee(employee_id)
    return jsonify(storage.share_link(files_prefix(employee_id) + name, expires_in=3600))


@app.delete("/api/employees/<int:employee_id>/files/<path:name>")
def delete_employee_file(employee_id, name):
    require_employee(employee_id)
    storage.delete_file(files_prefix(employee_id) + name)
    cache.delete(files_key(employee_id))
    queue.publish_quietly("employee.file_deleted", {"employee_id": employee_id, "name": name})
    return jsonify({"message": "File deleted.", "name": name})


# ─── Message queue: publish, and what the consumer has processed ─────


def save_event(message):
    """The consumer's handler: record each message once (standard queues can deliver one twice)."""
    body = message["body"]
    event_type = body.get("type", "message") if isinstance(body, dict) else "message"
    with get_connection() as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                """
                INSERT INTO queue_events (message_id, event_type, body, received_count, sent_at)
                VALUES (%s, %s, %s, %s, %s)
                ON CONFLICT (message_id) DO UPDATE SET received_count = EXCLUDED.received_count
                """,
                (message["id"], str(event_type)[:100], Jsonb(body), message.get("received_count", 1),
                 message.get("sent_at")),
            )
        connection.commit()


consumer = queue.Consumer(save_event)


@app.post("/api/queue/messages")
def publish_message():
    payload = request.get_json(silent=True) or {}
    text = str(payload.get("text", "")).strip()
    if not text:
        return jsonify({"error": "Write a message to send."}), 400
    message_id = queue.publish("custom.message", {"text": text[:2000]}, source="employee-frontend")
    return jsonify({"id": message_id}), 201


@app.get("/api/queue/events")
def queue_events():
    limit = max(1, min(request.args.get("limit", 20, type=int), 100))
    with get_connection() as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                """
                SELECT message_id, event_type, body, received_count, sent_at, processed_at
                FROM queue_events
                ORDER BY processed_at DESC, id DESC
                LIMIT %s
                """,
                (limit,),
            )
            rows = cursor.fetchall()
    return jsonify([
        {**row, "sent_at": row["sent_at"].isoformat() if row["sent_at"] else None,
         "processed_at": row["processed_at"].isoformat()}
        for row in rows
    ])


@app.get("/api/queue/stats")
def queue_stats():
    return jsonify(queue.stats())


# ─── Cache: what it holds and how well it is doing ───────────────────


@app.get("/api/cache/stats")
def cache_stats():
    return jsonify(cache.stats())


@app.delete("/api/cache")
def clear_cache():
    if not cache.configured():
        return jsonify({"error": "No Cache is connected. Wire a Cache to this backend in DeployKar and restart it."}), 503
    return jsonify({"message": "Cache cleared.", "keys_removed": cache.clear()})


init_db()
try:  # startup reseeds rows and a new release may change what is cached: start from a clean cache
    cache.clear()
except Exception as error:  # noqa: BLE001 - a missing or slow cache must not stop the app starting
    app.logger.warning("cache not cleared at startup: %s", error)
if os.getenv("QUEUE_CONSUMER", "on") != "off":
    consumer.start()


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.getenv("PORT", "4000")))
