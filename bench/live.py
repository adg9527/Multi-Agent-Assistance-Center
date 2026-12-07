"""Run the production judge and worker on one synthetic issue (explicit opt-in)."""
import json

from agent_hub.config import load_settings
from agent_hub.events import Event, Task
from agent_hub.judge import apply_policy, build_judge
from agent_hub.stages.worker import build_handler


def main():
    settings = load_settings()
    if (settings.jev_backend, settings.worker_backend) != ("openai", "openai"):
        raise SystemExit("Set JEV_BACKEND and WORKER_BACKEND to openai for this experiment")
    event = Event("gitlab", "issue", "Fix README typo", "Change instaall to install.")
    raw = build_judge(settings).judge(event)
    if raw.judge == "heuristic":
        raise RuntimeError("Model judge fell back to rules; live benchmark failed")
    verdict = apply_policy(raw, settings, event.kind)
    task = Task("live-demo", event.to_dict(), verdict.to_dict(), "direct", verdict.model)
    result = build_handler(settings, verdict.model)(task)
    print(json.dumps({"event": event.title, "judge_model": settings.jev_model,
                      "worker_model": settings.smart_model_name if verdict.model == "claude" else settings.fast_model_name,
                      "verdict": verdict.to_dict(), "result": result}, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
