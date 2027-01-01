"""TorBox reports "files": null until it has fetched a torrent's metadata."""

import pytest
from http_cache import torbox


@pytest.fixture(autouse=True)
def pending_torrent(monkeypatch):
    monkeypatch.setattr(torbox, "TB_TOKEN", "token")
    monkeypatch.setattr(torbox, "_add_magnet", lambda magnet_hash: 1)
    monkeypatch.setattr(torbox, "_get_torrent_info", lambda torrent_id: {"id": 1, "files": None})


def test_filelist_is_a_miss_not_an_error():
    assert torbox.get_filelist("abc") is None


def test_url_is_a_miss_without_logging_a_traceback(monkeypatch):
    def fail():
        raise AssertionError("logged a traceback")

    monkeypatch.setattr(torbox.log, "write_log", fail)
    assert torbox.get_cached_url("abc", "a.mp4") is None


def test_null_data_is_an_empty_info(monkeypatch):
    monkeypatch.undo()
    monkeypatch.setattr(torbox, "_get", lambda path, params: {"success": True, "data": None})
    assert torbox._get_torrent_info(1) == {}
