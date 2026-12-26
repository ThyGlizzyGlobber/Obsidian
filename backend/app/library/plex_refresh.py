"""Settings › Plex "Refresh Plex": look at Plex again, now.

Obsidian keeps what Plex told it for a couple of minutes, and an episode it
filed itself is "On Plex" on its own record's word for good. So something
deleted, in Plex or straight off the disk, went on showing as there. This
has every server scan its libraries, waits for the scans, drops what was
kept, and checks each filed episode against what Plex now has.

An episode is only called gone when every server answered, none has it, and
the file isn't on disk either. Anything short of that (a server that's off,
a library folder that isn't mounted) leaves the record alone, and says so.
Nothing is deleted or downloaded: the episode's page offers it again, and
if it turns up later the next refresh puts it back."""

import logging
import threading
import time
from collections.abc import Callable
from pathlib import Path

import requests

from app.box import drives
from app.library.copies import filed_items
from app.library.filing import forget_tv_listing
from app.plex.client import PlexError, client_from_settings
from app.plex.library import every_servers_shows, forget_plex_answers

logger = logging.getLogger(__name__)

# How long to wait for the scans. A big library on spinning disks takes a
# few minutes; past this the check goes ahead with what Plex has so far.
SCAN_WAIT_SECONDS = 300
SCAN_POLL_SECONDS = 2


class PlexRefresh:
    """One refresh at a time, on its own thread; `status()` is what the
    page polls."""

    def __init__(self, on_checked: Callable[[], None] | None = None, sleep: Callable[[float], None] = time.sleep):
        """`on_checked` drops whatever a higher layer keeps of Plex's
        answers, at the same moment as this drops its own."""
        self._on_checked = on_checked
        self._sleep = sleep
        self._lock = threading.Lock()
        self._status: dict = {"state": "idle", "gone": 0, "back": 0, "message": None}

    def status(self) -> dict:
        with self._lock:
            return dict(self._status)

    def _set(self, **changes) -> None:
        with self._lock:
            self._status.update(changes)

    def start(self, store) -> dict:
        with self._lock:
            if self._status["state"] in ("scanning", "checking"):
                return dict(self._status)
            self._status = {"state": "scanning", "gone": 0, "back": 0, "message": None}
            started = dict(self._status)
        threading.Thread(target=self.run, args=(store,), name="plex-refresh", daemon=True).start()
        return started

    def run(self, store) -> None:
        try:
            unreachable, finished = self._scan(store)
            self._set(state="checking")
            forget_plex_answers()
            forget_tv_listing()
            if self._on_checked:
                self._on_checked()
            servers = store.list_plex_servers()
            if servers and len(unreachable) == len(servers):
                self._set(state="failed", message=f"Couldn't reach {_names(unreachable)}.")
                return
            message = None
            if unreachable:
                message = f"Couldn't reach {_names(unreachable)}, so deleted episodes weren't checked."
            else:
                gone, back, message = check_filed_episodes(store)
                self._set(gone=gone, back=back)
                if not finished:
                    message = message or "Plex is still scanning. Refresh again later to catch the rest."
            self._set(state="done", message=message)
        except Exception:  # noqa: BLE001 — the page is waiting for an ending
            logger.exception("plex refresh failed")
            self._set(state="failed", message="Something went wrong while checking Plex.")

    def _scan(self, store) -> tuple[list[str], bool]:
        """Starts a scan of every movie and show library and waits for
        them: the servers that didn't answer, and whether every scan ended."""
        client = client_from_settings(store.get_settings())
        unreachable: list[str] = []
        scanning = []
        for server in store.list_plex_servers():
            try:
                for section in _libraries(client, server):
                    client.refresh_section(server.url, server.token, section["key"])
                scanning.append(server)
            except (PlexError, requests.RequestException) as exc:
                logger.info("plex refresh: %s didn't answer: %s", server.display_name, exc)
                unreachable.append(server.display_name)
        deadline = time.monotonic() + SCAN_WAIT_SECONDS
        while scanning:
            # Waited before the first look too: Plex takes a moment to say
            # a scan it has just been asked for is running.
            self._sleep(SCAN_POLL_SECONDS)
            still = []
            for server in scanning:
                try:
                    if any(s["refreshing"] for s in _libraries(client, server)):
                        still.append(server)
                except (PlexError, requests.RequestException):
                    unreachable.append(server.display_name)
            scanning = still
            if scanning and time.monotonic() >= deadline:
                return unreachable, False
        return unreachable, True


def _libraries(client, server) -> list[dict]:
    return [s for s in client.sections(server.url, server.token) if s["type"] in ("movie", "show")]


def _names(names: list[str]) -> str:
    return " or ".join(names)


def check_filed_episodes(store) -> tuple[int, int, str | None]:
    """Marks the episodes that have been deleted, and unmarks any that are
    back: how many of each, and why nothing was checked if it wasn't."""
    landed = store.list_landed_episodes()
    if not landed:
        return 0, 0, None
    if not _tv_library_is_there():
        return 0, 0, "The TV library folder isn't available, so deleted episodes weren't checked."
    try:
        lookup = every_servers_shows(store)
        if lookup is None:
            return 0, 0, "Plex isn't listing any shows, so deleted episodes weren't checked."
        gone, back = [], []
        for show_id, episodes in landed.items():
            show = store.get_show(show_id)
            if show is None:
                continue  # unfollowed; its page has no record to be wrong
            on_plex = lookup(show.title, show.tmdb_id)
            for episode in episodes:
                where = (episode.season_number, episode.episode_number)
                here = where in on_plex or _on_disk(store, show.tmdb_id, *where)
                if here and episode.gone_since:
                    back.append(episode)
                elif not here and not episode.gone_since:
                    gone.append(episode)
    except (PlexError, requests.RequestException) as exc:
        logger.info("plex refresh: episodes not checked: %s", exc)
        return 0, 0, "Plex stopped answering, so deleted episodes weren't checked."
    store.mark_show_episodes_gone(gone, True)
    store.mark_show_episodes_gone(back, False)
    logger.info("plex refresh: %d episode(s) gone, %d back", len(gone), len(back))
    return len(gone), len(back), None


def _tv_library_is_there() -> bool:
    """A dataset or drive that isn't mounted is an absent folder, or an
    empty one: neither says anything about what was deleted."""
    roots = drives.library_roots("tv")
    try:
        return bool(roots) and all(r.is_dir() for r in roots) and any(next(r.iterdir(), None) for r in roots)
    except OSError:
        return False


def _on_disk(store, tmdb_id: int, season: int, episode: int) -> bool:
    return any(Path(item["path"]).is_file() for item in filed_items(store, tmdb_id, season, episode))
