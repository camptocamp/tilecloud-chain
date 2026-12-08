# Copyright (c) 2026 by Camptocamp
import urllib.parse
from datetime import UTC, datetime
from io import StringIO
from pathlib import Path
from types import SimpleNamespace
from typing import IO, Any, cast
from unittest.mock import AsyncMock, Mock

import jinja2
import pyproj
import pytest
from c2casgiutils.config import GitHubAccessType
from tilecloud import Tile, TileCoord

from tilecloud_chain import DatedConfig, Run, TileGeneration
from tilecloud_chain.views import admin


@pytest.mark.asyncio
async def test_run_returns_exception_message_when_output_is_empty() -> None:
    async def main(_args: list[str], _out: IO[str]) -> None:
        raise ValueError("Invalid grid 'unknown_grid'")

    result: dict[str, Any] = {}
    await admin._run(["generate-tiles", "--grid=unknown_grid"], main, result)

    assert result["error"] is True
    assert result["out"] == "Error while running the command: Invalid grid &#x27;unknown_grid&#x27;"


@pytest.mark.asyncio
async def test_run_keeps_command_output_on_error() -> None:
    async def main(_args: list[str], out: IO[str]) -> None:
        out.write("A detailed error message from command output")
        raise RuntimeError("should not replace output")

    result: dict[str, Any] = {}
    await admin._run(["generate-tiles"], main, result)

    assert result["error"] is True
    assert result["out"] == "A detailed error message from command output"


@pytest.mark.asyncio
async def test_run_escapes_fallback_exception_message() -> None:
    async def main(_args: list[str], _out: IO[str]) -> None:
        raise ValueError("<script>alert('xss')</script>")

    result: dict[str, Any] = {}
    await admin._run(["generate-tiles"], main, result)

    assert result["error"] is True
    assert "<script>" not in result["out"]
    assert "&lt;script&gt;" in result["out"]


@pytest.mark.asyncio
async def test_run_truncates_fallback_exception_message(monkeypatch: pytest.MonkeyPatch) -> None:
    async def main(_args: list[str], _out: IO[str]) -> None:
        raise ValueError("x" * 200)

    monkeypatch.setattr(admin.settings, "max_output_length", 40)

    result: dict[str, Any] = {}
    await admin._run(["generate-tiles"], main, result)

    assert result["error"] is True
    assert result["out"].endswith("\n...")
    assert len(result["out"]) <= 41


@pytest.mark.asyncio
async def test_run_keeps_command_output_on_system_exit() -> None:
    async def main(_args: list[str], out: IO[str]) -> None:
        out.write("Error: image is not uniform.")
        raise SystemExit(1)

    result: dict[str, Any] = {}
    await admin._run(["generate-tiles"], main, result)

    assert result["error"] is True
    assert result["out"] == "Error: image is not uniform."


@pytest.mark.asyncio
async def test_run_system_exit_zero_is_not_an_error() -> None:
    async def main(_args: list[str], out: IO[str]) -> None:
        out.write("Tile bounds: [1,2,3,4]")
        raise SystemExit

    result: dict[str, Any] = {}
    await admin._run(["generate-tiles"], main, result)

    assert result["error"] is False
    assert result["out"] == "Tile bounds: [1,2,3,4]"


@pytest.mark.asyncio
async def test_run_system_exit_without_output_uses_fallback() -> None:
    async def main(_args: list[str], _out: IO[str]) -> None:
        raise SystemExit(1)

    result: dict[str, Any] = {}
    await admin._run(["generate-tiles"], main, result)

    assert result["error"] is True
    assert result["out"] == "Error while running the command: exit code 1"


class _DummyGeneration:
    def __init__(self, role: str) -> None:
        self.queue_store = None
        self.options = SimpleNamespace(debug=False, role=role)
        self.maxconsecutive_errors = False

    async def get_main_config(self) -> Any:
        return SimpleNamespace(config={"generation": {}})


@pytest.mark.asyncio
async def test_run_reports_dropped_tile_in_hash_mode() -> None:
    async def drop(tile: Tile) -> Tile | None:
        return None

    out = StringIO()
    run = Run(cast("TileGeneration", _DummyGeneration("hash")), [drop], out=out)
    run.max_consecutive_errors = None

    tile = Tile(TileCoord(10, 0, 0), metadata={"layer": "ortho_mex", "host": "localhost"})
    assert await run(tile) is None

    assert run.error == 1
    assert (
        "Error: the tile 10/0/0 has been dropped (no data returned by the source), "
        "impossible to compute the hash." in out.getvalue()
    )


@pytest.mark.asyncio
async def test_run_dropped_tile_is_silent_outside_hash_mode() -> None:
    async def drop(tile: Tile) -> Tile | None:
        return None

    out = StringIO()
    run = Run(cast("TileGeneration", _DummyGeneration("local")), [drop], out=out)
    run.max_consecutive_errors = None

    tile = Tile(TileCoord(10, 0, 0), metadata={"layer": "ortho_mex", "host": "localhost"})
    assert await run(tile) is None

    assert run.error == 0
    assert out.getvalue() == ""


@pytest.mark.asyncio
async def test_validate_config_file_warns_about_reserved_wms_params(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "tilecloud_chain.views.admin.jsonschema_validator.validate",
        Mock(return_value=([], None)),
    )
    config = DatedConfig(
        config={
            "layers": {
                "test_layer": {
                    "type": "wms",
                    "url": "http://example.com/wms",
                    "params": {
                        "SRS": "EPSG:2056",
                        "BBOX": "0,0,1,1",
                        "CUSTOM": "valid_param",
                    },
                },
                "good_layer": {
                    "type": "wms",
                    "url": "http://example.com/wms",
                    "params": {
                        "CUSTOM": "valid_param",
                    },
                },
            },
        },
        mtime=0.0,
        file=Mock(),
    )

    structure_errors, deprecation_warnings = await admin._validate_config_file(config)

    assert structure_errors == []
    assert len(deprecation_warnings) == 2
    assert "test_layer" in deprecation_warnings[0]
    assert "SRS" in deprecation_warnings[0]
    assert "BBOX" in deprecation_warnings[1]


@pytest.mark.asyncio
async def test_validate_config_file_skips_non_wms_layers(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "tilecloud_chain.views.admin.jsonschema_validator.validate",
        Mock(return_value=([], None)),
    )
    config = DatedConfig(
        config={
            "layers": {
                "mapnik_layer": {
                    "type": "mapnik",
                    "params": {"SRS": "EPSG:2056"},
                },
            },
        },
        mtime=0.0,
        file=Mock(),
    )

    structure_errors, deprecation_warnings = await admin._validate_config_file(config)

    assert structure_errors == []
    assert deprecation_warnings == []


def _patch_access(
    monkeypatch: pytest.MonkeyPatch,
    *,
    username: str | None = None,
    admin_access: bool = False,
    check_results: list[bool] | None = None,
) -> AsyncMock:
    monkeypatch.setattr(
        admin.c2c_config,
        "settings",
        SimpleNamespace(auth=SimpleNamespace(test=SimpleNamespace(username=username))),
    )
    monkeypatch.setattr(admin.auth, "check_admin_access", AsyncMock(return_value=admin_access))
    check_mock = AsyncMock(side_effect=check_results or [])
    monkeypatch.setattr(admin.auth, "check_access_config", check_mock)
    return check_mock


@pytest.mark.asyncio
async def test_access_level_test_user(monkeypatch: pytest.MonkeyPatch) -> None:
    check = _patch_access(monkeypatch, username="tester")
    config = DatedConfig(config={}, mtime=0.0, file=Mock())

    assert await admin._get_access_level(config, Mock()) is admin.AccessLevel.READ_WRITE
    check.assert_not_awaited()


@pytest.mark.asyncio
async def test_access_level_admin(monkeypatch: pytest.MonkeyPatch) -> None:
    check = _patch_access(monkeypatch, admin_access=True)
    config = DatedConfig(config={}, mtime=0.0, file=Mock())

    assert await admin._get_access_level(config, Mock()) is admin.AccessLevel.READ_WRITE
    check.assert_not_awaited()


@pytest.mark.asyncio
async def test_access_level_read_write(monkeypatch: pytest.MonkeyPatch) -> None:
    check = _patch_access(monkeypatch, check_results=[True])
    config = DatedConfig(
        config={"authentication": {"github_repository": "org/repo", "github_access_type": "push"}},
        mtime=0.0,
        file=Mock(),
    )

    assert await admin._get_access_level(config, Mock()) is admin.AccessLevel.READ_WRITE
    assert check.await_count == 1
    auth_config = check.await_args_list[0].args[1]
    assert auth_config.github_repository == "org/repo"
    assert auth_config.github_access_type_read_write is GitHubAccessType.PUSH
    assert auth_config.github_access_type_read_only is None


@pytest.mark.asyncio
async def test_access_level_read_only_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    check = _patch_access(monkeypatch, check_results=[False, True])
    config = DatedConfig(
        config={"authentication": {"github_repository": "org/repo", "github_access_type": "push"}},
        mtime=0.0,
        file=Mock(),
    )

    assert await admin._get_access_level(config, Mock()) is admin.AccessLevel.READ_ONLY
    assert check.await_count == 2
    read_only_config = check.await_args_list[1].args[1]
    assert read_only_config.github_access_type_read_only is GitHubAccessType.PULL
    assert read_only_config.github_access_type_read_write is None


@pytest.mark.asyncio
async def test_access_level_no_access(monkeypatch: pytest.MonkeyPatch) -> None:
    check = _patch_access(monkeypatch, check_results=[False, False])
    config = DatedConfig(
        config={"authentication": {"github_repository": "org/repo", "github_access_type": "push"}},
        mtime=0.0,
        file=Mock(),
    )

    assert await admin._get_access_level(config, Mock()) is admin.AccessLevel.NO_ACCESS
    assert check.await_count == 2


def test_get_proj4js_def_preserves_datum_shift() -> None:
    """The known SRS must keep the datum shift parameters lost by pyproj.CRS.to_proj4()."""
    def_2056 = admin._get_proj4js_def("EPSG:2056")
    assert "+proj=somerc" in def_2056
    assert "+x_0=2600000" in def_2056
    assert "+towgs84=674.374,15.056,405.346,0,0,0,0" in def_2056

    def_21781 = admin._get_proj4js_def("EPSG:21781")
    assert "+proj=somerc" in def_21781
    assert "+x_0=600000" in def_21781
    assert "+towgs84=674.374,15.056,405.346,0,0,0,0" in def_21781

    def_3857 = admin._get_proj4js_def("EPSG:3857")
    assert "+proj=merc" in def_3857
    assert "+nadgrids=@null" in def_3857


def test_get_proj4js_def_fallbacks_to_pyproj_for_other_srs() -> None:
    def_4326 = admin._get_proj4js_def("EPSG:4326")
    assert "+proj=longlat" in def_4326


def test_get_proj4js_def_transform_matches_official_pipeline() -> None:
    """The transformations done in the browser with the emitted definition must match the server side ones."""
    transformer_def = pyproj.Transformer.from_crs(
        pyproj.CRS.from_proj4(admin._get_proj4js_def("EPSG:2056")),
        "EPSG:3857",
        always_xy=True,
    )
    transformer_ref = pyproj.Transformer.from_crs("EPSG:2056", "EPSG:3857", always_xy=True)
    for point in ((2600000.0, 1200000.0), (2562540.0, 1205340.0), (2500000.0, 1150000.0)):
        x_def, y_def = transformer_def.transform(*point)
        x_ref, y_ref = transformer_ref.transform(*point)
        assert abs(x_def - x_ref) < 1.0
        assert abs(y_def - y_ref) < 1.0


def test_admin_index_displays_job_duration() -> None:
    """The admin index page renders the total duration of finished jobs."""
    env = jinja2.Environment(
        loader=jinja2.FileSystemLoader(str(Path(admin.__file__).parent.parent / "templates")),
        autoescape=True,
    )
    env.globals["url_for"] = lambda *_args, **_kwargs: "/tiles/admin/"
    job = SimpleNamespace(
        id=1,
        name="Test job",
        command="generate-tiles --layer=point",
        status="done",
        message=None,
        created_at=datetime(2026, 1, 1, tzinfo=UTC),
    )
    html = env.get_template("admin_index.html").render(
        nonce="nonce",
        admin_path="/tiles/admin",
        has_access=True,
        read_only=False,
        auth_info=SimpleNamespace(
            is_logged_in=True,
            user=SimpleNamespace(display_name="Test", url="http://localhost/test"),
        ),
        auth_type=admin.auth.AuthenticationType.TEST,
        AuthenticationType=admin.auth.AuthenticationType,
        secret=None,
        current_url="http://localhost/tiles/admin/",
        commands=[],
        status=None,
        jobs_status=[(job, [], [], None, "1 minute")],
        footer=None,
        footer_classes="",
        urlencode=urllib.parse.urlencode,
        structure_errors=[],
        deprecation_warnings=[],
        request=None,
    )
    assert "Total duration: <strong>1 minute</strong>" in html


def test_admin_index_without_duration_for_started_jobs() -> None:
    """The admin index page renders no total duration for jobs still running."""
    env = jinja2.Environment(
        loader=jinja2.FileSystemLoader(str(Path(admin.__file__).parent.parent / "templates")),
        autoescape=True,
    )
    env.globals["url_for"] = lambda *_args, **_kwargs: "/tiles/admin/"
    job = SimpleNamespace(
        id=2,
        name="Running job",
        command="generate-tiles --layer=point",
        status="started",
        message=None,
        created_at=datetime(2026, 1, 1, tzinfo=UTC),
    )
    html = env.get_template("admin_index.html").render(
        nonce="nonce",
        admin_path="/tiles/admin",
        has_access=True,
        read_only=True,
        auth_info=SimpleNamespace(
            is_logged_in=True,
            user=SimpleNamespace(display_name="Test", url="http://localhost/test"),
        ),
        auth_type=admin.auth.AuthenticationType.TEST,
        AuthenticationType=admin.auth.AuthenticationType,
        secret=None,
        current_url="http://localhost/tiles/admin/",
        commands=[],
        status=None,
        jobs_status=[(job, [], [], "45 seconds", None)],
        footer=None,
        footer_classes="",
        urlencode=urllib.parse.urlencode,
        structure_errors=[],
        deprecation_warnings=[],
        request=None,
    )
    assert "Total duration" not in html
    assert "Estimated remaining time: <strong>45 seconds</strong>" in html
