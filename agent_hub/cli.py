"""Command line entry points for each pipeline component."""

from __future__ import annotations

import argparse
import logging
import sys
import threading
from collections.abc import Callable

from . import topology
from .config import configure_logging, load_settings, log_level
from .dedupe import DedupeStore
from .intake import Intake
from .judge import build_judge
from .mq import Publisher, consume_forever, declare
from .stages.decide import Decider
from .stages.dispatch import Dispatcher
from .stages.normalize import Normalizer
from .stages.worker import make_worker
from .usage import PriceBook, UsageLedger, render_summary

log = logging.getLogger(__name__)


def _make_intake(settings, publisher: Publisher) -> Intake:
    dedupe = DedupeStore(settings.state_dir / "seen-events.json", settings.email_dedupe_ttl)
    return Intake(publisher, dedupe)


def _loop_in_thread(name: str, target: Callable[[], object]) -> threading.Thread:
    def _runner() -> None:
        try:
            target()
        except Exception:  # noqa: BLE001 - keep sibling threads alive
            log.exception("%s thread crashed", name)

    thread = threading.Thread(target=_runner, name=name, daemon=True)
    thread.start()
    return thread


def cmd_declare(args: argparse.Namespace) -> int:
    settings = load_settings()
    declare(settings.amqp_url)
    print("topology ready")
    return 0


def cmd_publish(args: argparse.Namespace) -> int:
    """Inject a synthetic event for local end-to-end testing."""
    from .events import Event

    settings = load_settings()
    with Publisher(settings.amqp_url) as publisher:
        intake = _make_intake(settings, publisher)
        event = Event(
            source=args.source,
            kind=args.kind,
            title=args.title,
            body=args.body,
            labels=[label for label in (args.labels or "").split(",") if label],
            url=args.url or "",
            project=args.project or "",
        )
        accepted = intake.submit(event)
        print(f"{'queued' if accepted else 'deduped'} {event.source}/{event.kind} id={event.event_id}")
    return 0


def cmd_normalize(args: argparse.Namespace) -> int:
    settings = load_settings()
    with Publisher(settings.amqp_url) as publisher:
        consume_forever(
            settings.amqp_url,
            topology.Q_NORMALIZE,
            Normalizer(publisher),
            prefetch=settings.prefetch,
        )
    return 0


def cmd_dispatch(args: argparse.Namespace) -> int:
    settings = load_settings()
    with Publisher(settings.amqp_url) as publisher:
        consume_forever(
            settings.amqp_url,
            topology.Q_DISPATCH,
            Dispatcher(publisher),
            prefetch=settings.prefetch,
        )
    return 0


def cmd_decide(args: argparse.Namespace) -> int:
    settings = load_settings()
    judge = build_judge(settings)
    log.info("JEV backend=%s", judge.name)
    with Publisher(settings.amqp_url) as publisher:
        consume_forever(
            settings.amqp_url,
            topology.Q_DECISION,
            Decider(publisher, judge, settings),
            prefetch=1,
        )
    return 0


def cmd_worker(args: argparse.Namespace) -> int:
    settings = load_settings()
    model = args.model
    queue = topology.Q_WORKER_SMART if model == topology.MODEL_CLAUDE else topology.Q_WORKER_FAST
    if args.queue:
        queue = args.queue

    with Publisher(settings.amqp_url) as publisher:
        consume_forever(
            settings.amqp_url,
            queue,
            make_worker(settings, publisher, model=model),
            prefetch=args.prefetch or settings.prefetch,
        )
    return 0


def cmd_ingest(args: argparse.Namespace) -> int:
    """Run intake sources: GitLab webhook server and/or email poller."""
    from .sources import email_source, gitlab

    settings = load_settings()
    publisher = Publisher(settings.amqp_url)
    intake = _make_intake(settings, publisher)
    threads: list[threading.Thread] = []

    if args.what in {"gitlab", "all"}:
        threads.append(_loop_in_thread("gitlab-webhook", lambda: gitlab.serve(settings, intake)))
    if args.what in {"email", "all"}:
        if not settings.email_imap_host:
            log.warning("EMAIL_IMAP_HOST unset; email poller will not start")
        else:
            poller = email_source.EmailPoller(settings, intake)

            def _poll() -> None:
                import time

                while True:
                    try:
                        count = poller.poll_once()
                        if count:
                            log.info("email poll enqueued %s event(s)", count)
                    except Exception as exc:  # noqa: BLE001 - a failed poll must not stop the loop
                        log.warning("email poll failed: %s", exc)
                    time.sleep(settings.email_poll_seconds)

            threads.append(_loop_in_thread("email-poller", _poll))

    if not threads:
        log.error("nothing to start; use --what gitlab|email|all")
        return 2
    if args.what == "email":
        threads[0].join()
    else:
        try:
            while any(t.is_alive() for t in threads):
                for t in threads:
                    t.join(timeout=0.5)
        except KeyboardInterrupt:
            log.info("ingest stopped")
    publisher.close()
    return 0


def cmd_all(args: argparse.Namespace) -> int:
    """Run every consumer stage in one process (dev convenience)."""
    settings = load_settings()
    def worker(model: str) -> None:
        cmd_worker(argparse.Namespace(model=model, queue=None, prefetch=args.prefetch))

    # Each consumer owns the pika publisher created by its normal CLI entry point.
    stages: list[tuple[str, Callable[[], object]]] = [
        ("normalize", lambda: cmd_normalize(args)),
        ("dispatch", lambda: cmd_dispatch(args)),
        ("decide", lambda: cmd_decide(args)),
        ("worker-smart", lambda: worker(topology.MODEL_CLAUDE)),
        ("worker-fast", lambda: worker(topology.MODEL_COMMAND)),
    ]
    if not args.no_patrol:
        stages.append(("patrol", lambda: _patrol_forever(settings, args.patrol_seconds)))
    threads = [_loop_in_thread(name, fn) for name, fn in stages]
    try:
        while any(t.is_alive() for t in threads):
            for t in threads:
                t.join(timeout=0.5)
    except KeyboardInterrupt:
        log.info("pipeline stopped")
    return 0


def _patrol_forever(settings, interval: int) -> None:
    """Run the management patrol on a fixed cadence alongside the consumers."""
    import time

    from .management import Hub

    hub = Hub(settings)
    while True:
        try:
            hub.patrol.run()
        except Exception:  # noqa: BLE001 - a failed patrol must not stop the loop
            log.exception("patrol round failed")
        time.sleep(max(5, interval))


def cmd_consume(args: argparse.Namespace) -> int:
    """Dump messages from a queue (debug aid)."""
    import json

    from .mq import consumer, decode

    settings = load_settings()
    with consumer(settings.amqp_url, args.queue, prefetch=args.limit) as (_conn, chan):
        for _ in range(args.limit):
            method, _props, body = chan.basic_get(args.queue, auto_ack=args.ack)
            if method is None or body is None:
                print("(empty)")
                break
            print(json.dumps(decode(body), ensure_ascii=False, indent=2))
    return 0


# --- management commands -----------------------------------------------------

def _hub():
    from .management import Hub

    return Hub(load_settings())


def cmd_board(args: argparse.Namespace) -> int:
    hub = _hub()
    if args.board_command == "list":
        tasks = hub.board.open_tasks()
        if not tasks:
            print("任务板为空。")
            return 0
        from .management.board import TaskBoard

        for task in tasks:
            print("%s [%s] %s（%d 份方案）" % (
                task.get("id"), task.get("priority"),
                TaskBoard.display_title(task), len(task.get("plans") or [])))
        return 0
    if args.board_command == "show":
        from .management.board import TaskBoard

        task = hub.board.by_id(args.task_id)
        if not task:
            print("未找到任务: %s" % args.task_id)
            return 2
        print(TaskBoard.render_task_message(task))
        return 0
    if args.board_command == "flush":
        changed = hub.board.flush()
        print("open.md %s" % ("已更新" if changed else "无变化"))
        return 0
    print("用法: board list|show <id>|flush", file=sys.stderr)
    return 2


def cmd_reports(args: argparse.Namespace) -> int:
    hub = _hub()
    from .management.reports import DecisionError

    try:
        if args.reports_command == "list":
            print(hub.reports.render_list(include_all=args.all))
            return 0
        if args.reports_command == "show":
            print(hub.reports.render_show(args.ident))
            return 0
    except DecisionError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    print("用法: reports list|show <id>", file=sys.stderr)
    return 2


def cmd_record_decision(args: argparse.Namespace) -> int:
    hub = _hub()
    from .management.reports import DecisionError

    try:
        if args.decide_command == "adopt":
            outcome = hub.adopt(args.ident, args.choice, args.note, args.by)
        else:
            outcome = hub.reject(args.ident, args.note, args.by)
    except DecisionError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    print(outcome["text"])
    print("决策记录: %s" % outcome["record"])
    for path in outcome.get("backup_records") or []:
        print("备用记录: %s" % path)
    task = outcome.get("task")
    if task:
        print("任务已结案: %s %s" % (task.get("id"), task.get("title")))
    return 0


def cmd_outbox(args: argparse.Namespace) -> int:
    hub = _hub()
    if args.outbox_command == "stats":
        print(hub.outbox.render_stats())
        return 0
    if args.outbox_command == "flush":
        result = hub.outbox.flush(limit=args.limit, force=True,
                                  on_giveup=hub.patrol._giveup_hook)
        print(result)
        return 0
    if args.outbox_command == "retry-all":
        count = hub.outbox.retry_all(on_giveup=hub.patrol._giveup_hook)
        print("重新入队 %d 条" % count)
        return 0
    print("用法: outbox stats|flush|retry-all", file=sys.stderr)
    return 2


def cmd_incidents(args: argparse.Namespace) -> int:
    hub = _hub()
    try:
        if args.incidents_command == "list":
            print(hub.incidents.render_list())
            return 0
        if args.incidents_command == "show":
            print(hub.incidents.render_show(args.ident))
            return 0
        if args.incidents_command == "ack":
            print(hub.incidents.ack(args.ident, args.by))
            return 0
        if args.incidents_command == "resolve":
            print(hub.incidents.resolve(args.ident, args.note, args.by))
            return 0
    except KeyError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    print("用法: incidents list|show|ack|resolve", file=sys.stderr)
    return 2


def cmd_patrol(args: argparse.Namespace) -> int:
    import json as _json

    hub = _hub()
    print(_json.dumps(hub.patrol.run(), ensure_ascii=False))
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    print(_hub().status())
    return 0


def cmd_usage(args: argparse.Namespace) -> int:
    import json as _json

    settings = load_settings()
    ledger = UsageLedger(settings.state_dir / "usage.jsonl")
    summary = ledger.summary(PriceBook.from_settings(settings), days=args.days)
    if args.json:
        print(_json.dumps(summary, ensure_ascii=False, indent=2))
        return 0
    print(render_summary(summary, limit=args.limit))
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="agent-hub", description="email/gitlab -> RabbitMQ -> JEV -> workers")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("declare", help="create exchanges, queues and bindings")
    p.set_defaults(func=cmd_declare)

    p = sub.add_parser("publish", help="inject a synthetic event")
    p.add_argument("--source", default="gitlab", choices=["gitlab", "email"])
    p.add_argument("--kind", default="merge_request")
    p.add_argument("--title", required=True)
    p.add_argument("--body", default="")
    p.add_argument("--labels", default="")
    p.add_argument("--url", default="")
    p.add_argument("--project", default="")
    p.set_defaults(func=cmd_publish)

    for name, func, desc in (
        ("normalize", cmd_normalize, "run the normalize consumer"),
        ("dispatch", cmd_dispatch, "run the dispatch consumer"),
        ("decide", cmd_decide, "run the JEV decision consumer"),
    ):
        p = sub.add_parser(name, help=desc)
        p.set_defaults(func=func)

    p = sub.add_parser("worker", help="run a model worker")
    p.add_argument("--model", default=topology.MODEL_COMMAND, choices=[topology.MODEL_CLAUDE, topology.MODEL_COMMAND])
    p.add_argument("--queue", default="")
    p.add_argument("--prefetch", type=int, default=0)
    p.set_defaults(func=cmd_worker)

    p = sub.add_parser("ingest", help="run intake sources (webhook and/or mail poller)")
    p.add_argument("--what", default="all", choices=["gitlab", "email", "all"])
    p.set_defaults(func=cmd_ingest)

    p = sub.add_parser("all", help="run every consumer stage in one process")
    p.add_argument("--prefetch", type=int, default=0)
    p.add_argument("--no-patrol", action="store_true", help="skip the management patrol thread")
    p.add_argument("--patrol-seconds", type=int, default=60, help="patrol interval (default 60s)")
    p.set_defaults(func=cmd_all)

    p = sub.add_parser("peek", help="print messages from a queue")
    p.add_argument("--queue", default=topology.Q_DECISION)
    p.add_argument("--limit", type=int, default=5)
    p.add_argument("--ack", action="store_true")
    p.set_defaults(func=cmd_consume)

    _add_management_parsers(sub)

    return parser


def _add_management_parsers(sub) -> None:
    """Register the inherited management commands on the same parser."""
    p = sub.add_parser("board", help="task board: list / show / flush open.md")
    board_sub = p.add_subparsers(dest="board_command", required=True)
    board_sub.add_parser("list")
    p_show = board_sub.add_parser("show")
    p_show.add_argument("task_id")
    board_sub.add_parser("flush")
    p.set_defaults(func=cmd_board)

    p = sub.add_parser("reports", help="incoming reports: list / show")
    reports_sub = p.add_subparsers(dest="reports_command", required=True)
    p_list = reports_sub.add_parser("list")
    p_list.add_argument("--all", action="store_true")
    p_show = reports_sub.add_parser("show")
    p_show.add_argument("ident")
    p.set_defaults(func=cmd_reports)

    p = sub.add_parser("decision", help="record a decision: adopt / reject")
    decide_sub = p.add_subparsers(dest="decide_command", required=True)
    p_adopt = decide_sub.add_parser("adopt")
    p_adopt.add_argument("ident")
    p_adopt.add_argument("choice", nargs="?")
    p_adopt.add_argument("--note", default="")
    p_adopt.add_argument("--by", default="用户")
    p_reject = decide_sub.add_parser("reject")
    p_reject.add_argument("ident")
    p_reject.add_argument("--note", default="")
    p_reject.add_argument("--by", default="用户")
    p.set_defaults(func=cmd_record_decision)

    p = sub.add_parser("outbox", help="push queue: stats / flush / retry-all")
    outbox_sub = p.add_subparsers(dest="outbox_command", required=True)
    outbox_sub.add_parser("stats")
    p_flush = outbox_sub.add_parser("flush")
    p_flush.add_argument("--limit", type=int, default=3)
    outbox_sub.add_parser("retry-all")
    p.set_defaults(func=cmd_outbox)

    p = sub.add_parser("incidents", help="incident ledger: list / show / ack / resolve")
    inc_sub = p.add_subparsers(dest="incidents_command", required=True)
    inc_sub.add_parser("list")
    p_show = inc_sub.add_parser("show")
    p_show.add_argument("ident")
    p_ack = inc_sub.add_parser("ack")
    p_ack.add_argument("ident")
    p_ack.add_argument("--by", default="用户")
    p_res = inc_sub.add_parser("resolve")
    p_res.add_argument("ident")
    p_res.add_argument("--note", default="")
    p_res.add_argument("--by", default="用户")
    p.set_defaults(func=cmd_incidents)

    p = sub.add_parser("patrol", help="run one patrol round")
    p.set_defaults(func=cmd_patrol)

    p = sub.add_parser("status", help="management dashboard")
    p.set_defaults(func=cmd_status)

    p = sub.add_parser("usage", help="token usage and cost by agent and task")
    p.add_argument("--days", type=int, default=0, help="only include the last N days (0 = all)")
    p.add_argument("--limit", type=int, default=10, help="tasks to show (0 = all)")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_usage)


def main(argv: list[str] | None = None) -> int:
    configure_logging(log_level())
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except KeyboardInterrupt:
        return 130
    except Exception as exc:  # noqa: BLE001 - surface startup errors instead of dying silently
        log.error("fatal: %s", exc)
        log.debug("traceback", exc_info=True)
        return 1


if __name__ == "__main__":
    sys.exit(main())
