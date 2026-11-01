"""DeployKar message queue, used through the queue gateway.

Wire a queue to this backend on the DeployKar canvas and keep the suggested variable names:
  DEPLOYKAR_QUEUE_URL    https://<queue>.queue.deploykar.tech
  DEPLOYKAR_QUEUE_TOKEN  dkq_live_…  (keep it on the server)
"""

import logging
import os
import threading
import time
from datetime import datetime, timezone

import requests

log = logging.getLogger("employee-backend.queue")


class QueueError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status
        self.message = message


def configured():
    return bool(os.getenv("DEPLOYKAR_QUEUE_URL") and os.getenv("DEPLOYKAR_QUEUE_TOKEN"))


def queue_name():
    url = os.getenv("DEPLOYKAR_QUEUE_URL", "")
    return url.split("//", 1)[-1].split(".", 1)[0] if configured() else None


def _call(method, path, timeout=10, **kwargs):
    if not configured():
        raise QueueError(503, "No queue is connected. Wire a queue to this backend in DeployKar and restart it.")
    headers = {"Authorization": f"Bearer {os.environ['DEPLOYKAR_QUEUE_TOKEN']}"}
    url = os.environ["DEPLOYKAR_QUEUE_URL"].rstrip("/") + path
    try:
        response = requests.request(method, url, headers=headers, timeout=timeout, **kwargs)
    except requests.RequestException as error:
        raise QueueError(503, f"The queue is unreachable: {type(error).__name__}") from error
    if response.status_code >= 400:
        try:
            message = response.json()["error"]["message"]
        except (ValueError, KeyError, TypeError):
            message = f"The queue returned {response.status_code}."
        raise QueueError(response.status_code, message)
    return response


def publish(event_type, data, source="employee-backend"):
    """Send one message. Returns its id."""
    body = {"type": event_type, "data": data, "source": source,
            "sent_at": datetime.now(timezone.utc).isoformat()}
    return _call("POST", "/v1/messages", json={"body": body}).json()["id"]


def publish_quietly(event_type, data):
    """Publish without failing the request that caused it (the queue is optional for CRUD)."""
    if not configured():
        return None
    try:
        return publish(event_type, data)
    except QueueError as error:
        log.warning("could not publish %s: %s", event_type, error.message)
        return None


def receive(max_messages=10, wait=20):
    """Wait up to `wait` seconds for messages; each has id, receipt, body, received_count, sent_at."""
    return _call("GET", "/v1/messages", timeout=wait + 15,
                 params={"max": max_messages, "wait": wait}).json()["messages"]


def ack(receipts):
    if receipts:
        _call("POST", "/v1/messages/ack", json={"receipts": receipts})


def stats():
    return _call("GET", "/v1/stats").json()


class Consumer:
    """Background thread: receive → handle → ack. A message that isn't acked (handler error, crash)
    comes back after the queue's processing time and, after its retries, goes to Failed messages."""

    def __init__(self, handle):
        self.handle = handle
        self.thread = None
        self.last_poll = None
        self.handled = 0
        self.last_error = None

    def start(self):
        if self.thread or not configured():
            return
        self.thread = threading.Thread(target=self._run, name="queue-consumer", daemon=True)
        self.thread.start()
        log.info("queue consumer started for %s", queue_name())

    @property
    def running(self):
        return bool(self.thread and self.thread.is_alive())

    def _run(self):
        while True:
            try:
                messages = receive()
                self.last_poll = datetime.now(timezone.utc)
                done = []
                for message in messages:
                    try:
                        self.handle(message)
                        done.append(message["receipt"])
                    except Exception:
                        log.exception("message %s failed; it will be retried", message.get("id"))
                ack(done)
                self.handled += len(done)
                self.last_error = None
            except QueueError as error:
                self.last_error = error.message
                log.warning("queue consumer: %s", error.message)
                time.sleep(5)
            except Exception as error:  # keep the thread alive whatever happens
                self.last_error = type(error).__name__
                log.exception("queue consumer crashed; restarting in 5 s")
                time.sleep(5)
