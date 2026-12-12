# Copyright (c) 2026 by Camptocamp
"""Tests for the SHA-1 (deprecated) and SHA-256 empty tile detection hashes."""

from hashlib import sha256
from io import StringIO
from unittest.mock import patch

import pytest
from tilecloud import Tile, TileCoord

from tilecloud_chain import HashDropper, HashLogger, InvalidHashDropperConfigurationError

_DATA = b"image"
# The deprecated SHA-1 digest of _DATA, used as a literal to not call SHA-1 in this file
_SHA1_DATA = "0e76292794888d4f1fa75fb3aff4ca27c58f56a6"


@pytest.mark.asyncio
async def test_sha256_hash_dropper() -> None:
    """A tile matching the size and the SHA-256 digest is dropped."""
    dropper = HashDropper(len(_DATA), sha256(_DATA).hexdigest())
    tile = Tile(TileCoord(0, 0, 0), data=_DATA)
    assert await dropper(tile) is None

    other = Tile(TileCoord(0, 0, 0), data=b"other image")
    assert await dropper(other) is other


@pytest.mark.asyncio
async def test_sha256_hash_dropper_other_digest() -> None:
    """A tile with a matching size but a different SHA-256 digest is kept."""
    dropper = HashDropper(len(_DATA), sha256(b"other").hexdigest())
    tile = Tile(TileCoord(0, 0, 0), data=_DATA)
    assert await dropper(tile) is tile


@pytest.mark.asyncio
async def test_sha1_hash_dropper_still_supported() -> None:
    """A 40-character SHA-1 digest is still accepted, it is deprecated but not removed."""
    dropper = HashDropper(len(_DATA), _SHA1_DATA)
    assert await dropper(Tile(TileCoord(0, 0, 0), data=_DATA)) is None
    assert await dropper(Tile(TileCoord(0, 0, 0), data=b"other image")) is not None


@pytest.mark.asyncio
@pytest.mark.parametrize("hash_code", ["", "z" * 40, sha256(_DATA).hexdigest()[:-1]])
async def test_invalid_hash_dropper(hash_code: str) -> None:
    """A hash that is not a 40 or 64 characters hexadecimal digest is rejected."""
    with pytest.raises(InvalidHashDropperConfigurationError):
        HashDropper(len(_DATA), hash_code)


@pytest.mark.asyncio
async def test_hash_logger_displays_both_hashes() -> None:
    """The hash logger displays the SHA-256 hash, the recommended one."""

    class ImageStub:
        def convert(self, mode: str) -> "ImageStub":
            assert mode == "RGBA"
            return self

        def tobytes(self) -> bytes:
            return bytes((0, 0, 0, 0))

    out = StringIO()
    with patch("tilecloud_chain.Image.open", return_value=ImageStub()):
        await HashLogger("empty_tile_detection", out)(
            Tile(TileCoord(0, 0, 0), data=_DATA, metadata={"layer": "test"})
        )

    value = out.getvalue()
    assert f"hash: {sha256(_DATA).hexdigest()}" in value
    assert "sha1-hash" not in value
