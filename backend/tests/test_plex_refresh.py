"""library/plex_refresh.py: finding out what's been deleted. The mistake to
fear is calling an episode gone when Plex only couldn't be asked, so most
of these pin when nothing may be marked."""

import pytest

from app.core import config
from app.db import RequestStore
from app.library import plex_refresh
from app.library.filing import _tv_library_listing
from app.library.plex_refresh import PlexRefresh, check_filed_episodes
from app.plex import library as plex_library
from app.plex.client import LibraryIndex, PlexClient, PlexError

SHOW_ID = 95350


class Plex:
    """Every linked server's answers, by address."""

    def __init__(self, monkeypatch):
        self.episodes: dict[str, set] = {}
        self.down: set[str] = set()
        self.scans: list[tuple[str, str]] = []
        self.polls_left = 0
        monkeypatch.setattr(PlexClient, "library_index", self._index)
        monkeypatch.setattr(PlexClient, "show_episodes", lambda _, url, token, key: self._answer(url, self.episodes[url]))
        monkeypatch.setattr(PlexClient, "sections", self._sections)
        monkeypatch.setattr(PlexClient, "refresh_section", lambda _, url, token, key, path=None: self.scans.append((url, key)))

    def _answer(self, url, value):
        if url in self.down:
            raise PlexError("down")
        return value

    def _index(self, url, token, media_type):
        have = self.episodes.get(url)
        items = [] if have is None else [{"title": "Lanterns", "year": 2026, "tmdb_id": SHOW_ID, "rating_key": "1"}]
        return self._answer(url, LibraryIndex(items))

    def _sections(self, url, token):
        busy, self.polls_left = self.polls_left > 0, self.polls_left - 1
        kinds = [("1", "movie"), ("2", "show"), ("3", "artist")]
        return self._answer(url, [{"key": k, "type": t, "locations": [], "refreshing": busy} for k, t in kinds])


@pytest.fixture
def plex(monkeypatch):
    return Plex(monkeypatch)


@pytest.fixture
def store(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "TV_LIBRARY_ROOT", tmp_path)
    store = RequestStore(":memory:")
    store.save_plex_server("m1", "Home", "http://home.invalid", "t")
    show = store.create_show(tmdb_id=SHOW_ID, title="Lanterns")
    for n in (1, 2):
        path = tmp_path / f"Lanterns - s01e{n:02d}.mkv"
        path.write_bytes(b"video")
        row = store.create_episode_request(SHOW_ID, show.id, "Lanterns", 1, n)
        store.update_status(row.id, "downloading", result={"torrent_hash": f"h{n}"})
        store.mark_organized(row.id, [str(path)], [f"h{n}"], "2000-01-01T00:00:00+00:00")
        store.add_show_episode(show.id, 1, n, row.id)
    return store


def _delete(tmp_path, episode):
    (tmp_path / f"Lanterns - s01e{episode:02d}.mkv").unlink()


def _gone(store):
    return [e.episode_number for e in store.list_show_episodes() if e.gone_since]


def test_a_deleted_episode_is_marked_and_put_back_when_it_returns(store, plex, tmp_path):
    plex.episodes["http://home.invalid"] = {(1, 1)}
    _delete(tmp_path, 2)

    assert check_filed_episodes(store) == (1, 0, None)
    assert _gone(store) == [2]
    assert check_filed_episodes(store) == (0, 0, None)  # already known

    plex.episodes["http://home.invalid"] = {(1, 1), (1, 2)}
    assert check_filed_episodes(store) == (0, 1, None)
    assert _gone(store) == []


def test_a_file_still_on_disk_is_not_gone(store, plex):
    plex.episodes["http://home.invalid"] = {(1, 1)}

    assert check_filed_episodes(store) == (0, 0, None)


def test_an_episode_another_server_has_is_not_gone(store, plex, tmp_path):
    store.save_plex_server("m2", "Friends", "http://friends.invalid", "t")
    plex.episodes = {"http://home.invalid": {(1, 1)}, "http://friends.invalid": {(1, 2)}}
    _delete(tmp_path, 2)

    assert check_filed_episodes(store) == (0, 0, None)


def test_a_show_deleted_outright_loses_every_episode(store, plex, tmp_path, monkeypatch):
    other = LibraryIndex([{"title": "Something else", "year": 2020, "tmdb_id": 1, "rating_key": "9"}])
    monkeypatch.setattr(PlexClient, "library_index", lambda *a: other)
    _delete(tmp_path, 1), _delete(tmp_path, 2)
    (tmp_path / "Something else - s01e01.mkv").write_bytes(b"video")

    assert check_filed_episodes(store) == (2, 0, None)


def test_nothing_is_marked_when_a_server_cannot_answer(store, plex, tmp_path):
    store.save_plex_server("m2", "Friends", "http://friends.invalid", "t")
    plex.episodes = {"http://home.invalid": {(1, 1)}, "http://friends.invalid": set()}
    plex.down = {"http://friends.invalid"}
    _delete(tmp_path, 2)

    gone, _, message = check_filed_episodes(store)

    assert (gone, _gone(store)) == (0, [])
    assert "weren't checked" in message


def test_nothing_is_marked_when_plex_lists_no_shows_at_all(store, plex, tmp_path):
    _delete(tmp_path, 2)

    gone, _, message = check_filed_episodes(store)

    assert (gone, _gone(store)) == (0, [])
    assert "isn't listing any shows" in message


def test_nothing_is_marked_when_the_library_folder_is_empty(store, plex, tmp_path):
    """What an unmounted dataset looks like from inside the container."""
    plex.episodes["http://home.invalid"] = set()
    _delete(tmp_path, 1), _delete(tmp_path, 2)

    gone, _, message = check_filed_episodes(store)

    assert (gone, _gone(store)) == (0, [])
    assert "isn't available" in message


def test_a_gone_episode_can_be_asked_for_but_is_not_fetched_by_itself(store, plex, tmp_path):
    plex.episodes["http://home.invalid"] = {(1, 1)}
    _delete(tmp_path, 2)
    check_filed_episodes(store)
    show = store.get_show_by_tmdb_id(SHOW_ID)

    # What the follow check asks: still handled, so it's left deleted.
    assert store.has_show_episode(show.id, 1, 2)
    # What a person's own request asks: free to be taken.
    assert not store.has_live_show_episode(show.id, 1, 2)
    assert store.has_live_show_episode(show.id, 1, 1)

    row = store.create_episode_request(SHOW_ID, show.id, "Lanterns", 1, 2)
    store.add_show_episode(show.id, 1, 2, row.id)

    assert store.has_live_show_episode(show.id, 1, 2)
    assert _gone(store) == []


def test_marking_leaves_an_episode_asked_for_again_meanwhile(store):
    show = store.get_show_by_tmdb_id(SHOW_ID)
    read = [e for e in store.list_landed_episodes()[show.id] if e.episode_number == 2]
    store.forget_show_episode(show.id, 1, 2)
    row = store.create_episode_request(SHOW_ID, show.id, "Lanterns", 1, 2)
    store.add_show_episode(show.id, 1, 2, row.id)

    store.mark_show_episodes_gone(read, True)

    assert _gone(store) == []


def test_a_refresh_scans_waits_and_drops_what_was_kept(store, plex, tmp_path):
    plex.episodes["http://home.invalid"] = {(1, 1)}
    plex.polls_left = 3
    _delete(tmp_path, 2)
    plex_library._library_index_cache.set(("kept",), "old")
    plex_library._show_episodes_cache[("kept", "", None)] = (0.0, set())
    _tv_library_listing.set(("kept",), [])
    dropped, sleeps = [], []
    refresh = PlexRefresh(on_checked=lambda: dropped.append(True), sleep=sleeps.append)

    refresh.run(store)

    assert plex.scans == [("http://home.invalid", "1"), ("http://home.invalid", "2")]  # not the music
    assert len(sleeps) == 3
    assert refresh.status() == {"state": "done", "gone": 1, "back": 0, "message": None}
    assert dropped == [True]
    assert not plex_library._library_index_cache.get(("kept",))[1]
    assert ("kept", "", None) not in plex_library._show_episodes_cache
    assert not _tv_library_listing.get(("kept",))[1]


def test_a_refresh_says_which_server_it_couldnt_reach(store, plex, tmp_path):
    store.save_plex_server("m2", "Friends", "http://friends.invalid", "t")
    plex.episodes = {"http://home.invalid": {(1, 1)}, "http://friends.invalid": set()}
    plex.down = {"http://friends.invalid"}
    _delete(tmp_path, 2)
    refresh = PlexRefresh(sleep=lambda _: None)

    refresh.run(store)
    assert refresh.status()["state"] == "done"
    assert "Couldn't reach Friends" in refresh.status()["message"]
    assert _gone(store) == []

    plex.down.add("http://home.invalid")
    refresh.run(store)
    assert refresh.status()["state"] == "failed"


def test_a_scan_that_never_ends_is_not_waited_on_forever(store, plex, monkeypatch):
    monkeypatch.setattr(plex_refresh, "SCAN_WAIT_SECONDS", 0)
    plex.episodes["http://home.invalid"] = {(1, 1), (1, 2)}
    plex.polls_left = 1000
    refresh = PlexRefresh(sleep=lambda _: None)

    refresh.run(store)

    assert refresh.status()["state"] == "done"
    assert "still scanning" in refresh.status()["message"]


def test_a_second_press_joins_the_first(store, monkeypatch):
    refresh = PlexRefresh()
    runs = []
    monkeypatch.setattr(refresh, "run", runs.append)

    assert refresh.start(store)["state"] == "scanning"
    assert refresh.start(store)["state"] == "scanning"
    assert len(runs) == 1
