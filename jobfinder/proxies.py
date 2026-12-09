"""Which of the configured scrape proxies are up right now. A proxy machine that is offline
(its chisel port on this server isn't open) would otherwise fail every request sent its way."""
import logging
import re
import socket

from . import settings

log = logging.getLogger("jobfinder.proxies")


def _addr(proxy: str) -> tuple[str, int] | None:
    """host, port of a proxy entry such as user:pass@host:port or http://host:port; None for direct."""
    if proxy in ("localhost", "http://localhost"):
        return None
    rest = re.sub(r"^[a-zA-Z][a-zA-Z0-9+.-]*://", "", proxy).rsplit("@", 1)[-1].split("/")[0]
    host, _, port = rest.rpartition(":")
    return (host.strip("[]") or rest, int(port)) if port.isdigit() else (rest, 80)


def _up(addr: tuple[str, int], timeout: float) -> bool:
    try:
        socket.create_connection(addr, timeout=timeout).close()
        return True
    except OSError:
        return False


def live(proxies: list[str] | None = None, timeout: float = 3.0, check=_up) -> list[str] | None:
    """The configured proxies that accept a connection; None (connect directly) when none are configured
    or none are up. `localhost` (direct) always counts as up."""
    proxies = settings.PROXIES if proxies is None else proxies
    if not proxies:
        return None
    up, down = [], []
    for p in proxies:
        a = _addr(p)
        (up if a is None or check(a, timeout) else down).append(p)
    if down:
        log.warning("skipping offline proxies this run: %s", ", ".join("%s:%d" % _addr(p) for p in down))
    log.info("scraping via %s", ", ".join("direct" if _addr(p) is None else "%s:%d" % _addr(p) for p in up) or "direct")
    if not up:
        log.warning("no proxy is up; connecting directly this run")
        return None
    return up
