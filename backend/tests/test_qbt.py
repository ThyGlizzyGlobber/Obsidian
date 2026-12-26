"""qbt.py's add_torrent() success/failure check — the rest of QBTClient is
a thin qbittorrent-api pass-through, validated live against the real NAS
rather than unit tested (see project.md's Stage 2/3 manual validation
runs)."""

import pytest
import qbittorrentapi

from app.qbittorrent.client import QBTClient, QBTError


class FakeMetadata(dict):
    """Stands in for qbittorrentapi's TorrentsAddedMetadata: dict-like
    (qbt.py's error path does `dict(result)`) but also attribute-accessible
    (`getattr(result, "failure_count", 0)`), matching the real object."""

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        for key, value in kwargs.items():
            setattr(self, key, value)


def _client_with_fake_underlying(add_torrent_return):
    client = object.__new__(QBTClient)  # skip __init__'s real auth_log_in()
    client._client = type("FakeUnderlyingClient", (), {"torrents_add": lambda self, **kwargs: add_torrent_return})()
    return client


def test_no_host_means_not_set_up_rather_than_some_default_machine():
    with pytest.raises(ValueError):
        QBTClient("", 30024)


# -- ping() — /api/health's reachability check --


def test_ping_returns_true_when_qbittorrent_responds():
    client = object.__new__(QBTClient)
    client._client = type("FakeUnderlyingClient", (), {"app_version": lambda self: "v5.2.3"})()
    assert client.ping() is True


def test_ping_returns_false_when_qbittorrent_is_unreachable():
    def _raise(self):
        raise ConnectionError("no route to host")

    client = object.__new__(QBTClient)
    client._client = type("FakeUnderlyingClient", (), {"app_version": _raise})()
    assert client.ping() is False


# -- older qBittorrent: plain "Ok."/"Fails." string --


def test_add_torrent_succeeds_on_ok_string():
    client = _client_with_fake_underlying("Ok.")
    client.add_torrent("magnet:?xt=urn:btih:AAAA", category="movies")  # does not raise


def test_add_torrent_raises_on_fails_string():
    client = _client_with_fake_underlying("Fails.")
    with pytest.raises(QBTError):
        client.add_torrent("http://dead-link.example/x.torrent", category="movies")


# -- newer qBittorrent (WebAPI 2.14+, confirmed live against the real NAS
#    at v5.2.3 / WebAPI 2.15.1): per-torrent metadata object --


def test_add_torrent_succeeds_when_metadata_reports_no_failures():
    client = _client_with_fake_underlying(FakeMetadata(added_torrent_ids=["aaaa"], success_count=1, pending_count=0, failure_count=0))
    client.add_torrent("magnet:?xt=urn:btih:AAAA", category="movies")  # does not raise


def test_add_torrent_succeeds_when_metadata_reports_pending_not_failed():
    """The real case found live: a direct .torrent URL (torlock) qBittorrent
    hasn't finished fetching yet reports as "pending", not "success" — that
    must not be treated as a failure. Whether it actually lands is verified
    for real by pipeline.py's hash-capture retry loop, not here."""
    client = _client_with_fake_underlying(
        FakeMetadata(added_torrent_ids=[], success_count=0, pending_count=1, failure_count=0)
    )
    client.add_torrent("https://www.torlock.com/tor/6952888.torrent", category="movies")  # does not raise


def test_add_torrent_raises_when_metadata_reports_a_failure():
    client = _client_with_fake_underlying(
        FakeMetadata(added_torrent_ids=[], success_count=0, pending_count=0, failure_count=1)
    )
    with pytest.raises(QBTError):
        client.add_torrent("http://dead-link.example/x.torrent", category="movies")


@pytest.mark.parametrize("refusal", [qbittorrentapi.Conflict409Error, qbittorrentapi.HTTP400Error])
def test_an_add_refused_over_http_is_a_qbt_error_so_the_next_candidate_is_tried(refusal):
    """WebAPI 2.14+ answers a failed add with a 409 the client library
    raises, which used to end the whole request on its first candidate."""

    def _refuse(self, **kwargs):
        raise refusal("nope")

    client = object.__new__(QBTClient)
    client._client = type("FakeUnderlyingClient", (), {"torrents_add": _refuse})()
    with pytest.raises(QBTError):
        client.add_torrent("magnet:?xt=urn:btih:AAAA", category="tv")


# -- results that link to a page: only the plugin that found them can turn
#    that page into a torrent (`downloader`, WebAPI 2.13.1+) --

_PAGE = "https://www.limetorrents.lol/Some-Show-torrent-1.html"


class _SearchingClient:
    """The parts of qbittorrentapi.Client a search and an add touch."""

    def __init__(self, rows, api_version="2.15.1"):
        self._rows, self._api_version = rows, api_version
        self.adds = []
        self.search = self

    def start(self, **kwargs):
        return self

    def status(self):
        return [{"status": "Stopped"}]

    def results(self):
        return {"results": self._rows}

    def delete(self):
        pass

    def app_web_api_version(self):
        return self._api_version

    def torrents_add(self, urls=None, category=None, downloader=None):
        self.adds.append((urls, category, downloader))
        return FakeMetadata(added_torrent_ids=[], success_count=0, pending_count=1, failure_count=0)


class _OldLibraryClient(_SearchingClient):
    def torrents_add(self, urls=None, category=None):
        raise AssertionError("not reached")


def _searching(underlying):
    client = object.__new__(QBTClient)
    client._client = underlying
    return client


def test_search_names_the_plugin_that_can_download_a_page_link():
    rows = [
        {"engineName": "limetorrents", "fileUrl": _PAGE, "descrLink": _PAGE},
        {"engineName": "piratebay", "fileUrl": "magnet:?xt=urn:btih:AAAA", "descrLink": "https://tpb.example/1"},
        {"engineName": "torlock", "fileUrl": "https://torlock.com/tor/1.torrent", "descrLink": "https://torlock.com/1"},
    ]
    found = _searching(_SearchingClient(rows)).search("some show")
    assert [r.get("_downloader") for r in found] == ["limetorrents", None, None]


@pytest.mark.parametrize("underlying", [_SearchingClient, _OldLibraryClient])
def test_search_leaves_page_links_alone_when_they_cant_be_downloaded(underlying):
    """An older qBittorrent would fetch the page as if it were a torrent, and
    an older client library can't ask for anything else."""
    version = "2.11.2" if underlying is _SearchingClient else "2.15.1"
    rows = [{"engineName": "limetorrents", "fileUrl": _PAGE, "descrLink": _PAGE}]
    assert "_downloader" not in _searching(underlying(rows, version)).search("some show")[0]


def test_add_torrent_hands_a_page_link_to_its_plugin():
    underlying = _SearchingClient([])
    _searching(underlying).add_torrent(_PAGE, category="tv", downloader="limetorrents")
    assert underlying.adds == [(_PAGE, "tv", "limetorrents")]


def test_the_installed_client_library_can_send_a_downloader():
    """requirements.txt promises this; without it page links are dropped."""
    client = object.__new__(QBTClient)
    client._client = qbittorrentapi.Client(host="nowhere.invalid")
    client._client.app_web_api_version = lambda: "2.15.1"
    assert client._can_download_through_plugins() is True


# -- torrent_files() — Stage 11's library/filing.py reads this to pick the
#    real episode file out of a completed torrent --


def test_torrent_files_converts_each_entry_to_a_plain_dict():
    class FakeFile(dict):
        """qbittorrentapi's TorrentFile is dict-like but has its own type;
        `dict(f)` in qbt.py must work against anything shaped like it."""

    client = object.__new__(QBTClient)
    fake_files = [FakeFile(name="Show.S01E01.mkv", size=8_000_000_000), FakeFile(name="Show.S01E01.nfo", size=1000)]
    client._client = type(
        "FakeUnderlyingClient",
        (),
        {"torrents_files": lambda self, torrent_hash=None, **kw: fake_files, "torrents_info": lambda self, **kw: []},
    )()

    result = client.torrent_files("abc123")

    assert result == [{"name": "Show.S01E01.mkv", "size": 8_000_000_000}, {"name": "Show.S01E01.nfo", "size": 1000}]
    assert all(type(r) is dict for r in result)


def test_search_leaves_colons_out():
    asked = []

    class Listening(_SearchingClient):
        def start(self, **kwargs):
            asked.append(kwargs["pattern"])
            return self

    client = _searching(Listening([]))
    client.search("ted: the animated series S01E01")
    client.search("Re:ZERO S01E01")
    assert asked == ["ted the animated series S01E01", "Re ZERO S01E01"]


# -- tracker_seeds() — what the trackers say, as opposed to the search result --


def _client_with_trackers(trackers):
    client = object.__new__(QBTClient)
    client._client = type("FakeUnderlyingClient", (), {
        "torrents_trackers": lambda self, torrent_hash: trackers, "torrents_info": lambda self, **kw: [],
    })()
    return client


def _tracker(num_seeds, status=2, url="udp://tracker.example:1337/announce"):
    return {"url": url, "status": status, "num_seeds": num_seeds}


@pytest.mark.parametrize(
    "trackers, expected",
    [
        ([_tracker(0), _tracker(0)], 0),
        ([_tracker(0), _tracker(12), _tracker(3)], 12),
        ([_tracker(0), _tracker(9, status=4)], 0),  # not working: its number is stale
        ([_tracker(0, status=1), _tracker(0, status=3), _tracker(0, status=4)], None),  # none has answered
        ([_tracker(-1)], None),  # answered without saying
        ([_tracker(0, url="** [DHT] **"), _tracker(0, url="** [PeX] **")], None),  # not trackers
        ([], None),
    ],
)
def test_tracker_seeds_only_believes_a_tracker_that_answered(trackers, expected):
    assert _client_with_trackers(trackers).tracker_seeds("abc") == expected


def test_tracker_seeds_of_a_torrent_that_has_gone_is_unknown():
    def _gone(self, torrent_hash):
        raise qbittorrentapi.NotFound404Error("gone")

    client = object.__new__(QBTClient)
    client._client = type("FakeUnderlyingClient", (), {"torrents_trackers": _gone, "torrents_info": lambda self, **kw: []})()
    assert client.tracker_seeds("abc") is None


# -- hybrid torrents: added by their v1 hash, then filed by qBittorrent under
#    the v2 one as soon as it knows it. Deck the Halls' real hashes. --

_V1 = "996ba98cebe1cd93bbe359a16e46fabc64c1d9ac"
_V2 = "f880289f5ecd5f95604886c71b9ff99a725795ac99d72b1219b5d5d85c939f14"
_PLAIN = "50ab088033f4e700bc03509175a8a73f0c6b7796"


class FakeTorrentList:
    """qBittorrent's torrent list, answering only to the ID in use, as the
    real one does."""

    def __init__(self):
        self.torrents = [
            {"hash": _V1, "infohash_v1": _V1, "infohash_v2": "", "name": "Deck the Halls"},
            {"hash": _PLAIN, "infohash_v1": _PLAIN, "infohash_v2": "", "name": "The Holdovers"},
        ]
        self.asked: list[tuple[str, str]] = []

    def metadata_arrives(self):
        self.torrents[0].update(hash=_V2[:40], infohash_v2=_V2)

    def torrents_info(self, torrent_hashes=None):
        wanted = [torrent_hashes] if isinstance(torrent_hashes, str) else torrent_hashes
        return [t for t in self.torrents if wanted is None or t["hash"] in wanted]

    def torrents_files(self, torrent_hash):
        self.asked.append(("files", torrent_hash))
        return []

    def torrents_trackers(self, torrent_hash):
        self.asked.append(("trackers", torrent_hash))
        return []

    def torrents_delete(self, delete_files, torrent_hashes):
        self.asked.append(("delete", torrent_hashes))


@pytest.fixture
def hybrid():
    client = object.__new__(QBTClient)
    client._client = FakeTorrentList()
    return client


def test_a_hybrid_torrent_keeps_its_hash_when_qbittorrent_renames_it(hybrid):
    before = hybrid.existing_torrent_hashes()
    hybrid._client.metadata_arrives()

    # Unchanged, so an add running at that moment can't take it for its own.
    assert hybrid.existing_torrent_hashes() == before == {_V1, _PLAIN}
    assert hybrid.torrent_info(_V1)["name"] == "Deck the Halls"
    assert {t["hash"] for t in hybrid.list_torrents()} == {_V1, _PLAIN}
    found = hybrid.torrents_info_many([_V1, _PLAIN, "0" * 40])
    assert {h: t["name"] for h, t in found.items()} == {_V1: "Deck the Halls", _PLAIN: "The Holdovers"}


def test_a_hybrid_torrent_recorded_under_its_v2_id_is_still_found(hybrid):
    """What a request made before this was fixed may have on record."""
    hybrid._client.metadata_arrives()
    assert hybrid.torrent_info(_V2[:40])["hash"] == _V1
    assert list(hybrid.torrents_info_many([_V2[:40]])) == [_V2[:40]]


def test_everything_asked_of_a_hybrid_torrent_uses_the_id_in_use(hybrid):
    hybrid._client.metadata_arrives()
    hybrid.torrent_files(_V1)
    hybrid.tracker_seeds(_V1)
    hybrid.delete_torrent(_V1)
    assert hybrid._client.asked == [("files", _V2[:40]), ("trackers", _V2[:40]), ("delete", _V2[:40])]


def test_a_torrent_that_has_really_gone_is_still_gone(hybrid):
    assert hybrid.torrent_info("0" * 40) is None
    assert hybrid.torrents_info_many(["0" * 40]) == {}


def test_a_plain_torrent_takes_one_call_to_look_up(hybrid):
    calls = []
    real = hybrid._client.torrents_info
    hybrid._client.torrents_info = lambda **kw: calls.append(kw) or real(**kw)
    hybrid.torrents_info_many([_PLAIN])
    assert len(calls) == 1
