"""Invalid magnet links are the client's error: 400, not an unhandled 500."""

import pytest
from fastapi import HTTPException

from app.app import magnet_download, magnet_info


@pytest.mark.parametrize("magnet_link", [None, "", "undefined", "magnet%3A%3Fxt%3Durn%3Abtih%3Aabc"])
def test_invalid_magnet_is_a_400(magnet_link):
    with pytest.raises(HTTPException) as info:
        magnet_info(magnet_link)
    assert info.value.status_code == 400

    with pytest.raises(HTTPException) as download:
        magnet_download(magnet_link, "a.mp4")
    assert download.value.status_code == 400
