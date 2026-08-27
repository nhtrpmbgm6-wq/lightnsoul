"""Entry point: ``python -m gateway.main`` or the ``remp-gateway`` console script."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import signal
import sys

import uvicorn

from .api import create_app
from .config import GatewayConfig
from .service import GatewayService


def configure_logging() -> None:
    """Structured-ish logging that stays readable on a serial console.

    JSON logging is available by setting REMP_LOG_JSON=1; the default is
    human-readable because the person reading these logs is often a volunteer
    with a laptop plugged into a Raspberry Pi, not a log aggregator.
    """
    import os

    if os.environ.get("REMP_LOG_JSON", "").lower() in {"1", "true", "yes"}:
        import json

        class JsonFormatter(logging.Formatter):
            def format(self, record: logging.LogRecord) -> str:
                payload = {
                    "at": self.formatTime(record, "%Y-%m-%dT%H:%M:%S%z"),
                    "level": record.levelname,
                    "logger": record.name,
                    "message": record.getMessage(),
                }
                if record.exc_info:
                    payload["exception"] = self.formatException(record.exc_info)
                return json.dumps(payload)

        handler: logging.Handler = logging.StreamHandler(sys.stdout)
        handler.setFormatter(JsonFormatter())
        logging.basicConfig(level=logging.INFO, handlers=[handler], force=True)
    else:
        logging.basicConfig(
            level=logging.INFO,
            format="%(asctime)s %(levelname)-7s %(name)-28s %(message)s",
            datefmt="%H:%M:%S",
        )


async def run() -> None:
    configure_logging()
    config = GatewayConfig.from_env()
    service = GatewayService(config)
    await service.start()

    app = create_app(service, config)
    server = uvicorn.Server(
        uvicorn.Config(app, host=config.host, port=config.port, log_level="info", access_log=False)
    )

    loop = asyncio.get_running_loop()
    stopping = asyncio.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        with contextlib.suppress(NotImplementedError):
            loop.add_signal_handler(sig, stopping.set)

    serve_task = asyncio.create_task(server.serve())
    await stopping.wait()
    server.should_exit = True
    with contextlib.suppress(Exception):
        await serve_task
    await service.stop()


def main() -> None:
    with contextlib.suppress(KeyboardInterrupt):
        asyncio.run(run())


if __name__ == "__main__":
    main()
