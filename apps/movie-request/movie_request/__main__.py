"""movie-request [--config PATH] | --check-config PATH

Serves the Shortcut's API on the configured loopback address. The config path comes from --config, else
$MOVIE_REQUEST_CONFIG, else /etc/homelab-movie-request/config.json. --check-config validates a file and exits:
0 when good, 2 with a one-line reason (never a value from the file) when not; role movie_request runs it before
writing.
"""

from __future__ import annotations

import argparse
import logging
import os
import sys

from . import __version__
from .config import DEFAULT_PATH, ENV_VAR, ConfigError, load

log = logging.getLogger("movie_request")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="movie-request", description="Movie requests from a Shortcut (tailnet only).")
    ap.add_argument("--config", default=os.environ.get(ENV_VAR) or DEFAULT_PATH, help="JSON settings file")
    ap.add_argument("--check-config", metavar="PATH", help="validate a settings file and exit")
    ap.add_argument("--version", action="version", version=f"movie-request {__version__}")
    args = ap.parse_args(argv)

    if args.check_config:
        try:
            load(args.check_config)
        except ConfigError as e:
            print(f"movie-request: {e}", file=sys.stderr)
            return 2
        return 0

    logging.basicConfig(level=logging.INFO, stream=sys.stderr, format="%(levelname)s %(name)s: %(message)s")
    try:
        cfg = load(args.config)
    except ConfigError as e:
        log.error("%s", e)
        return 2

    from .seerr import Client
    from .server import RequestServer
    from .service import RequestService

    service = RequestService(cfg, Client(cfg.seerr_url, cfg.seerr_api_key))
    try:
        server = RequestServer((cfg.listen_host, cfg.listen_port), service)
    except OSError as e:
        log.error("can't listen on %s:%d: %s", cfg.listen_host, cfg.listen_port, e.strerror)
        return 1
    log.info("movie-request %s on %s:%d: %d people, Seerr at %s", __version__, cfg.listen_host, server.server_port,
             len(cfg.users), cfg.seerr_url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
