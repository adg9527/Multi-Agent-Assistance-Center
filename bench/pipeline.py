"""Measure sequential webhook-to-result latency against the isolated Compose stack."""
import json
import math
import os
import statistics
import time
import uuid

import pika
import requests

from agent_hub import topology


def main():
    samples = []
    with pika.BlockingConnection(pika.URLParameters(os.environ["AMQP_URL"])) as connection:
        channel = connection.channel()
        queue = channel.queue_declare(queue="", exclusive=True).method.queue
        channel.queue_bind(queue=queue, exchange=topology.EX_LIFECYCLE, routing_key="#")
        start = time.monotonic()
        for i in range(20):
            ident = str(uuid.uuid4())
            title = "Fix README typo" if i % 2 else "Review security policy"
            before = time.monotonic()
            response = requests.post("http://ingest:8088/webhook/gitlab", timeout=5,
                headers={"X-Gitlab-Token": "local-demo", "X-Gitlab-Event-UUID": ident,
                         "X-Gitlab-Event": "Issue Hook"}, json={"object_attributes": {"title": title}})
            response.raise_for_status()
            if response.json()["event_id"] != ident:
                raise ValueError("Event ID mismatch")
            while time.monotonic() - before < 30:
                delivery, _, body = channel.basic_get(queue, auto_ack=True)
                if delivery and json.loads(body).get("event_id") == ident:
                    samples.append(round(1000 * (time.monotonic() - before), 2))
                    break
                time.sleep(.01)
            else:
                raise TimeoutError(ident)
        elapsed = time.monotonic() - start
    print(json.dumps({"completed": len(samples), "elapsed_s": elapsed, "events_per_s": len(samples)/elapsed,
                      "p95_ms": sorted(samples)[math.ceil(.95*len(samples))-1],
                      "median_ms": statistics.median(samples), "samples_ms": samples}, indent=2))


if __name__ == "__main__":
    main()
