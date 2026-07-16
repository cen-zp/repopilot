from __future__ import annotations

import signal
import threading

from .runtime import build_runtime


def main() -> int:
    """Run the durable queue worker as a standalone OS process."""
    runtime = build_runtime()
    shutdown_requested = threading.Event()

    def request_shutdown(_signum: int, _frame: object) -> None:
        shutdown_requested.set()

    previous_handlers = {
        signum: signal.signal(signum, request_shutdown)
        for signum in (signal.SIGINT, signal.SIGTERM)
    }
    runtime.worker.start()
    try:
        shutdown_requested.wait()
    except KeyboardInterrupt:
        shutdown_requested.set()
    finally:
        runtime.worker.stop(drain=True)
        for signum, handler in previous_handlers.items():
            signal.signal(signum, handler)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
