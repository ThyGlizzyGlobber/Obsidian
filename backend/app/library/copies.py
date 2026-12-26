"""Which file is the household's copy of one episode, and binning it.

Behind "Replace it" and "This copy is broken" on the show page. Both end
in deleting somebody's file, so the question is only ever answered by a
record of what the file is, never by a name that looks right:

- the library ledger (`library_items`), for anything this app filed. A
  file from a season pack is recorded without its episode number, so that
  is read back off the name this app gave it;
- otherwise Plex, which says exactly which file it plays for the episode.
  Most libraries are older than this app, so without this the button
  would be dead on most of them.

A file Plex plays for more than one episode is never the answer: binning
it would take the others with it.
"""

import logging
import re
from dataclasses import dataclass, field
from pathlib import Path

from app.library.filing import forget_tv_listing
from app.matching.normalize import extract_episode_identity, tokenize
from app.matching.tv_resolve import ShowIdentity
from app.matching.tv_score import has_episode_token
from app.plex import library as plex_library

logger = logging.getLogger(__name__)

_TMDB_HINT_RE = re.compile(r"\{tmdb-(\d+)\}")
# A file name says which release it is only while it still carries a
# resolution. Looser words don't do: a show called "Web Therapy" would
# have every release of it ruled out by its own title.
_RESOLUTION_TOKENS = {"2160p", "1080p", "720p", "480p"}


@dataclass
class EpisodeCopies:
    """The files that are one episode. `items` are the ledger rows among
    them; `reason` says why there are none, in words for the page."""

    paths: list[Path] = field(default_factory=list)
    items: list[dict] = field(default_factory=list)
    reason: str | None = None


def filed_items(store, tmdb_id: int, season: int, episode: int | None = None) -> list[dict]:
    """The ledger's files for one season of a show, or one episode of it,
    however they arrived."""
    found = []
    for item in store.get_library_items(tmdb_id):
        if item["media_type"] not in ("episode", "pack"):
            continue
        # A pack that carried another show in front of this one is
        # recorded under this show's id; the folder names the real one.
        hint = _TMDB_HINT_RE.search(item["path"])
        if hint and int(hint.group(1)) != tmdb_id:
            continue
        where = (item["season_number"], item["episode_number"])
        if where[1] is None:
            where = extract_episode_identity(tokenize(Path(item["path"]).stem))
        if where and where[0] == season and episode in (None, where[1]):
            found.append(item)
    return found


def episode_copies(store, identity: ShowIdentity, season: int, episode: int) -> EpisodeCopies:
    items = [i for i in filed_items(store, identity.tmdb_id, season, episode) if Path(i["path"]).is_file()]
    if items:
        return EpisodeCopies(paths=[Path(i["path"]) for i in items], items=items)
    path, reason = plex_library.episode_file_on_any_server(
        store, identity.title, identity.first_air_year, identity.tmdb_id, season, episode
    )
    return EpisodeCopies(paths=[path]) if path is not None else EpisodeCopies(reason=reason)


def rule_out(store, tmdb_id: int, season: int, episode: int, copies: EpisodeCopies) -> None:
    """Blacklists the release this copy came from, so the search for
    another can't answer with the same one.

    A copy out of a season pack is ruled out by its own size alone: the
    rest of that pack may be perfectly good, and one bad episode is no
    reason never to take the pack again."""
    by_path = {item["path"]: item for item in copies.items}
    for path in copies.paths:
        item = by_path.get(str(path), {})
        release = item.get("release_name")
        if release and has_episode_token(tokenize(release), season, episode):
            store.add_rejected_release(tmdb_id, release)
            if item.get("torrent_hash"):
                store.add_rejected_torrent(tmdb_id, item["torrent_hash"])
            continue
        try:
            size = path.stat().st_size
        except OSError:
            size = item.get("size_bytes")
        named = bool(set(tokenize(path.stem)) & _RESOLUTION_TOKENS)
        # One row per name, so an unnamed copy carries its size in its
        # name: a second bad copy of the episode must not be dropped.
        name = path.stem if named else f"s{season:02d}e{episode:02d} {size}"
        store.add_rejected_release(tmdb_id, name, size)


def single_episode_torrents(copies: EpisodeCopies, season: int, episode: int) -> set[str]:
    """The torrents that brought only this episode — safe to remove with
    it. A pack's torrent is still the source of its other episodes."""
    return {
        item["torrent_hash"]
        for item in copies.items
        if item.get("torrent_hash") and has_episode_token(tokenize(item.get("release_name") or ""), season, episode)
    }


def bin_files(store, paths: list[Path]) -> list[str]:
    """Deletes files from the library and the ledger. Raises OSError on
    the first that won't go, with the ledger still right about the rest."""
    removed = []
    try:
        for path in paths:
            path.unlink(missing_ok=True)
            store.remove_library_item(str(path))
            removed.append(path.name)
    finally:
        # The show page reads a listing of the library kept for two
        # minutes, which would go on calling a binned episode "On Plex".
        forget_tv_listing()
    return removed
