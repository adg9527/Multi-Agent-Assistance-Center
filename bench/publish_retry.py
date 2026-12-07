"""Inject one failed publish per event, then redeliver to a fresh intake instance."""
import json
import tempfile
from pathlib import Path

from agent_hub.dedupe import DedupeStore
from agent_hub.events import Event
from agent_hub.intake import Intake
from agent_hub.mq import Publisher


class IntermittentPublisher(Publisher):
    def __init__(self):
        self.fail = True
        self.confirmed: list[str] = []

    def publish(self, exchange, key, envelope, *, message_id, headers):
        if self.fail:
            self.fail = False
            raise OSError("synthetic broker failure before confirm")
        self.confirmed.append(message_id)


def main():
    records = []
    with tempfile.TemporaryDirectory() as folder:
        path = Path(folder) / "dedupe.json"
        for i in range(20):
            event = Event("gitlab", "issue", f"Retry case {i}", "", event_id=str(i))
            publisher = IntermittentPublisher()
            try:
                Intake(publisher, DedupeStore(path, 60)).submit(event)
            except OSError:
                pass
            for _ in range(2):
                Intake(publisher, DedupeStore(path, 60)).submit(event)
            records.append({"case": i, "confirmed_deliveries": len(publisher.confirmed)})
    print(json.dumps({"cases": len(records), "recovered_once": sum(r["confirmed_deliveries"] == 1 for r in records),
                      "records": records}, indent=2))


if __name__ == "__main__":
    main()
