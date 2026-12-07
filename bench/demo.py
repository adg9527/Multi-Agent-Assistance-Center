"""Send one synthetic webhook and await its correlated task result."""
import json
import os
import time
import uuid

import pika
import requests

from agent_hub import topology


def main():
    event_id = str(uuid.uuid4())
    with pika.BlockingConnection(pika.URLParameters(os.environ["AMQP_URL"])) as connection:
        channel = connection.channel()
        queue = channel.queue_declare(queue="", exclusive=True).method.queue
        for exchange in (topology.EX_TASKS, topology.EX_LIFECYCLE):
            channel.queue_bind(queue=queue, exchange=exchange, routing_key="#")
        response = requests.post(
            "http://ingest:8088/webhook/gitlab", timeout=5,
            headers={"X-Gitlab-Token": "local-demo", "X-Gitlab-Event": "Issue Hook",
                     "X-Gitlab-Event-UUID": event_id},
            json={"object_attributes": {"title": "Review a security change",
                                        "description": "Review the new access policy."}},
        )
        response.raise_for_status()
        print("Webhook", response.text.strip(), flush=True)
        timeout = int(os.environ.get("DEMO_TIMEOUT", "45"))
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            delivery, _, body = channel.basic_get(queue, auto_ack=True)
            if delivery is None:
                time.sleep(0.1)
                continue
            message = json.loads(body)
            task = message.get("task", {})
            if task.get("event", {}).get("event_id") == event_id:
                print("Verdict", json.dumps(task["verdict"]), flush=True)
            if message.get("event_id") == event_id:
                print("Result", json.dumps(message["result"]), flush=True)
                return
        raise TimeoutError(f"No correlated worker result in {timeout} seconds")


if __name__ == "__main__":
    main()
