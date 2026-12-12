"""Run jukebox: the public app and (when AirPlay is enabled) the internal audio port."""

from __future__ import annotations

import asyncio
import logging
import os
import sys

import uvicorn

from .config import Config, ConfigError
from .web import build_services, create_app, create_internal_app
from .youtube import ffmpeg_available


def main() -> int:
    logging.basicConfig(
        level=os.environ.get("JUKEBOX_LOG_LEVEL", "INFO").upper(),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    try:
        cfg = Config.from_env()
    except ConfigError as exc:
        print(f"jukebox: configuration error: {exc}", file=sys.stderr)
        return 2
    if not ffmpeg_available():
        print("jukebox: ffmpeg is required on PATH", file=sys.stderr)
        return 2
    services = build_services(cfg)
    public = uvicorn.Server(
        uvicorn.Config(
            create_app(services),
            host="0.0.0.0",  # noqa: S104 - container; the gateway is the only peer
            port=cfg.port,
            proxy_headers=False,
            access_log=False,
            log_level="info",
        )
    )
    servers = [public.serve()]
    if cfg.airplay_enabled:
        internal = uvicorn.Server(
            uvicorn.Config(
                create_internal_app(services),
                host="0.0.0.0",  # noqa: S104
                port=cfg.internal_port,
                access_log=False,
                log_level="warning",
                lifespan="off",
            )
        )
        servers.append(internal.serve())
    logging.getLogger("jukebox").info(
        "jukebox on :%d (auth=%s, airplay=%s, sponsorblock=%s)",
        cfg.port,
        cfg.auth_mode,
        "on" if cfg.airplay_enabled else "off",
        ",".join(sorted(cfg.sponsorblock)) or "off",
    )

    async def run() -> None:
        await asyncio.gather(*servers)

    asyncio.run(run())
    return 0


if __name__ == "__main__":
    sys.exit(main())
