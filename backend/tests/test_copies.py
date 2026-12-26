"""library/copies.py: which file is an episode's copy, and ruling it out.
Everything here ends in a deletion, so most of these pin what must *not*
be picked."""

from pathlib import Path

import pytest

from app.core import config
from app.db import RequestStore
from app.library import copies
from app.library.copies import EpisodeCopies, bin_files, episode_copies, filed_items, rule_out, single_episode_torrents
from app.matching.tv_resolve import resolve_show
from app.plex.client import PlexClient
from tests.test_api import FakeTMDBClient

SHOW_ID = 95350


@pytest.fixture
def store():
    return RequestStore(":memory:")


@pytest.fixture
def identity():
    return resolve_show(SHOW_ID, FakeTMDBClient())


def _file(folder: Path, name: str, data: bytes = b"video") -> Path:
    path = folder / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def _filed_pack(store, paths, season=1, release="Lanterns.S01.1080p.WEB-DL-GRP", torrent_hash="pack"):
    show = store.get_show_by_tmdb_id(SHOW_ID) or store.create_show(tmdb_id=SHOW_ID, title="Lanterns")
    row = store.create_pack_request(SHOW_ID, show.id, "Lanterns", season)
    store.update_status(row.id, "downloading", result={"torrent_hash": torrent_hash, "winner": {"fileName": release}})
    store.mark_organized(row.id, [str(p) for p in paths], [torrent_hash], "2000-01-01T00:00:00+00:00")
    return row


def _plex_plays(monkeypatch, store, files):
    store.save_plex_server("m", "Home", "http://plex.invalid", "t")
    monkeypatch.setattr(PlexClient, "locate", lambda self, *a, **k: {"rating_key": "1", "title": "Lanterns", "year": 2026})
    monkeypatch.setattr(PlexClient, "episode_files", lambda self, *a: files)


def test_a_season_packs_episode_is_found_by_the_name_it_was_filed_under(store, identity, tmp_path):
    one, two = _file(tmp_path, "Lanterns - s01e01 - Pilot.mkv"), _file(tmp_path, "Lanterns - s01e02.mkv")
    _filed_pack(store, [one, two])

    assert episode_copies(store, identity, 1, 2).paths == [two]
    assert len(filed_items(store, SHOW_ID, 1)) == 2
    assert filed_items(store, SHOW_ID, 2) == []


def test_another_shows_episode_carried_in_the_same_pack_is_not_this_ones(store, identity, tmp_path):
    """A pack that brings an earlier show with it is recorded under the
    show that asked for it; the folder says whose the file really is."""
    other = _file(tmp_path / "Older Show (2001) {tmdb-7}" / "Season 01", "Older Show - s01e01.mkv")
    _filed_pack(store, [other])

    assert filed_items(store, SHOW_ID, 1, 1) == []
    assert episode_copies(store, identity, 1, 1).paths == []


def test_plex_points_at_a_file_this_app_never_added(store, identity, tmp_path, monkeypatch):
    path = _file(tmp_path, "lanterns.101.mkv")
    _plex_plays(monkeypatch, store, {(1, 1): [str(path)], (1, 2): ["/elsewhere/2.mkv"]})

    assert episode_copies(store, identity, 1, 1).paths == [path]
    missing = episode_copies(store, identity, 1, 2)
    assert missing.paths == [] and "can't find" in missing.reason


def test_plexs_path_is_matched_folder_and_all_under_a_different_mount(store, identity, tmp_path, monkeypatch):
    """Two shows can both have an "S01E01.mkv"; the name alone would
    delete whichever was found first."""
    monkeypatch.setattr(config, "TV_LIBRARY_ROOT", tmp_path)
    _file(tmp_path / "A Different Show" / "Season 1", "S01E01.mkv")
    _plex_plays(monkeypatch, store, {(1, 1): ["/data/tv/Lanterns/Season 1/S01E01.mkv"]})
    assert episode_copies(store, identity, 1, 1).paths == []

    mine = _file(tmp_path / "Lanterns" / "Season 1", "S01E01.mkv")
    assert episode_copies(store, identity, 1, 1).paths == [mine]


def test_a_file_that_is_two_episodes_is_left_alone(store, identity, tmp_path, monkeypatch):
    path = str(_file(tmp_path, "Lanterns S01E01-E02.mkv"))
    _plex_plays(monkeypatch, store, {(1, 1): [path], (1, 2): [path]})

    found = episode_copies(store, identity, 1, 1)
    assert found.paths == [] and "more than one episode" in found.reason


def test_two_copies_in_plex_are_not_guessed_between(store, identity, tmp_path, monkeypatch):
    files = [str(_file(tmp_path, "a.mkv")), str(_file(tmp_path, "b.mkv"))]
    _plex_plays(monkeypatch, store, {(1, 1): files})

    found = episode_copies(store, identity, 1, 1)
    assert found.paths == [] and "more than one copy" in found.reason


def test_a_bad_episode_doesnt_rule_out_the_pack_it_came_in(store, identity, tmp_path):
    path = _file(tmp_path, "Lanterns - s01e02.mkv", b"12345")
    _filed_pack(store, [path])
    found = episode_copies(store, identity, 1, 2)

    rule_out(store, SHOW_ID, 1, 2, found)

    assert store.get_rejected_torrent_hashes(SHOW_ID) == set()
    [rejected] = store.get_rejected_releases(SHOW_ID)
    assert rejected["size_bytes"] == 5 and "Lanterns" not in rejected["name"]
    assert single_episode_torrents(found, 1, 2) == set()


def test_an_episodes_own_release_is_ruled_out_by_name_and_hash(store):
    item = {"path": "/tv/x.mkv", "release_name": "Lanterns.S01E02.1080p.WEB-GRP", "torrent_hash": "abc", "size_bytes": 5}
    found = EpisodeCopies(paths=[Path("/tv/x.mkv")], items=[item])

    rule_out(store, SHOW_ID, 1, 2, found)

    assert store.get_rejected_torrent_hashes(SHOW_ID) == {"abc"}
    assert store.get_rejected_releases(SHOW_ID) == [{"name": "Lanterns.S01E02.1080p.WEB-GRP", "size_bytes": None}]
    assert single_episode_torrents(found, 1, 2) == {"abc"}


def test_binning_a_file_drops_the_kept_library_listing(store, tmp_path, monkeypatch):
    dropped = []
    monkeypatch.setattr(copies, "forget_tv_listing", lambda: dropped.append(True))
    path = _file(tmp_path, "x.mkv")

    assert bin_files(store, [path]) == ["x.mkv"]
    assert not path.exists() and dropped


def test_episode_files_reads_every_part_and_show_episodes_its_keys():
    from tests.test_plex import FakeResponse, FakeSession

    listing = {"MediaContainer": {"Metadata": [
        {"parentIndex": 1, "index": 1, "Media": [{"Part": [{"file": "/a.mkv"}]}, {"Part": [{"file": "/b.mkv"}]}]},
        {"parentIndex": 1, "index": 2},
        {"title": "no numbers"},
    ]}}
    client = PlexClient("c", session=FakeSession(get_responses=[FakeResponse(json_data=listing)] * 2))

    assert client.episode_files("http://p", "t", "9") == {(1, 1): ["/a.mkv", "/b.mkv"], (1, 2): []}
    assert client.show_episodes("http://p", "t", "9") == {(1, 1), (1, 2)}
