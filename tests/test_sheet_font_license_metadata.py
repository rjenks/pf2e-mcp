"""The vendored Noto subsets carry their own OFL licence metadata.

pyftsubset's default ``--name-IDs=0,1,2,3,4,5,6`` drops name IDs 13 (licence
description) and 14 (licence URL), which leaves the WOFF2 blobs without the
licence notice they are redistributed under. ``sheet_assets.py`` regenerates
them with ``--name-IDs+=13,14``; this guards against a future regeneration
dropping them again.
"""

from __future__ import annotations

import base64
import io

import pytest
from fontTools.ttLib import TTFont

from pf2e_mcp.server.sheet_assets import FACES

PLATFORM = (3, 1, 0x409)  # Windows, Unicode BMP, en-US -- what the subsets use


@pytest.mark.parametrize("face", sorted(FACES))
def test_subset_carries_ofl_license_metadata(face):
    family, _style, b64 = FACES[face]
    font = TTFont(io.BytesIO(base64.b64decode(b64)))
    name = font["name"]

    # Copyright notice (name ID 0) is still the upstream Noto statement.
    copyright_notice = name.getName(0, *PLATFORM)
    assert copyright_notice is not None
    assert "The Noto Project Authors" in copyright_notice.toUnicode()

    # Name ID 13: the licence notice, naming the OFL version and the FAQ URL.
    licence = name.getName(13, *PLATFORM)
    assert licence is not None, f"{family} subset lost name ID 13 (licence notice)"
    licence_text = licence.toUnicode()
    assert "SIL Open Font License, Version 1.1" in licence_text
    assert "https://openfontlicense.org" in licence_text

    # Name ID 14: the licence URL itself, matching name ID 13.
    licence_url = name.getName(14, *PLATFORM)
    assert licence_url is not None, f"{family} subset lost name ID 14 (licence URL)"
    assert licence_url.toUnicode() == "https://openfontlicense.org"
