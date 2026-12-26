"""qBittorrent client wrapper: search executor, category management, adding
torrents, and existing-torrent/free-space lookups. Talks only to the
qBittorrent WebUI API over the network — no Docker socket, no other
privileged access."""

import inspect
import time

import qbittorrentapi

from app.core import config

# The first WebAPI whose torrents/add takes a `downloader` (qBittorrent 5.2).
_PLUGIN_DOWNLOAD_API = (2, 13, 1)

# torrents/trackers' `status` for one that has been contacted and answered.
_TRACKER_WORKING = 2


class QBTError(RuntimeError):
    pass


class QBTClient:
    def __init__(self, host: str, port: int, username: str = "", password: str = ""):
        # Stored alongside the real qbittorrentapi client (frontend
        # migration Part E) so api/deps.py's get_qbt dependency can tell
        # whether the resolved config actually changed since this
        # instance was built, without needing its own separate tracking.
        if not host:
            # Not set up yet (no QBIT_HOST, nothing saved by the wizard).
            # Refused here rather than handed to qbittorrentapi, which would
            # quietly try localhost instead.
            raise ValueError("qBittorrent isn't set up yet")
        self.host = host
        self.port = port
        self.username = username
        self.password = password
        self._client = qbittorrentapi.Client(host=host, port=port, username=username, password=password)
        self._client.auth_log_in()

    def search(self, pattern: str, category: str = "movies", plugins: str = "enabled") -> list[dict]:
        """Runs one search job to completion (or the time ceiling), always
        deleting the job in `finally`. Returns the raw result rows.

        Colons are left out, as anyone typing a title into a tracker would:
        no release name can hold one, and plugins like limetorrents and eztv
        put the pattern straight into the page's address."""
        pattern = " ".join(pattern.replace(":", " ").split())
        job = self._client.search.start(pattern=pattern, plugins=plugins, category=category)
        try:
            elapsed = 0.0
            while elapsed < config.SEARCH_CEILING_SECONDS:
                status = job.status()[0]
                if status["status"] == "Stopped":
                    break
                time.sleep(config.SEARCH_POLL_INTERVAL_SECONDS)
                elapsed += config.SEARCH_POLL_INTERVAL_SECONDS
            return self._name_downloaders([dict(r) for r in job.results().get("results", [])])
        finally:
            job.delete()

    def _name_downloaders(self, rows: list[dict]) -> list[dict]:
        """Marks each row whose link is the site's own details page with the
        plugin that can turn that page into a torrent (`_downloader`).

        limetorrents and torrentproject only ever return such rows: their
        plugins read the magnet off the page at download time, which is what
        qBittorrent's own search tab does when a result is double-clicked.
        Without the mark the row can't be added and is dropped
        (score.is_trustworthy) — and on 2026-12-27, with torlock blocking the
        VPN, that threw away most of what a search found, every copy of an
        episode with thousands of seeders among them.

        qBittorrent does the fetching, never this app: on a box, only
        qBittorrent is behind the VPN."""
        pages = [
            r
            for r in rows
            if r.get("engineName")
            and r.get("fileUrl")
            and r["fileUrl"] == r.get("descrLink")
            and not r["fileUrl"].startswith("magnet:")
        ]
        if pages and self._can_download_through_plugins():
            for row in pages:
                row["_downloader"] = row["engineName"]
        return rows

    def _can_download_through_plugins(self) -> bool:
        """Both halves have to know `downloader`: an older qBittorrent
        ignores it and fetches the page as if it were a torrent, and an
        older client library (a git-pull install keeps the one it was built
        with) doesn't send it."""
        if "downloader" not in inspect.signature(self._client.torrents_add).parameters:
            return False
        try:
            version = tuple(int(part) for part in str(self._client.app_web_api_version()).split("."))
        except ValueError:
            return False
        return version >= _PLUGIN_DOWNLOAD_API

    def ping(self) -> bool:
        """Cheap, read-only reachability check for /api/health — this
        client already authenticated at construction time, but that only
        proves qBittorrent was up at *startup*; a healthcheck needs to know
        it's still reachable right now (network blip, qBittorrent restart)."""
        try:
            self._client.app_version()
            return True
        except Exception:
            return False

    def existing_torrent_hashes(self) -> set[str]:
        """Infohashes already present in qBittorrent, for dedup against a
        fresh search result set."""
        return {t.hash.lower() for t in self._client.torrents_info()}

    def list_torrents(self) -> list[dict]:
        """Every torrent qBittorrent holds (hash, name, progress, ...)."""
        return [dict(t) for t in self._client.torrents_info()]

    def free_space_bytes(self) -> int:
        return self._client.sync_maindata().get("server_state", {}).get("free_space_on_disk", 0)

    def ensure_category(self, category: str) -> None:
        if category not in self._client.torrents_categories():
            self._client.torrents_create_category(name=category)

    def add_torrent(
        self, file_url: str, category: str, save_path: str | None = None, downloader: str | None = None
    ) -> None:
        """`torrents_add` reports its outcome two different ways depending
        on server version: a plain "Ok."/"Fails." string (older), or
        richer per-torrent metadata for WebAPI 2.14+ — {added_torrent_ids,
        success_count, pending_count, failure_count} — confirmed live
        against this household's real instance (qBittorrent v5.2.3, WebAPI
        2.15.1), which always takes this second form.

        Only a *confirmed* synchronous failure is trustworthy here: a
        direct .torrent URL (the majority of real winners) is still
        "pending" — not yet "success" — the instant this call returns,
        since qBittorrent hasn't finished fetching it yet. Confirmed live:
        a torlock winner came back `{'failure_count': 0, 'pending_count':
        1, 'success_count': 0}` and was genuinely present in qBittorrent
        moments later. Treating "pending" as a failure here would reject
        real successes — whether a pending add actually lands is verified
        for real by pipeline.py's `_capture_new_hashes` retry loop, not
        synchronously here.

        WebAPI 2.14+ answers a confirmed failure with a 409 (and an unknown
        `downloader` with a 400), which the client library raises. Both are
        this one release being refused, so they become a QBTError like any
        other and the next candidate is tried.

        `downloader` is the search plugin that turns `file_url`, a page,
        into a torrent — see `_name_downloaders`."""
        # A box names the drive to save on (app/box/drives.py). Automatic
        # torrent management would move it to the category's own folder,
        # so it's off for a torrent given a path.
        placement = {"save_path": save_path, "use_auto_torrent_management": False} if save_path else {}
        if downloader:
            placement["downloader"] = downloader
        try:
            result = self._client.torrents_add(urls=file_url, category=category, **placement)
        except (qbittorrentapi.HTTP400Error, qbittorrentapi.HTTP409Error) as exc:
            raise QBTError(f"qBittorrent rejected the add ({exc}): {file_url}") from exc
        if isinstance(result, str):
            if result.strip() != "Ok.":
                raise QBTError(f"qBittorrent rejected the add ({result!r}): {file_url}")
        elif getattr(result, "failure_count", 0):
            raise QBTError(f"qBittorrent rejected the add ({dict(result)!r}): {file_url}")

    def torrent_info(self, torrent_hash: str) -> dict | None:
        """A single torrent's current state, for Stage 3's download-progress
        watcher. `None` if it's gone (e.g. removed manually)."""
        results = self._client.torrents_info(torrent_hashes=torrent_hash)
        return dict(results[0]) if results else None

    def torrents_info_many(self, torrent_hashes: list[str]) -> dict[str, dict]:
        """`torrent_info` for several torrents in one WebUI call, keyed by
        lowercased hash — the watcher polls every downloading row at once.
        A hash qBittorrent no longer holds is simply absent."""
        if not torrent_hashes:
            return {}
        results = self._client.torrents_info(torrent_hashes=list(torrent_hashes))
        return {t.hash.lower(): dict(t) for t in results}

    def tracker_seeds(self, torrent_hash: str) -> int | None:
        """The most seeds any one tracker says this torrent has, or `None`
        when none has answered yet — which says nothing about the swarm: the
        VPN may be down, or the torrent still queued.

        `torrents_info`'s own `num_complete` can't be used for this, since it
        reads 0 both for "no seeds" and for "nobody has said". The DHT, PeX
        and LSD rows qBittorrent lists alongside the trackers only count
        peers already connected, so they're left out."""
        try:
            trackers = self._client.torrents_trackers(torrent_hash=torrent_hash)
        except qbittorrentapi.NotFound404Error:
            return None  # removed since the caller last looked
        answers = [
            t["num_seeds"]
            for t in trackers
            if not t["url"].startswith("** [") and t["status"] == _TRACKER_WORKING and t["num_seeds"] >= 0
        ]
        return max(answers, default=None)

    def torrent_files(self, torrent_hash: str) -> list[dict]:
        """A completed (or in-progress) torrent's file list — name (relative
        to its `save_path`, may include subfolders for a multi-file
        torrent) and size — for Stage 11's `select_video_file` (library/filing.py)
        to pick the real episode file out of."""
        return [dict(f) for f in self._client.torrents_files(torrent_hash=torrent_hash)]

    def delete_torrent(self, torrent_hash: str, delete_files: bool = True) -> None:
        """Cancel a request from this app's own UI: removes the torrent
        from qBittorrent and, by default, its downloaded files/folder too —
        not just a queue entry, the actual media on disk."""
        self._client.torrents_delete(delete_files=delete_files, torrent_hashes=torrent_hash)
