"""Entry point: `python -m sitestack_pipeline [serve|baseline]`."""

import argparse
import asyncio
import logging
import os
import sys

import uvicorn

from .app import build_pipeline, create_app
from .config import ConfigError, load_settings
from .logging_setup import configure_logging

logger = logging.getLogger("sitestack_pipeline")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="sitestack_pipeline")
    parser.add_argument("command", nargs="?", choices=["serve", "baseline"], default="serve")
    args = parser.parse_args(argv)

    try:
        settings = load_settings()
    except ConfigError as exc:
        sys.stderr.write(f"configuration error: {exc}\n")
        return 2
    configure_logging(settings.secrets, os.environ.get("LOG_LEVEL", "INFO"))
    pipeline = build_pipeline(settings)

    if args.command == "baseline":
        count = asyncio.run(pipeline.baseline())
        logger.info("baseline recorded", extra={"tickets": count})
        return 0

    uvicorn.run(
        create_app(pipeline),
        host=os.environ.get("HOST", "0.0.0.0"),
        port=int(os.environ.get("PORT", "8080")),
        access_log=False,  # request lines are not needed and must never be a place for secrets
        log_config=None,  # keep the JSON handler
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
