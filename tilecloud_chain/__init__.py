# Copyright (c) 2026 by Camptocamp
"""TileCloud Chain."""

import asyncio
import contextvars
import datetime as dt
import json
import logging
import logging.config
import math
import os
import pkgutil
import re
import shlex
import sqlite3
import sys
import tempfile
import time
from argparse import ArgumentParser, Namespace
from collections.abc import (
    AsyncGenerator,
    AsyncIterator,
    Awaitable,
    Callable,
    Iterable,
    Iterator,
)
from contextlib import asynccontextmanager
from dataclasses import dataclass
from fractions import Fraction
from hashlib import sha1, sha256
from io import BytesIO
from itertools import product
from math import ceil, sqrt
from typing import IO, TYPE_CHECKING, Any, Literal, NamedTuple, TextIO, TypedDict, cast

import anyio
import boto3
import c2casgiutils
import c2cwsgiutils.pyramid_logging
import c2cwsgiutils.setup_process
import jsonschema_validator
import psycopg2
import pyproj
import shapely.ops
from anyio import Path
from azure.identity import DefaultAzureCredential
from azure.storage.blob.aio import BlobServiceClient, ContainerClient
from c2cwsgiutils import sentry
from PIL import Image
from prometheus_client import Counter, Summary
from ruamel.yaml import YAML
from ruamel.yaml.error import YAMLError
from shapely.geometry import GeometryCollection, box, shape
from shapely.geometry.base import BaseGeometry
from shapely.geometry.polygon import Polygon
from shapely.ops import unary_union
from shapely.wkb import loads as loads_wkb
from tilecloud import BoundingPyramid, Tile, TileCoord, TileGrid
from tilecloud.filter.error import LogErrors
from tilecloud.filter.logger import Logger
from tilecloud.grid.free import FreeTileGrid
from tilecloud.layout.wmts import WMTSTileLayout
from tilecloud.store.mbtiles import MBTilesTileStore
from tilecloud.store.metatile import MetaTileSplitterTileStore
from tilecloud.store.redis import RedisTileStore
from tilecloud.store.s3 import S3TileStore
from tilecloud.store.sqs import SQSTileStore, _maybe_stop

from tilecloud_chain import configuration
from tilecloud_chain.error import ErrorContext, TileGenerationError, format_error
from tilecloud_chain.filter.error import MaximumConsecutiveErrors, TooManyError
from tilecloud_chain.multitilestore import MultiTileStore
from tilecloud_chain.settings import settings
from tilecloud_chain.store import (
    AsyncTileStore,
    CallWrapper,
    NoneTileStore,
    TileStoreWrapper,
)
from tilecloud_chain.store.azure_storage_blob import AzureStorageBlobTileStore
from tilecloud_chain.store.filesystem import FilesystemTileStore
from tilecloud_chain.timedtilestore import TimedTileStoreWrapper

if TYPE_CHECKING:
    import botocore.client

_LOGGER = logging.getLogger(__name__)


_ERROR_COUNTER = Counter("tilecloud_chain_error_counter", "Number of errors", ["layer", "host"])
_GEOMS_GET_SUMMARY = Summary("tilecloud_chain_geoms_get", "Geoms filter get", ["layer", "host"])


_HOST_CONTEXT: contextvars.ContextVar[str | None] = contextvars.ContextVar("host")
_LAYER_CONTEXT: contextvars.ContextVar[str | None] = contextvars.ContextVar("layer")
_META_TILE_COORD_CONTEXT: contextvars.ContextVar[str | None] = contextvars.ContextVar("meta_tilecoord")

_ALLOWED_COMMANDS = settings.allowed_process_commands

WMS_RESERVED_PARAMS: set[str] = {
    "LAYERS",
    "FORMAT",
    "TRANSPARENT",
    "SERVICE",
    "REQUEST",
    "SRS",
    "CRS",
    "BBOX",
    "WIDTH",
    "HEIGHT",
}


def formatted_metadata(tile: Tile) -> str:
    """Get human readable string of the metadata."""
    metadata = dict(tile.metadata)
    if "tiles" in metadata:
        metadata["tiles"] = metadata["tiles"].keys()  # type: ignore[attr-defined]
    return " ".join([f"{k}={metadata[k]}" for k in sorted(metadata.keys())])


Tile.formated_metadata = property(formatted_metadata)  # type: ignore[method-assign,assignment]


def add_common_options(
    parser: ArgumentParser,
    tile_pyramid: bool = True,
    no_geom: bool = True,
    near: bool = True,
    time: bool = True,  # pylint: disable=redefined-outer-name
    dimensions: bool = False,
    cache: bool = True,
    default_config_file: bool = False,
    grid: bool = False,
) -> None:
    """Get the options used by some commands."""
    c2cwsgiutils.setup_process.fill_arguments(parser)
    parser.add_argument(
        "-c",
        "--config",
        type=Path,
        default=(
            str(settings.config_file or Path("tilegeneration/config.yaml")) if default_config_file else None
        ),
        help="path to the configuration file",
        metavar="FILE",
    )
    parser.add_argument(
        "--host",
        help="the host name used in JSON logs and in the Prometheus stats",
        default="localhost",
    )
    parser.add_argument(
        "--ignore-error",
        action="store_true",
        help="continue if there is an error in the configuration",
    )
    parser.add_argument("-l", "--layer", metavar="NAME", help="the layer to generate")
    if tile_pyramid or grid:
        parser.add_argument(
            "-g",
            "--grid",
            help="the grid to use, if not specified, the default grid for the layer in the config file is used",
        )
    if tile_pyramid:
        parser.add_argument(
            "-b",
            "--bbox",
            nargs=4,
            type=float,
            metavar=("MINX", "MINY", "MAXX", "MAXY"),
            help="restrict to specified bounding box",
        )
        parser.add_argument(
            "-z",
            "--zoom",
            help="restrict to specified zoom level, or a zooms range (2-5), or a zooms list (2,4,5)",
        )
        parser.add_argument(
            "-t",
            "--test",
            type=int,
            help="test with generating N tiles, and add log messages",
            metavar="N",
        )
        if near:
            parser.add_argument(
                "--near",
                type=float,
                nargs=2,
                metavar=("X", "Y"),
                help="This option is a good replacement of --bbox, to used with "
                "--time or --test and --zoom, implies --no-geom. "
                "It automatically measure a bbox around the X Y position that corresponds to the metatiles.",
            )
        if time:
            parser.add_argument(
                "--time",
                "--measure-generation-time",
                dest="time",
                metavar="N",
                type=int,
                help="Measure the generation time by creating N tiles to warm-up, "
                "N tile to do the measure and N tiles to slow-down",
            )
    if no_geom:
        parser.add_argument(
            "--no-geom",
            default=True,
            action="store_false",
            dest="geom",
            help="Don't the geometry available in the SQL",
        )
    if dimensions:
        parser.add_argument(
            "--dimensions",
            nargs="+",
            metavar="DIMENSION=VALUE",
            default=[],
            help="overwrite the dimensions values specified in the config file",
        )
    if cache:
        parser.add_argument("--cache", dest="cache", metavar="NAME", help="The cache name to use")
    parser.add_argument("-q", "--quiet", default=False, action="store_true", help="Display only errors.")
    parser.add_argument(
        "-v",
        "--verbose",
        default=False,
        action="store_true",
        help="Display info message.",
    )
    parser.add_argument(
        "-d",
        "--debug",
        default=False,
        action="store_true",
        help="Display debug message, and stop on first error.",
    )


def get_tile_matrix_identifier(
    grid: configuration.Grid,
    resolution: float | None = None,
    zoom: int | None = None,
) -> str:
    """Get an identifier for a tile matrix."""
    if grid is None or grid.get("matrix_identifier", configuration.MATRIX_IDENTIFIER_DEFAULT) == "zoom":
        return str(zoom)
    assert zoom is not None
    if resolution is None:
        resolution = grid["resolutions"][zoom]
    if int(resolution) == resolution:
        return str(int(resolution))
    return str(resolution).replace(".", "_")


class Run:
    """
    Run the tile generation.

    Add some logs.
    Manage the max_consecutive_errors.
    """

    _re_rm_xml_tag = re.compile("<[^>]*>")
    max_consecutive_errors: MaximumConsecutiveErrors | None

    def __init__(
        self,
        gene: "TileGeneration",
        functions: list[Callable[[Tile], Awaitable[Tile | None]]],
        out: IO[str] | None = None,
    ) -> None:
        self.gene = gene
        self.functions = functions
        self.out = out
        self.safe = gene.options is None or not gene.options.debug
        self.error = 0
        self.error_lock = asyncio.Lock()
        self.error_logger = LogErrors(
            _LOGGER,
            logging.ERROR,
            "Error in tile: %(tilecoord)s, %(formated_metadata)s, %(error)r",
        )

    async def init(self) -> None:
        """Initialize the Run."""
        daemon = self.gene.options is not None and getattr(self.gene.options, "daemon", False)
        self.max_consecutive_errors = (
            MaximumConsecutiveErrors(
                (await self.gene.get_main_config())
                .config["generation"]
                .get(
                    "maxconsecutive_errors",
                    configuration.MAX_CONSECUTIVE_ERRORS_DEFAULT,
                ),
            )
            if not daemon and self.gene.maxconsecutive_errors
            else None
        )

    async def _ack_dropped_tile(self, tile: Tile) -> None:
        """
        Acknowledge the queue entry of a tile dropped before it was stored.

        A dropped tile never reaches the store/delete stage, so without this its queue
        entry would stay pending forever (and be retried endlessly by the maintenance).
        Tiles that already acknowledged the queue themselves (e.g. HashDropper or the
        Mapnik drop store) are flagged with ``queue_acked`` to avoid a double release.
        """
        if self.gene.queue_store is None or hasattr(tile, "queue_acked"):
            return
        if hasattr(tile, "metatile"):
            metatile: Tile = tile.metatile
            metatile.elapsed_togenerate -= 1  # type: ignore[attr-defined]
            if metatile.elapsed_togenerate == 0:  # type: ignore[attr-defined]
                await self.gene.queue_store.delete_one(metatile)
        else:
            await self.gene.queue_store.delete_one(tile)
        tile.queue_acked = True  # type: ignore[attr-defined]

    async def _report_error(self, tile: Tile) -> Tile:
        """
        Report the error on the given tile.

        Log it, write it in the error file and release its entry in the queue.
        """
        assert tile.error
        formatted_error = format_error(tile.error)
        if tile.content_type and (
            tile.content_type in ["application/xml", "text/xml"]
            or tile.content_type.startswith("application/vnd.ogc.se_xml;")
            or tile.content_type.startswith("text/html;")
        ):
            formatted_error = f"WMS server error: {self._re_rm_xml_tag.sub('', formatted_error)}"
            # keep the cleaned message in the tile, it's also what will be stored in the queue
            tile.error = formatted_error
        if self.out:
            print(
                f"Error with tile {tile.tilecoord} {tile.formated_metadata}:\n{formatted_error}",
                file=self.out,
            )
        _LOGGER.warning(
            "Error with tile %s %s:\n%s",
            tile.tilecoord,
            tile.formated_metadata,
            formatted_error,
        )
        _ERROR_COUNTER.labels(
            tile.metadata.get("layer", "none"),
            tile.metadata.get("host", "none"),
        ).inc()

        main_config = await self.gene.get_main_config()
        if "error_file" in main_config.config["generation"]:
            await self.gene.log_tiles_error(tile=tile, message=formatted_error)

        if self.max_consecutive_errors is not None:
            self.max_consecutive_errors(tile)

        if self.gene.queue_store is not None:
            if hasattr(tile, "metatile"):
                metatile: Tile = tile.metatile
                if not metatile.error:
                    metatile.error = tile.error
                    # the first error decides whether the meta tile will be retried
                    if getattr(tile, "retryable", False):
                        metatile.retryable = True  # type: ignore[attr-defined]
                        metatile.retry_attempts = getattr(tile, "retry_attempts", 0)  # type: ignore[attr-defined]
                metatile.elapsed_togenerate -= 1  # type: ignore[attr-defined]
                if metatile.elapsed_togenerate == 0:  # type: ignore[attr-defined]
                    await self.gene.queue_store.delete_one(metatile)
            else:
                await self.gene.queue_store.delete_one(tile)
        async with self.error_lock:
            self.error += 1
        return tile

    def _step_name(self, func: object) -> str:
        """Get the name used to describe the given function in the messages."""
        time_message = getattr(func, "time_message", None)
        return str(time_message) if time_message is not None else str(func)

    def _wrap_error(self, error: Exception, func: object, tile: Tile) -> TileGenerationError:
        """Wrap an exception raised by a step of the generation, with the context of the tile."""
        wrapped = TileGenerationError(
            format_error(
                error,
                ErrorContext(
                    step=self._step_name(func),
                    layer=tile.metadata.get("layer", "none"),
                    host=tile.metadata.get("host", "none"),
                ),
            )
        )
        # keep the original exception as cause, to have its traceback in the logs and in Sentry
        wrapped.__cause__ = error
        return wrapped

    async def __call__(self, tile: Tile | None) -> Tile | None:
        """Run the tile generation."""
        if tile is None:
            return None

        if "tiles" in tile.metadata:
            tile.metadata["tiles"][tile.tilecoord] = tile  # type: ignore[index]

        tilecoord = tile.tilecoord
        _LOGGER.debug("[%s] Metadata: %s", tilecoord, tile.formated_metadata)
        for func in self.functions:
            try:
                _LOGGER.debug("[%s] Run: %s", tilecoord, func)
                n = dt.datetime.now(tz=dt.UTC)
                func_input_tile = tile
                if self.safe:
                    try:
                        tile = await func(tile)
                    except Exception as e:  # pylint: disable=broad-exception-caught
                        _LOGGER.exception("[%s] Fail to process function %s", tilecoord, func)
                        assert tile is not None
                        tile.error = self._wrap_error(e, func, tile)
                else:
                    tile = await func(tile)
                _LOGGER.debug(
                    "[%s] %s in %s",
                    tilecoord,
                    self._step_name(func),
                    str(dt.datetime.now(tz=dt.UTC) - n),
                )
                if tile is None:
                    _LOGGER.debug("[%s] Drop", tilecoord)
                    await self._ack_dropped_tile(func_input_tile)
                    if self.out is not None and getattr(self.gene.options, "role", None) == "hash":
                        print(
                            f"Error: the tile {tilecoord} has been dropped (no data returned by the source), "
                            "impossible to compute the hash.",
                            file=self.out,
                        )
                        async with self.error_lock:
                            self.error += 1
                    return None
                if tile.error:
                    return await self._report_error(tile)
            except Exception:
                _LOGGER.debug("Run error", exc_info=True)
                raise

        if self.max_consecutive_errors is not None:
            self.max_consecutive_errors(tile)

        return tile


class Close:
    """Database closer."""

    def __init__(self, db: Any) -> None:
        self.db = db

    def __call__(self) -> None:
        """Close the database."""
        self.db.close()


class DatedConfig:
    """Loaded config with timestamps to be able to invalidate it on configuration file change."""

    def __init__(
        self,
        config: configuration.Configuration,
        mtime: float,
        file: Path,
        errors: list[str] | None = None,
    ) -> None:
        self.config = config
        self.mtime = mtime
        self.file = file
        self.errors: list[str] = [] if errors is None else errors

    def __bool__(self) -> bool:
        return bool(self.config)


class DatedGeoms:
    """Geoms with timestamps to be able to invalidate it on configuration change."""

    def __init__(self, geoms: dict[str | int, BaseGeometry], mtime: float) -> None:
        self.geoms = geoms
        self.mtime = mtime


class DatedTileGrid:
    """TilGrid with timestamps to be able to invalidate it on configuration change."""

    def __init__(self, grid: TileGrid, mtime: float) -> None:
        self.grid = grid
        self.mtime = mtime


class DatedHosts:
    """Host with timestamps to be able to invalidate it on configuration change."""

    def __init__(self, hosts: dict[str, Path], mtime: float) -> None:
        self.hosts = hosts
        self.mtime = mtime


class SparseMetaTileBoundingPyramid(BoundingPyramid):
    """Bounding pyramid variant that computes sparse metatiles lazily."""

    def __init__(
        self,
        tilegrid: TileGrid,
        grid: configuration.Grid,
        geoms: dict[str | int, BaseGeometry],
        zooms: Iterable[int],
        resolutions: list[int | float],
        px_buffer: float,
    ) -> None:
        super().__init__(tilegrid=tilegrid)
        self._grid = grid
        self._geoms = geoms
        self._zooms = tuple(zooms)
        self._resolutions = resolutions
        self._px_buffer = float(px_buffer)

    @staticmethod
    def _bounds_to_index_range(
        bounds_min: float,
        bounds_max: float,
        origin: float,
        span: float,
        max_index: int,
    ) -> tuple[int, int] | None:
        if bounds_min > bounds_max:
            bounds_min, bounds_max = bounds_max, bounds_min
        start = math.floor((bounds_min - origin) / span)
        end = math.ceil((bounds_max - origin) / span) - 1
        start = max(0, min(max_index, start))
        end = max(0, min(max_index, end))
        if start > end:
            return None
        return start, end

    @staticmethod
    def _y_bounds_to_index_range(
        bounds_min: float,
        bounds_max: float,
        origin_top: float,
        span: float,
        max_index: int,
    ) -> tuple[int, int] | None:
        if bounds_min > bounds_max:
            bounds_min, bounds_max = bounds_max, bounds_min
        start = math.floor((origin_top - bounds_max) / span)
        end = math.ceil((origin_top - bounds_min) / span) - 1
        start = max(0, min(max_index, start))
        end = max(0, min(max_index, end))
        if start > end:
            return None
        return start, end

    @staticmethod
    def _merge_index_intervals(intervals: Iterable[tuple[int, int]]) -> list[tuple[int, int]]:
        sorted_intervals = sorted(intervals, key=lambda interval: (interval[0], interval[1]))
        if not sorted_intervals:
            return []
        merged_intervals = [sorted_intervals[0]]
        for start, end in sorted_intervals[1:]:
            previous_start, previous_end = merged_intervals[-1]
            if start <= previous_end + 1:
                merged_intervals[-1] = (previous_start, max(previous_end, end))
            else:
                merged_intervals.append((start, end))
        return merged_intervals

    @staticmethod
    def _iter_leaf_geometries(geometry: BaseGeometry) -> Iterable[BaseGeometry]:
        geometries = getattr(geometry, "geoms", None)
        if geometries is None:
            yield geometry
            return
        for sub_geometry in geometries:
            yield from SparseMetaTileBoundingPyramid._iter_leaf_geometries(sub_geometry)

    @staticmethod
    def _has_only_nan_bounds(bounds: tuple[float, float, float, float]) -> bool:
        return all(math.isnan(value) for value in bounds)

    def _get_zoom_context(
        self,
        zoom: int,
        n: int,
        tile_size: float,
        grid_bbox: list[float],
    ) -> tuple[BaseGeometry, float, int, int] | None:
        geom = self._geoms.get(zoom)
        if geom is None:
            return None

        resolution = float(self._resolutions[zoom])
        metatile_span = tile_size * resolution * n
        matrix_width = math.ceil((grid_bbox[2] - grid_bbox[0]) / metatile_span)
        matrix_height = math.ceil((grid_bbox[3] - grid_bbox[1]) / metatile_span)

        buffered_geom = geom
        m_buffer = self._px_buffer * resolution
        if m_buffer != 0:
            buffered_geom = buffered_geom.buffer(m_buffer, 1)

        if buffered_geom.is_empty:
            return None
        if self._has_only_nan_bounds(buffered_geom.bounds):
            _LOGGER.warning("bounds empty for zoom %s", zoom)
            return None

        return buffered_geom, metatile_span, matrix_width - 1, matrix_height - 1

    def _collect_row_intervals(
        self,
        row_geom: BaseGeometry,
        grid_bbox: list[float],
        metatile_span: float,
        max_x_index: int,
    ) -> list[tuple[int, int]]:
        intervals: list[tuple[int, int]] = []
        for sub_geometry in self._iter_leaf_geometries(row_geom):
            if sub_geometry.is_empty:
                continue
            sub_minx, _, sub_maxx, _ = sub_geometry.bounds
            if math.isnan(sub_minx) or math.isnan(sub_maxx):
                continue
            interval = self._bounds_to_index_range(
                sub_minx,
                sub_maxx,
                grid_bbox[0],
                metatile_span,
                max_x_index,
            )
            if interval is not None:
                intervals.append(interval)
        return self._merge_index_intervals(intervals)

    def _iter_row_tilecoords(
        self,
        zoom: int,
        n: int,
        buffered_geom: BaseGeometry,
        grid_bbox: list[float],
        metatile_span: float,
        max_x_index: int,
        row_range: tuple[int, int],
    ) -> Iterator[TileCoord]:
        row_start, row_end = row_range
        for row in range(row_start, row_end + 1):
            band_max_y = grid_bbox[3] - row * metatile_span
            band_min_y = band_max_y - metatile_span
            row_geom = buffered_geom.intersection(box(grid_bbox[0], band_min_y, grid_bbox[2], band_max_y))
            if row_geom.is_empty:
                continue
            for start, end in self._collect_row_intervals(
                row_geom,
                grid_bbox,
                metatile_span,
                max_x_index,
            ):
                yield from self._iter_interval_tilecoords(zoom, n, row, start, end)

    @staticmethod
    def _iter_interval_tilecoords(zoom: int, n: int, row: int, start: int, end: int) -> Iterator[TileCoord]:
        for x_index in range(start, end + 1):
            yield TileCoord(zoom, x_index * n, row * n, n)

    def metatilecoords(self, n: int = 8) -> Iterator[TileCoord]:
        """Yield sparse metatile coordinates lazily for configured zoom levels."""
        tile_size = float(self._grid.get("tile_size", configuration.TILE_SIZE_DEFAULT))
        grid_bbox = normalize_bbox(self._grid["bbox"])

        for zoom in self._zooms:
            zoom_context = self._get_zoom_context(zoom, n, tile_size, grid_bbox)
            if zoom_context is None:
                continue
            buffered_geom, metatile_span, max_x_index, max_y_index = zoom_context
            _, miny, _, maxy = buffered_geom.bounds
            row_range = self._y_bounds_to_index_range(miny, maxy, grid_bbox[3], metatile_span, max_y_index)
            if row_range is None:
                continue
            yield from self._iter_row_tilecoords(
                zoom,
                n,
                buffered_geom,
                grid_bbox,
                metatile_span,
                max_x_index,
                row_range,
            )


class MissingErrorFileError(Exception):
    """Missing error file exception."""


class InvalidHashDropperConfigurationError(ValueError):
    """Raised when HashDropper configuration is invalid."""

    def __init__(self, hash_code: str) -> None:
        super().__init__(
            "Invalid configuration for the empty tile detection hash: "
            f"expected a hexadecimal SHA-1 digest (40 characters, deprecated) "
            f"or SHA-256 digest (64 characters), got {hash_code!r}",
        )


class LoggingInformation(TypedDict):
    """Logging information."""

    host: str | None
    layer: str | None
    meta_tilecoord: str | None


class JsonLogHandler(c2cwsgiutils.pyramid_logging.JsonLogHandler):
    """Log to stdout in JSON."""

    def __init__(self, stream: TextIO | None = None) -> None:
        super().__init__(stream)
        self.addFilter(TileFilter())


class TileFilter(logging.Filter):
    """A logging filter that adds request information to CEE logs."""

    def filter(self, record: Any) -> bool:
        """Add the request information to the log record."""
        record.tcc_host = _HOST_CONTEXT.get(None)
        record.tcc_layer = _LAYER_CONTEXT.get(None)
        record.tcc_meta_tilecoord = _META_TILE_COORD_CONTEXT.get(None)

        return True


@asynccontextmanager
async def get_azure_container_client(container: str) -> AsyncGenerator[ContainerClient, None]:
    """Get the Azure blob storage client as an async context manager.

    The context manager ensures the client session is properly closed.
    """
    if settings.azure.storage_connection_string:
        async with BlobServiceClient.from_connection_string(
            settings.azure.storage_connection_string,
        ) as blob_service_client:
            yield blob_service_client.get_container_client(container=container)
    elif settings.azure.storage_blob_container_url:
        async with ContainerClient.from_container_url(
            settings.azure.storage_blob_container_url
        ) as container_client:
            yield container_client
    else:
        if not settings.azure.storage_account_url:
            message = "TILECLOUD_CHAIN__AZURE__STORAGE_ACCOUNT_URL is not configured"
            raise ValueError(message)
        async with BlobServiceClient(
            account_url=settings.azure.storage_account_url,
            credential=DefaultAzureCredential(),  # type: ignore[arg-type]
        ) as blob_service_client:
            container_client = blob_service_client.get_container_client(container=container)
            if settings.azure.storage_blob_validate_container_name:
                assert container == container_client.container_name, (
                    f"Container name mismatch: {container} != {container_client.container_name}"
                )
            yield container_client


def get_grid_name(
    config: DatedConfig,
    layer_name: str,
    grid_name: str | None,
) -> str:
    """Get the grid name."""
    layer = config.config["layers"][layer_name]
    if "grid" in layer:
        _LOGGER.warning(
            "The layer %s has a 'grid' key, it is deprecated, use 'grids' instead.",
            layer_name,
        )
    if grid_name is None and "grid" in layer:
        grid_name = layer["grid"]
    if grid_name is None:
        grid_names = get_grid_names(config, layer_name)
        if len(grid_names) == 1:
            return grid_names[0]

        grid_names_str = "'" + "', '".join(grid_names) + "'"
        message = (
            f"There is more the one grid for the layer '{layer_name}' specify one grid with the --grid option from {grid_names_str}."
            if grid_names
            else f"There is no grid for le layer '{layer_name}'!"
        )
        raise ValueError(message)
    return grid_name


def get_grid_config(
    config: DatedConfig,
    layer_name: str,
    grid_name: str | None,
) -> configuration.Grid:
    """Get the grid configuration."""
    return config.config["grids"][get_grid_name(config, layer_name, grid_name)]


def get_grid_names(
    config: DatedConfig,
    layer_name: str,
    grid_name: str | None = None,
) -> list[str]:
    """Get the grid names for a layer."""
    if layer_name not in config.config.get("layers", {}):
        layers_str = "'" + "', '".join(config.config.get("layers", {}).keys()) + "'"
        message = (
            f"Layer '{layer_name}' not found in the configuration available layers: {layers_str}."
            " Please check the configuration file or the layer name."
        )
        raise ValueError(message)
    layer = config.config["layers"][layer_name]
    if "grid" in layer:
        _LOGGER.warning(
            "The layer %s has a 'grid' key, it is deprecated, use 'grids' instead.",
            layer_name,
        )

    grid_names = []
    if "grids" in layer:
        grid_names = layer["grids"]
    elif "grid" in layer:
        grid_names = [layer["grid"]]
    else:
        grid_names = list(config.config["grids"].keys())

    if grid_name is not None:
        if grid_name not in grid_names:
            grid_names_str = "'" + "', '".join(grid_names) + "'"
            message = f"The grid name '{grid_name}' is invalid, he should be in {grid_names_str}"
            raise ValueError(message)
        return [grid_name]
    return grid_names


def get_tile_matrix_limits(
    config: DatedConfig,
    layer_name: str,
    grid_name: str,
) -> list[dict[str, int | str]]:
    """Get WMTS tile matrix limits for a layer and grid."""
    layer = config.config["layers"][layer_name]
    if "bbox" not in layer:
        return []

    px_buffer = float(layer.get("px_buffer", configuration.LAYER_PIXEL_BUFFER_DEFAULT))
    force_limits = layer.get(
        "force_tile_matrix_set_limits", configuration.FORCE_TILE_MATRIX_SET_LIMITS_DEFAULT
    )
    if px_buffer != 0 and not force_limits:
        return []

    grid = config.config["grids"][grid_name]
    layer_bbox = normalize_bbox(layer["bbox"])
    if (
        "proj4_literal" in layer
        and "proj4_literal" in grid
        and layer["proj4_literal"] != grid["proj4_literal"]
    ):
        layer_bbox = transform_bbox(layer["proj4_literal"], grid["proj4_literal"], layer_bbox)

    grid_bbox = normalize_bbox(grid["bbox"])
    min_x = max(layer_bbox[0], grid_bbox[0])
    min_y = max(layer_bbox[1], grid_bbox[1])
    max_x = min(layer_bbox[2], grid_bbox[2])
    max_y = min(layer_bbox[3], grid_bbox[3])
    if min_x >= max_x or min_y >= max_y:
        return []

    px_buffer = float(layer.get("px_buffer", configuration.LAYER_PIXEL_BUFFER_DEFAULT))
    tile_size = float(grid.get("tile_size", configuration.TILE_SIZE_DEFAULT))
    limits: list[dict[str, int | str]] = []
    for zoom, resolution in enumerate(grid["resolutions"]):
        tile_span = float(resolution) * tile_size
        m_buffer = px_buffer * float(resolution)
        matrix_width = math.ceil((grid_bbox[2] - grid_bbox[0]) / tile_span)
        matrix_height = math.ceil((grid_bbox[3] - grid_bbox[1]) / tile_span)

        min_tile_col = math.floor((min_x - m_buffer - grid_bbox[0]) / tile_span)
        max_tile_col = math.ceil((max_x + m_buffer - grid_bbox[0]) / tile_span) - 1
        min_tile_row = math.floor((grid_bbox[3] - (max_y + m_buffer)) / tile_span)
        max_tile_row = math.ceil((grid_bbox[3] - (min_y - m_buffer)) / tile_span) - 1

        limits.append(
            {
                "tile_matrix": get_tile_matrix_identifier(grid, resolution=float(resolution), zoom=zoom),
                "min_tile_row": max(0, min(matrix_height - 1, min_tile_row)),
                "max_tile_row": max(0, min(matrix_height - 1, max_tile_row)),
                "min_tile_col": max(0, min(matrix_width - 1, min_tile_col)),
                "max_tile_col": max(0, min(matrix_width - 1, max_tile_col)),
            },
        )
    return limits


def get_proj4_literal(srs: int) -> str:
    """Get the proj4 literal for a given SRS."""
    # Map known SRS values to their proj4 literals
    proj4_literals = {
        3857: (
            "+proj=merc +a=6378137 +b=6378137 +lat_ts=0.0 +lon_0=0.0 "
            "+x_0=0.0 +y_0=0.0 +k=1.0 +units=m +nadgrids=@null +wktext +no_defs +over"
        ),
        21781: (
            "+proj=somerc +lat_0=46.95240555555556 +lon_0=7.439583333333333 +k_0=1 "
            "+x_0=600000 +y_0=200000 +ellps=bessel +towgs84=674.374,15.056,405.346,0,0,0,0 "
            "+units=m +no_defs"
        ),
        2056: (
            "+proj=somerc +lat_0=46.95240555555556 +lon_0=7.439583333333333 +k_0=1 "
            "+x_0=2600000 +y_0=1200000 +ellps=bessel +towgs84=674.374,15.056,405.346,0,0,0,0 "
            "+units=m +no_defs"
        ),
    }

    # Return the proj4 literal for the given SRS, or a default format if not found
    return proj4_literals.get(srs, f"+init=EPSG:{srs}")


def normalize_bbox(
    bbox: list[int | float] | tuple[int | float, int | float, int | float, int | float],
) -> list[float]:
    """Normalize a bounding box to [minx, miny, maxx, maxy]."""
    minx = min(float(bbox[0]), float(bbox[2]))
    miny = min(float(bbox[1]), float(bbox[3]))
    maxx = max(float(bbox[0]), float(bbox[2]))
    maxy = max(float(bbox[1]), float(bbox[3]))
    return [minx, miny, maxx, maxy]


def transform_bbox(
    proj4_literals_src: str,
    proj4_literals_dst: str,
    bbox: list[int | float] | tuple[int | float, int | float, int | float, int | float],
) -> list[float]:
    """
    Transform a bounding box from source projection to destination projection.

    Args:
        proj4_literals_src: Source projection as proj4 literal string
        proj4_literals_dst: Destination projection as proj4 literal string
        bbox: Bounding box in source projection as [xmin, ymin, xmax, ymax]

    Returns
    -------
        Transformed bounding box as [xmin, ymin, xmax, ymax]
    """
    normalized_bbox = normalize_bbox(bbox)
    if proj4_literals_src == proj4_literals_dst:
        return normalized_bbox

    source_projection = pyproj.CRS.from_proj4(proj4_literals_src)
    dest_projection = pyproj.CRS.from_proj4(proj4_literals_dst)
    transformer = pyproj.Transformer.from_crs(
        source_projection,
        dest_projection,
        always_xy=True,
    )

    minx, miny, maxx, maxy = normalized_bbox
    bounds = transformer.transform_bounds(minx, miny, maxx, maxy)
    return normalize_bbox(bounds)


class TileGeneration:
    """Base class of all the tile generation."""

    tilestream: AsyncIterator[Tile] | None = None
    duration = dt.timedelta()
    error = 0
    queue_store: AsyncTileStore | None = None
    daemon = False

    def __init__(
        self,
        config_file: Path | None = None,
        options: Namespace | None = None,
        base_config: configuration.Configuration | None = None,
        configure_logging: bool = True,
        multi_task: bool = True,
        maxconsecutive_errors: bool = True,
        out: IO[str] | None = None,
    ) -> None:
        """Initialize the tile generation."""
        self.geoms_cache: dict[Path, dict[str, dict[str, DatedGeoms]]] = {}
        self._close_actions: list[Close] = []
        self.error_lock = asyncio.Lock()
        self.tilestream_lock = asyncio.Lock()
        self.error_files_: dict[str, anyio.AsyncFile[str]] = {}
        self.functions_tiles: list[Callable[[Tile], Awaitable[Tile | None]]] = []
        self.functions_metatiles: list[Callable[[Tile], Awaitable[Tile | None]]] = []
        self.functions: list[Callable[[Tile], Awaitable[Tile | None]]] = self.functions_metatiles
        self.maxconsecutive_errors = maxconsecutive_errors
        self.out = out
        self.grid_cache: dict[Path, dict[str, DatedTileGrid]] = {}
        self.layer_legends: dict[str, list[configuration.LayerLegendItem]] = {}
        self.config_file = config_file
        self.base_config = base_config
        self.multi_task = multi_task
        self.configs: dict[Path, DatedConfig] = {}
        self.hosts_cache: DatedHosts | None = None

        class Options(NamedTuple):
            verbose: bool
            debug: bool
            quiet: bool
            bbox: Any
            zoom: Any
            test: Any
            near: Any
            time: Any
            geom: bool
            ignore_error: bool

        self.options: Namespace = options or Options(  # type: ignore[assignment]
            verbose=False,
            debug=False,
            quiet=False,
            bbox=None,
            zoom=None,
            test=None,
            near=None,
            time=None,
            geom=True,
            ignore_error=False,
        )
        del options
        if not hasattr(self.options, "bbox"):
            self.options.bbox = None
        if not hasattr(self.options, "zoom"):
            self.options.zoom = None
        if not hasattr(self.options, "test"):
            self.options.test = None
        if not hasattr(self.options, "near"):
            self.options.near = None
        if not hasattr(self.options, "time"):
            self.options.time = None
        if not hasattr(self.options, "geom"):
            self.options.geom = True
        if not hasattr(self.options, "ignore_error"):
            self.options.ignore_error = False

        if configure_logging and not settings.logging.ci:
            ###
            # logging configuration
            # https://docs.python.org/3/library/logging.config.html#logging-config-dictschema
            ###
            logging.config.dictConfig(
                {
                    "version": 1,
                    "disable_existing_loggers": False,  # Don't disable loggers created before this dictConfig call (e.g. worker loggers)
                    "root": {
                        "level": settings.logging.other_log_level,
                        "handlers": [settings.logging.log_type],
                    },
                    "loggers": {
                        # "level = INFO" logs SQL queries.
                        # "level = DEBUG" logs SQL queries and results.
                        # "level = WARN" logs neither.  (Recommended for production systems.)
                        "sqlalchemy.engine": {"level": settings.logging.sql_log_level},
                        "c2casgiutils": {"level": settings.logging.c2casgiutils_log_level},
                        "tilecloud": {"level": settings.logging.tilecloud_log_level},
                        "tilecloud_chain": {"level": settings.logging.tilecloud_chain_log_level},
                    },
                    "handlers": {
                        "console": {
                            "class": "logging.StreamHandler",
                            "formatter": "generic",
                            "stream": "ext://sys.stdout",
                        },
                        "json": {
                            "class": "tilecloud_chain.JsonLogHandler",
                            "formatter": "generic",
                            "stream": "ext://sys.stdout",
                        },
                    },
                    "formatters": {
                        "generic": {
                            "format": "%(asctime)s [%(process)d] [%(levelname)-5.5s] %(message)s",
                            "datefmt": "[%Y-%m-%d %H:%M:%S %z]",
                            "class": "logging.Formatter",
                        },
                    },
                },
            )
            sentry.includeme()

    async def ainit(
        self,
        layer_name: str | None = None,
    ) -> None:
        """Initialize the tile generation."""
        assert "generation" in (await self.get_main_config()).config, (await self.get_main_config()).config

        # Initialize Redis broadcast to receive dynamic log level changes
        # from the c2casgiutils web UI (e.g., /c2c/logging/level endpoint)
        await c2casgiutils.broadcast.startup()
        await c2casgiutils.tools.logging_.startup()

        error = False
        if self.options is not None and self.options.zoom is not None:
            error_message = (
                f"The zoom argument '{self.options.zoom}' has incorrect format, "
                "it can be a single value, a range (3-9), a list of values (2,5,7)."
            )
            if self.options.zoom.find("-") >= 0:
                splitted_zoom: list[str] = self.options.zoom.split("-")
                if len(splitted_zoom) != 2:
                    _LOGGER.error(error_message)
                    error = True
                try:
                    self.options.zoom = range(int(splitted_zoom[0]), int(splitted_zoom[1]) + 1)
                except ValueError:
                    _LOGGER.exception(error_message)
                    error = True
            elif self.options.zoom.find(",") >= 0:
                try:
                    self.options.zoom = [int(z) for z in self.options.zoom.split(",")]
                except ValueError:
                    _LOGGER.exception(error_message)
                    error = True
            else:
                try:
                    self.options.zoom = [int(self.options.zoom)]
                except ValueError:
                    _LOGGER.exception(error_message)
                    error = True

        if error:
            sys.exit(1)

        if layer_name and self.config_file:
            assert layer_name is not None
            await self.create_log_tiles_error(layer_name)

    async def get_host_config_file(self, host: str | None) -> Path | None:
        """Get the configuration file name for the given host."""
        if self.config_file:
            return self.config_file
        assert host
        hosts = await self.get_hosts()
        if host not in hosts:
            _LOGGER.warning("No configuration found for host '%s' in global hosts config", host)
            return None
        default_config_file = settings.config_file or Path("tilegeneration/config.yaml")
        config_file = hosts.get(
            host,
            default_config_file,
        )
        _LOGGER.debug("For the host %s, use config file: %s", host, config_file)
        return config_file

    async def get_host_config(self, host: str | None) -> DatedConfig:
        """Get the configuration for the given host."""
        config_file = await self.get_host_config_file(host)
        if not config_file:
            _LOGGER.warning("No configuration file found for host '%s'", host)
        else:
            _LOGGER.debug("For the host %s, use config file: %s", host, config_file)
        return (
            await self.get_config(config_file)
            if config_file
            else DatedConfig(cast("configuration.Configuration", {}), 0, Path())
        )

    async def get_tile_config(self, tile: Tile) -> DatedConfig:
        """Get the configuration for the given tile."""
        return await self.get_config(Path(tile.metadata["config_file"]))

    async def get_config(
        self,
        config_file: Path,
        ignore_error: bool = True,
        base_config: configuration.Configuration | None = None,
    ) -> DatedConfig:
        """Get the validated configuration for the file name, with cache management."""
        if not await config_file.exists():
            _LOGGER.error("Missing config file %s", config_file)
            if ignore_error:
                return DatedConfig(
                    cast("configuration.Configuration", {}),
                    0,
                    Path(),
                    errors=[f"Missing config file {config_file}"],
                )
            sys.exit(1)
        if not await config_file.is_file():
            _LOGGER.error("Config file %s is not a file", config_file)
            if ignore_error:
                return DatedConfig(
                    cast("configuration.Configuration", {}),
                    0,
                    Path(),
                    errors=[f"Config file {config_file} is not a file"],
                )
            sys.exit(1)
        _LOGGER.debug("Get config for file %s", config_file)

        config: DatedConfig | None = self.configs.get(config_file)
        if config is not None:
            config_stat = await config_file.stat()
            if config.mtime == config_stat.st_mtime:
                return config

        config, success = await self._get_config(config_file, ignore_error, base_config)
        if not success or config is None:
            if ignore_error:
                config = DatedConfig(
                    cast("configuration.Configuration", {}),
                    0,
                    Path(),
                    errors=[] if config is None else config.errors,
                )
            else:
                sys.exit(1)
        self.configs[config_file] = config
        return config

    async def get_main_config(self) -> DatedConfig:
        """Get the main configuration."""
        main_config_file = settings.main_config_file
        if main_config_file:
            return await self.get_config(main_config_file, ignore_error=False)
        if self.config_file:
            return await self.get_config(self.config_file, self.options.ignore_error, self.base_config)
        _LOGGER.error("No provided configuration file")
        return DatedConfig({}, 0, Path())

    def _fill_host(self, hosts: dict[str, Path], config=dict[str, Any]) -> None:  # type: ignore[no-untyped-def] # noqa: ANN001
        for key, value in config.items():
            if isinstance(value, dict):
                self._fill_host(hosts, value)
            elif isinstance(value, str):
                hosts[key] = Path(value)
            else:
                _LOGGER.error("Invalid value for host: %s", value)

    async def get_hosts(self, silent: bool = False) -> dict[str, Path]:
        """Get the hosts from the hosts file."""
        file_path = settings.hosts_file
        if file_path is None:
            if not silent:
                _LOGGER.error("Missing hosts file configuration")
            return {}
        if not await file_path.exists():
            if not silent:
                _LOGGER.error("Missing hosts file %s", file_path)
            return {}

        file_stat = await file_path.stat()
        if self.hosts_cache is not None and self.hosts_cache.mtime == file_stat.st_mtime:
            return self.hosts_cache.hosts

        async with await file_path.open(encoding="utf-8") as hosts_file:
            content = await hosts_file.read()
            ruamel = YAML(typ="safe")
            hosts: dict[str, Path] = {}
            hosts_raw = ruamel.load(content)
            if "sources" in hosts_raw:
                self._fill_host(hosts, hosts_raw["sources"])
            else:
                hosts = hosts_raw

        self.hosts_cache = DatedHosts(hosts, file_stat.st_mtime)
        return hosts

    async def _get_config(
        self,
        config_file: Path,
        ignore_error: bool,
        base_config: configuration.Configuration | None = None,
    ) -> tuple[DatedConfig, bool]:
        """Get the validated configuration for the file name."""

        async with await config_file.open(encoding="utf-8") as f:
            content = await f.read()
        config_stat = await config_file.stat()
        config: dict[str, Any] = {}
        config.update({} if base_config is None else base_config)
        ruamel = YAML()
        parse_error: str | None = None
        loaded_config: Any = None
        try:
            loaded_config = ruamel.load(content)
        except YAMLError as error:
            # Catch the YAML parse errors to be able to display them to the user,
            # like the schema validation errors, instead of crashing the request.
            parse_error = str(error)
        if parse_error is not None:
            _LOGGER.error("Unable to parse the config file %s:\n%s", config_file, parse_error)
            return (
                DatedConfig(
                    cast("configuration.Configuration", {}),
                    config_stat.st_mtime,
                    config_file,
                    errors=[f"-- {config_file} Unable to parse the YAML file: {parse_error}"],
                ),
                False,
            )
        if loaded_config is None:
            loaded_config = {}
        if not isinstance(loaded_config, dict):
            message = f"-- {config_file} The config file must be a YAML mapping"
            _LOGGER.error(message)
            return (
                DatedConfig(
                    cast("configuration.Configuration", {}),
                    config_stat.st_mtime,
                    config_file,
                    errors=[message],
                ),
                False,
            )
        config.update(loaded_config)

        dated_config = DatedConfig(
            cast("configuration.Configuration", config),
            config_stat.st_mtime,
            config_file,
        )
        success = self.validate_config(dated_config, ignore_error)
        return dated_config, success

    def validate_config(self, config: DatedConfig, ignore_error: bool) -> bool:
        """Validate the configuration."""
        # Generate base structure
        if "defaults" in config.config:
            del config.config["defaults"]
        if "generation" not in config.config:
            config.config["generation"] = {}
        if "cost" in config.config:
            if "s3" not in config.config["cost"]:
                config.config["cost"]["s3"] = {}
            if "cloudfront" not in config.config["cost"]:
                config.config["cost"]["cloudfront"] = {}
            if "sqs" not in config.config["cost"]:
                config.config["cost"]["sqs"] = {}

        schema_data = pkgutil.get_data("tilecloud_chain", "schema.json")
        assert schema_data
        errors, _ = jsonschema_validator.validate(
            str(config.file),
            cast("dict[str, Any]", config.config),
            json.loads(schema_data),
        )

        if errors:
            _LOGGER.error("The config file is invalid:\n%s", "\n".join(errors))
            config.errors = list(errors)
            if not (ignore_error or settings.ignore_config_error):
                sys.exit(1)
            # The structure is not reliable, skip the normalization to avoid crashes on it.
            return False

        grids = config.config.get("grids", {})
        for grid in grids.values():
            if "resolution_scale" in grid:
                scale = grid.get("resolution_scale", 1)
                for resolution in grid["resolutions"]:
                    if resolution * scale % 1 != 0.0:
                        message = f"The resolution {resolution} * resolution_scale {scale} is not an integer."
                        _LOGGER.error(message)
                        errors.append(message)
            else:
                grid["resolution_scale"] = self._resolution_scale(grid["resolutions"])

            srs = int(grid.get("srs", configuration.SRS_DEFAULT).split(":")[1])
            if "proj4_literal" not in grid:
                grid["proj4_literal"] = get_proj4_literal(srs)

        layers = config.config.get("layers", {})
        for lname, layer in sorted(layers.items()):
            if "srs" in layer and "proj4_literal" not in layer:
                srs = int(layer["srs"].split(":")[1])
                layer["proj4_literal"] = get_proj4_literal(srs)
            if "headers" not in layer and layer["type"] == "wms":
                layer["headers"] = {
                    "Cache-Control": "no-cache, no-store",
                    "Pragma": "no-cache",
                }
            if layer["type"] == "mapnik" and layer.get("output_format", "png") == "grid" and layer["meta"]:
                message = f"The layer '{lname}' is of type Mapnik/Grid, that can't support matatiles."
                _LOGGER.error(message)
                errors.append(message)

        config.errors = list(errors)
        if errors and not (ignore_error or settings.ignore_config_error):
            sys.exit(1)

        return not errors

    def init(self, queue_store: AsyncTileStore | None = None, daemon: bool = False) -> None:
        """Initialize the tile generation."""
        self.queue_store = queue_store
        self.daemon = daemon

    @staticmethod
    def _primefactors(x: int) -> list[int]:
        factorlist = []
        loop = 2
        while loop <= x:
            if x % loop == 0:
                x = round(x / loop)
                factorlist.append(loop)
            else:
                loop += 1
        return factorlist

    def _resolution_scale(self, resolutions: list[float] | list[int]) -> int:
        prime_fact = {}
        for resolution in resolutions:
            denominator = Fraction(str(resolution)).denominator
            prime_factors = self._primefactors(denominator)
            for factor in set(prime_factors):
                if factor not in prime_fact:
                    prime_fact[factor] = 0

                prime_fact[factor] = max(prime_fact[factor], len([f for f in prime_factors if f == factor]))

        result = 1
        for fact, nb in prime_fact.items():
            result *= fact**nb
        return result

    def get_all_dimensions(self, layer: configuration.Layer) -> list[dict[str, str]]:
        """Get all the dimensions."""
        assert layer is not None

        options_dimensions = {}
        for opt_dim in self.options.dimensions:
            opt_dim = opt_dim.split("=")  # noqa: PLW2901
            if len(opt_dim) != 2:
                sys.exit("the DIMENSIONS option should be like this DATE=2013 VERSION=13.")
            options_dimensions[opt_dim[0]] = opt_dim[1]

        all_dimensions = [
            [(dim["name"], d) for d in dim["generate"]]
            for dim in layer.get("dimensions", [])
            if dim["name"] not in options_dimensions
        ]
        all_dimensions += [[p] for p in options_dimensions.items()]
        return [{}] if len(all_dimensions) == 0 else [dict(d) for d in product(*all_dimensions)]

    async def get_store(
        self,
        config: DatedConfig,
        cache: configuration.Cache,
        layer_name: str,
        grid_name: str | None,
        read_only: bool = False,
    ) -> AsyncTileStore | None:
        """Get the tile store."""
        if layer_name not in config.config.get("layers", {}):
            _LOGGER.warning("Layer %s not found in config %s", layer_name, config.file)
            return None
        layer = config.config["layers"][layer_name]
        grid = get_grid_config(config, layer_name, grid_name)
        layout = WMTSTileLayout(
            layer=layer_name,
            url=cache["folder"],
            style=layer["wmts_style"],
            format_pattern="." + layer["extension"],
            dimensions_name=[dimension["name"] for dimension in layer.get("dimensions", [])],
            tile_matrix_set=get_grid_name(config, layer_name, grid_name),
            tile_matrix=lambda z: get_tile_matrix_identifier(grid, zoom=z),
            request_encoding="REST",
        )
        # store
        if cache["type"] == "s3":
            cache_s3 = cast("configuration.CacheS3", cache)
            # on s3
            cache_tilestore: AsyncTileStore = TileStoreWrapper(
                S3TileStore(
                    cache_s3["bucket"],
                    layout,
                    s3_host=cache.get("host", "s3-eu-west-1.amazonaws.com"),
                    cache_control=cache.get("cache_control"),
                ),
            )
        elif cache["type"] == "azure":
            cache_azure = cast("configuration.CacheAzureTyped", cache)
            # on Azure
            cache_tilestore = AzureStorageBlobTileStore(
                tilelayout=layout,
                cache_control=cache_azure.get("cache_control"),
                container=cache_azure["container"],
            )
        elif cache["type"] == "mbtiles":
            metadata = {}
            for dimension in layer["dimensions"]:
                metadata["dimension_" + dimension["name"]] = dimension["default"]
            # on mbtiles file
            filename = Path(
                layout.filename(TileCoord(0, 0, 0), metadata=metadata).replace("/0/0/0", "") + ".mbtiles",
            )
            await filename.parent.mkdir(parents=True, exist_ok=True)
            cache_tilestore = TileStoreWrapper(
                MBTilesTileStore(
                    sqlite3.connect(filename),
                    content_type=layer["mime_type"],
                    tilecoord_in_topleft=True,
                ),
            )
        elif cache["type"] == "bsddb":
            metadata = {}
            for dimension in layer["dimensions"]:
                metadata["dimension_" + dimension["name"]] = dimension["default"]
            import bsddb3 as bsddb  # pylint: disable=import-outside-toplevel,import-error
            from tilecloud.store.bsddb import (  # pylint: disable=import-outside-toplevel
                BSDDBTileStore,
            )

            # on bsddb file
            filename = Path(
                layout.filename(TileCoord(0, 0, 0), metadata=metadata).replace("/0/0/0", "") + ".bsddb",
            )
            await filename.parent.mkdir(parents=True, exist_ok=True)
            db = bsddb.hashopen(
                filename,
                # and os.path.exists(filename) to avoid error on non existing file
                "r" if read_only and await filename.exists() else "c",
            )

            self._close_actions.append(Close(db))

            cache_tilestore = TileStoreWrapper(
                BSDDBTileStore(
                    db,
                    content_type=layer["mime_type"],
                ),
            )
        elif cache["type"] == "filesystem":
            # on filesystem
            cache_tilestore = FilesystemTileStore(
                layout,
                content_type=layer["mime_type"],
            )
        else:
            sys.exit("unknown cache type: " + cache["type"])

        return cache_tilestore

    def get_tilesstore(self, cache: str | None = None) -> TimedTileStoreWrapper:
        """Get the tile store."""
        gene = self

        async def get_store(
            config_file: Path,
            layer_name: str,
            grid_name: str | None,
        ) -> AsyncTileStore | None:
            config = await gene.get_config(config_file)
            cache_name = cache or config.config["generation"].get(
                "default_cache",
                configuration.DEFAULT_CACHE_DEFAULT,
            )
            cache_obj = config.config["caches"][cache_name]
            return await self.get_store(config, cache_obj, layer_name, grid_name)

        return TimedTileStoreWrapper(
            MultiTileStore(get_store),
            store_name="store",
        )

    def add_geom_filter(self) -> None:
        """Add a geometry filter to the chain."""
        self.imap(IntersectGeometryFilter(gene=self), "Intersect with geom")

    def add_logger(self) -> None:
        """Add a logger to the chain."""
        if (
            not self.options.quiet
            and not self.options.verbose
            and not self.options.debug
            and settings.frontend != "noninteractive"
        ):

            async def log_tiles(tile: Tile) -> Tile:
                sys.stdout.write(f"{tile.tilecoord} {tile.formated_metadata}                         \r")
                sys.stdout.flush()
                return tile

            self.imap(log_tiles)
        elif not self.options.quiet and getattr(self.options, "role", None) != "server":
            self.imap(CallWrapper(Logger(_LOGGER, logging.INFO, "%(tilecoord)s, %(formated_metadata)s")))

    async def add_metatile_splitter(self, store: AsyncTileStore | None = None) -> None:
        """Add a metatile splitter to the chain."""
        assert self.functions != self.functions_tiles, "add_metatile_splitter should not be called twice"
        if store is None:
            store = TimedTileStoreWrapper(MultiTileStore(self._get_splitter), store_name="splitter")

        run = Run(self, self.functions_tiles, out=self.out)
        await run.init()
        self.imap(self._build_meta_getter(store, run))
        self.functions = self.functions_tiles

    async def _get_splitter(
        self,
        config_file: Path,
        layer_name: str,
        grid_name: str | None,
    ) -> AsyncTileStore | None:
        config = await self.get_config(config_file)
        if layer_name not in config.config.get("layers", {}):
            _LOGGER.warning("Layer %s not found in config %s", layer_name, config_file)
            return None
        layer = config.config["layers"][layer_name]
        if layer.get("meta"):
            return TileStoreWrapper(
                MetaTileSplitterTileStore(
                    layer["mime_type"],
                    get_grid_config(config, layer_name, grid_name).get(
                        "tile_size",
                        configuration.TILE_SIZE_DEFAULT,
                    ),
                    layer.get("meta_buffer", configuration.LAYER_META_BUFFER_DEFAULT),
                    save_options=layer.get("meta_save_options"),  # type: ignore[arg-type]
                ),
            )
        return NoneTileStore()

    @staticmethod
    def _log_metatile_timing(
        enabled: bool,
        metatile: Tile,
        phase: str,
        duration: float,
        tiles_count: int | None = None,
    ) -> None:
        if not enabled:
            return
        if tiles_count is None:
            _LOGGER.debug("[%s] metatile split %s in %.6fs", metatile.tilecoord, phase, duration)
            return
        _LOGGER.debug(
            "[%s] metatile split %s in %.6fs (%d tiles)",
            metatile.tilecoord,
            phase,
            duration,
            tiles_count,
        )

    async def _fetch_hash_tile(self, substream: AsyncIterator[Tile | None]) -> Tile:
        tile = await anext(substream)
        assert tile is not None
        return tile

    async def _process_tiles_metatile(self, substream: AsyncIterator[Tile | None], run: Run) -> int:
        tasks = []
        async for tile in substream:
            assert tile is not None
            tasks.append(run(tile))
        await asyncio.gather(*tasks)

        async with self.error_lock:
            self.error += run.error
        return len(tasks)

    async def _process_metatile(self, metatile: Tile, store: AsyncTileStore, run: Run) -> None:
        log_debug_timings = _LOGGER.isEnabledFor(logging.DEBUG)

        async def _async_metatile() -> AsyncIterator[Tile]:
            yield metatile

        start_split = time.perf_counter() if log_debug_timings else 0.0
        substream = store.get(_async_metatile())
        role = getattr(self.options, "role", "")
        if role == "hash":
            tile = await self._fetch_hash_tile(substream)
            split_duration = time.perf_counter() - start_split if log_debug_timings else 0.0
            self._log_metatile_timing(log_debug_timings, metatile, "fetch", split_duration)

            start_pipeline = time.perf_counter() if log_debug_timings else 0.0
            await run(tile)
            pipeline_duration = time.perf_counter() - start_pipeline if log_debug_timings else 0.0
            self._log_metatile_timing(log_debug_timings, metatile, "pipeline", pipeline_duration)
            return

        split_count = await self._process_tiles_metatile(substream, run)
        split_duration = time.perf_counter() - start_split if log_debug_timings else 0.0
        self._log_metatile_timing(log_debug_timings, metatile, "fetch", split_duration, split_count)

        start_pipeline = time.perf_counter() if log_debug_timings else 0.0
        pipeline_duration = time.perf_counter() - start_pipeline if log_debug_timings else 0.0
        self._log_metatile_timing(
            log_debug_timings,
            metatile,
            "pipeline",
            pipeline_duration,
            split_count,
        )

    def _build_meta_getter(self, store: AsyncTileStore, run: Run) -> Callable[[Tile], Awaitable[Tile]]:
        async def meta_get(metatile: Tile) -> Tile:
            await self._process_metatile(metatile, store, run)
            return metatile

        return meta_get

    async def create_log_tiles_error(self, layer: str) -> anyio.AsyncFile[str] | None:
        """Create the error file for the given layer."""
        main_config = await self.get_main_config()
        if "error_file" in main_config.config.get("generation", {}):
            now = dt.datetime.now(tz=dt.UTC)
            time_ = now.strftime("%d-%m-%Y %H:%M:%S")
            error_file_path = Path(
                main_config.config["generation"]["error_file"].format(layer=layer, datetime=now),
            )
            # Create parent directories if they don't exist
            await error_file_path.parent.mkdir(parents=True, exist_ok=True)
            # Use async open for better async compatibility
            error_file = await error_file_path.open("a", encoding="utf-8")
            await error_file.write(f"# [{time_}] Start the layer '{layer}' generation\n")
            self.error_files_[layer] = error_file
            return error_file
        return None

    async def close(self) -> None:
        """Close the tile generation."""
        try:
            if self.queue_store is not None:
                await self.queue_store.close()
        finally:
            for file_ in self.error_files_.values():
                await file_.aclose()

    async def get_log_tiles_error_file(
        self,
        layer: str,
    ) -> anyio.AsyncFile[str] | None:
        """Get the error file for the given layer."""
        return (
            self.error_files_[layer]
            if layer in self.error_files_
            else await self.create_log_tiles_error(layer)
        )

    async def log_tiles_error(self, tile: Tile | None = None, message: str | None = None) -> None:
        """Log the error message for the given tile."""
        if tile is None:
            return
        config = await self.get_tile_config(tile)
        if "error_file" in config.config["generation"]:
            assert tile is not None

            time_ = dt.datetime.now(tz=dt.UTC).strftime("%d-%m-%Y %H:%M:%S")
            if await self.get_log_tiles_error_file(tile.metadata["layer"]) is None:
                message = "Missing error file"
                raise MissingErrorFileError(message)

            tilecoord = "" if tile.tilecoord is None else f"{tile.tilecoord} {tile.formated_metadata} "
            message = "" if message is None else f" {message}"

            io = await self.get_log_tiles_error_file(tile.metadata["layer"])
            assert io is not None
            out_message = message.replace("\n", " ")
            await io.write(f"{tilecoord}# [{time_}]{out_message}\n")

    def get_grid(self, config: DatedConfig, grid_name: str) -> TileGrid:
        """Get the grid for the given name."""
        dated_grid = self.grid_cache.get(config.file, {}).get(grid_name)
        if dated_grid is not None and config.mtime == dated_grid.mtime:
            return dated_grid.grid

        grid = config.config["grids"][grid_name]
        scale = grid.get("resolution_scale", 1)

        tilegrid = FreeTileGrid(
            resolutions=[r * scale for r in grid["resolutions"]],
            scale=scale,
            max_extent=cast(
                "tuple[int, int, int, int] | tuple[float, float, float, float]",
                normalize_bbox(grid["bbox"]),
            ),
            tile_size=grid.get("tile_size", configuration.TILE_SIZE_DEFAULT),
        )

        self.grid_cache.setdefault(config.file, {})[grid_name] = DatedTileGrid(tilegrid, config.mtime)
        return tilegrid

    def get_geoms(
        self,
        config: DatedConfig,
        layer_name: str,
        grid_name: str,
        host: str | None = None,
    ) -> dict[str | int, BaseGeometry]:
        """Get the geometries for the given layer."""
        dated_geoms = self.geoms_cache.get(config.file, {}).get(layer_name, {}).get(grid_name)
        if dated_geoms is not None and config.mtime == dated_geoms.mtime:
            return dated_geoms.geoms

        if layer_name not in config.config.get("layers", {}):
            _LOGGER.warning("Layer %s not found in config %s", layer_name, config.file)
            return {}
        layer = config.config["layers"][layer_name]

        grid = get_grid_config(config, layer_name, grid_name)

        layer_bbox = normalize_bbox(layer["bbox"]) if "bbox" in layer else None
        # Reproject the layer bbox
        if (
            layer_bbox
            and "proj4_literal" in layer
            and "proj4_literal" in grid
            and layer["proj4_literal"] != grid["proj4_literal"]
        ):
            layer_bbox = transform_bbox(layer["proj4_literal"], grid["proj4_literal"], layer_bbox)

        if self.options.near is not None or (
            self.options.time is not None and layer_bbox is not None and self.options.zoom is not None
        ):
            if self.options.zoom is None or len(self.options.zoom) != 1:
                sys.exit("Option --near needs the option --zoom with one value.")
            if not (self.options.time is not None or self.options.test is not None):
                sys.exit("Option --near needs the option --time or --test.")
            position = (
                self.options.near
                if self.options.near is not None or layer_bbox is None
                else [
                    (layer_bbox[0] + layer_bbox[2]) / 2,
                    (layer_bbox[1] + layer_bbox[3]) / 2,
                ]
            )
            grid_bbox = normalize_bbox(grid["bbox"])
            diff = [position[0] - grid_bbox[0], position[1] - grid_bbox[1]]
            resolution = grid["resolutions"][self.options.zoom[0]]
            mt_to_m = (
                layer.get("meta_size", configuration.LAYER_META_SIZE_DEFAULT)
                * grid.get("tile_size", configuration.TILE_SIZE_DEFAULT)
                * resolution
            )
            mt = [float(d) / mt_to_m for d in diff]

            nb_tile = self.options.time * 3 if self.options.time is not None else self.options.test
            nb_mt = nb_tile / (layer.get("meta_size", configuration.LAYER_META_SIZE_DEFAULT) ** 2)
            nb_sqrt_mt = ceil(sqrt(nb_mt))

            mt_origin = [round(m - nb_sqrt_mt / 2) for m in mt]
            extent = [
                grid_bbox[0] + mt_origin[0] * mt_to_m,
                grid_bbox[1] + mt_origin[1] * mt_to_m,
                grid_bbox[0] + (mt_origin[0] + nb_sqrt_mt) * mt_to_m,
                grid_bbox[1] + (mt_origin[1] + nb_sqrt_mt) * mt_to_m,
            ]
        elif self.options.bbox is not None:
            if (
                "proj4_literal" in layer
                and "proj4_literal" in grid
                and (layer["proj4_literal"] != grid["proj4_literal"])
            ):
                extent = transform_bbox(layer["proj4_literal"], grid["proj4_literal"], self.options.bbox)
            else:
                extent = normalize_bbox(self.options.bbox)
        elif layer_bbox is not None:
            extent = layer_bbox
        else:
            extent = normalize_bbox(grid["bbox"])

        geoms: dict[str | int, BaseGeometry] = {}
        if extent:
            geom = Polygon(
                (
                    (extent[0], extent[1]),
                    (extent[0], extent[3]),
                    (extent[2], extent[3]),
                    (extent[2], extent[1]),
                ),
            )
            for z, _ in enumerate(grid["resolutions"]):
                geoms[z] = geom

        if self.options.near is None and self.options.geom:
            for geom_source in layer.get("geoms", cast("configuration.LayerGeometries", [])):
                metrics_host = host or self.options.host
                with _GEOMS_GET_SUMMARY.labels(layer_name, metrics_host).time():
                    if "datasource" in geom_source:
                        geom = self._load_geom_from_datasource(
                            config.file,
                            geom_source,
                            layer_proj4_literal=layer.get("proj4_literal"),
                            grid_proj4_literal=grid.get("proj4_literal"),
                            layer_srs=layer.get("srs"),
                            grid_srs=grid.get("srs"),
                        )
                    else:
                        geom = self._load_geom_from_postgis(
                            geom_source,
                            layer_proj4_literal=layer.get("proj4_literal"),
                            grid_proj4_literal=grid.get("proj4_literal"),
                            grid_srs=grid.get("srs"),
                            layer_name=layer_name,
                        )

                    if extent:
                        geom = geom.intersection(
                            Polygon(
                                (
                                    (extent[0], extent[1]),
                                    (extent[0], extent[3]),
                                    (extent[2], extent[3]),
                                    (extent[2], extent[1]),
                                ),
                            ),
                        )
                    for z, r in enumerate(grid["resolutions"]):
                        if ("min_resolution" not in geom_source or geom_source["min_resolution"] <= r) and (
                            "max_resolution" not in geom_source or geom_source["max_resolution"] >= r
                        ):
                            geoms[z] = geom

        self.geoms_cache.setdefault(config.file, {}).setdefault(layer_name, {})[grid_name] = DatedGeoms(
            geoms,
            config.mtime,
        )
        return geoms

    @staticmethod
    def _resolve_gdal_datasource(config_file: Path, datasource: str) -> str:
        """Resolve a GDAL datasource path relative to the config file when applicable."""
        if re.match(r"^[A-Za-z][A-Za-z0-9+.-]*:", datasource):
            message = "Only relative file paths are allowed in geoms.datasource."
            raise ValueError(message)
        datasource_path = Path(datasource)
        if datasource_path.is_absolute():
            message = "Only relative file paths are allowed in geoms.datasource."
            raise ValueError(message)
        if ".." in datasource_path.parts:
            message = "The geoms.datasource path should stay inside the config directory."
            raise ValueError(message)

        config_directory = os.path.realpath(str(config_file.parent))
        resolved_datasource = os.path.realpath(
            os.path.normpath(str(config_file.parent / datasource_path)),
        )
        if os.path.commonpath([config_directory, resolved_datasource]) != config_directory:
            message = "The geoms.datasource path should stay inside the config directory."
            raise ValueError(message)
        return resolved_datasource

    @staticmethod
    def _get_grid_destination_projection(
        grid_srs: str | None,
        grid_proj4_literal: str | None,
        fallback: pyproj.CRS | None,
    ) -> pyproj.CRS | None:
        """
        Build the destination CRS used to reproject the geometries to the grid.

        A CRS built from the proj4 literal of a Web Mercator grid (`+nadgrids=@null`) has no
        usable datum, then PROJ silently skips the datum shift of a source CRS built from its
        EPSG code (e.g. EPSG:2056), and the reprojected geometries are shifted by around 100
        meters. Build the destination from the grid SRS EPSG code when the proj4 literal is the
        standard one of that code.
        """
        if grid_proj4_literal is None:
            return fallback
        grid_epsg = TileGeneration._parse_epsg(grid_srs)
        if grid_epsg is not None and grid_proj4_literal == get_proj4_literal(grid_epsg):
            return pyproj.CRS.from_epsg(grid_epsg)
        return pyproj.CRS.from_proj4(grid_proj4_literal)

    @staticmethod
    def _load_geom_from_postgis(
        geom_source: configuration.LayerGeometry,
        layer_proj4_literal: str | None = None,
        grid_proj4_literal: str | None = None,
        grid_srs: str | None = None,
        layer_name: str | None = None,
    ) -> BaseGeometry:
        """Load one geometry from a PostGIS source."""
        source_projection_default = (
            pyproj.CRS.from_proj4(layer_proj4_literal) if layer_proj4_literal is not None else None
        )
        destination_projection = TileGeneration._get_grid_destination_projection(
            grid_srs,
            grid_proj4_literal,
            source_projection_default,
        )
        destination_srid = TileGeneration._parse_epsg(grid_srs)

        transformers_by_srid: dict[int | None, pyproj.Transformer] = {}

        connection = psycopg2.connect(geom_source["connection"])
        try:
            cursor = connection.cursor()
            try:
                sql = f"SELECT ST_AsBinary(geom), ST_SRID(geom) FROM (SELECT {geom_source['sql']}) AS g"  # nosec # noqa: S608
                _LOGGER.info("Execute SQL: %s.", sql)
                cursor.execute(sql)
                geom_list = []
                for geom_wkb, geom_srid in cursor.fetchall():
                    if geom_wkb is None:
                        continue

                    source_projection = source_projection_default
                    srid: int | None = None
                    if geom_srid is not None and int(geom_srid) > 0:
                        srid = int(geom_srid)
                        try:
                            source_projection = pyproj.CRS.from_epsg(srid)
                        except pyproj.exceptions.CRSError:
                            _LOGGER.warning(
                                "Unsupported geometry SRID '%s' on layer '%s', fallback to layer projection.",
                                srid,
                                layer_name or "-",
                            )
                            source_projection = source_projection_default
                            srid = None

                    geom_item = loads_wkb(bytes(geom_wkb))
                    if TileGeneration._needs_reprojection(
                        source_projection,
                        destination_projection,
                        source_srid=srid,
                        destination_srid=destination_srid,
                    ):
                        transformer = transformers_by_srid.get(srid)
                        if transformer is None:
                            assert source_projection is not None
                            assert destination_projection is not None
                            transformer = pyproj.Transformer.from_crs(
                                source_projection,
                                destination_projection,
                                always_xy=True,
                            )
                            transformers_by_srid[srid] = transformer
                        geom_item = shapely.ops.transform(transformer.transform, geom_item)

                    geom_list.append(geom_item)
            finally:
                cursor.close()
        finally:
            connection.close()
        return unary_union(geom_list) if geom_list else GeometryCollection()

    @staticmethod
    def _needs_reprojection(
        source_projection: pyproj.CRS | None,
        destination_projection: pyproj.CRS | None,
        source_srid: int | None = None,
        destination_srid: int | None = None,
    ) -> bool:
        """Tell if a reprojection is required between source and destination CRS."""
        if source_projection is None or destination_projection is None:
            return False

        if source_srid is not None and destination_srid is not None and source_srid == destination_srid:
            return False

        source_epsg = source_projection.to_epsg()
        destination_epsg = destination_projection.to_epsg()
        if source_epsg is not None and destination_epsg is not None and source_epsg == destination_epsg:
            return False

        return not source_projection.equals(destination_projection)

    @staticmethod
    def _parse_epsg(srs: str | None) -> int | None:
        if srs is None:
            return None
        if not srs.upper().startswith("EPSG:"):
            return None
        try:
            return int(srs.split(":", 1)[1])
        except ValueError:
            return None

    @staticmethod
    def _load_geom_from_datasource(
        config_file: Path,
        geom_source: configuration.LayerGeometry,
        layer_proj4_literal: str | None = None,
        grid_proj4_literal: str | None = None,
        layer_srs: str | None = None,
        grid_srs: str | None = None,
    ) -> BaseGeometry:
        """Load one geometry from a GDAL datasource."""
        datasource = TileGeneration._resolve_gdal_datasource(config_file, geom_source["datasource"])
        geometries = TileGeneration._read_ogr_geometries(datasource, geom_source.get("sql"))

        if not geometries:
            return GeometryCollection()

        geom = unary_union(geometries)

        source_projection = (
            pyproj.CRS.from_proj4(layer_proj4_literal) if layer_proj4_literal is not None else None
        )
        destination_projection = TileGeneration._get_grid_destination_projection(
            grid_srs,
            grid_proj4_literal,
            source_projection,
        )

        if TileGeneration._needs_reprojection(
            source_projection,
            destination_projection,
            source_srid=TileGeneration._parse_epsg(layer_srs),
            destination_srid=TileGeneration._parse_epsg(grid_srs),
        ):
            assert source_projection is not None
            assert destination_projection is not None
            transformer = pyproj.Transformer.from_crs(
                source_projection,
                destination_projection,
                always_xy=True,
            )
            geom = shapely.ops.transform(transformer.transform, geom)

        return geom

    @staticmethod
    def _read_ogr_geometries(datasource: str, sql: str | None) -> list[BaseGeometry]:
        """Read geometries from a GDAL datasource using OGR."""
        try:
            from osgeo import ogr
        except ModuleNotFoundError as exception:
            message = "Unable to load GDAL Python bindings (osgeo.ogr)."
            raise RuntimeError(message) from exception

        data_source = ogr.Open(datasource)
        if data_source is None:
            message = f"Unable to open GDAL datasource '{datasource}'."
            raise RuntimeError(message)

        layer = data_source.ExecuteSQL(sql) if sql is not None else data_source.GetLayer()
        if layer is None:
            message = f"Unable to read GDAL datasource '{datasource}'."
            raise RuntimeError(message)

        try:
            geometries = []
            for feature in layer:
                geometry = feature.GetGeometryRef()
                if geometry is not None:
                    geometries.append(shape(json.loads(geometry.ExportToJson())))
            return geometries
        finally:
            if sql is not None:
                data_source.ReleaseResultSet(layer)

    def _set_default_zoom_for_time(
        self,
        layer: configuration.Layer,
        resolutions: list[int | float],
    ) -> None:
        if self.options.time is None or self.options.zoom is not None:
            return
        if "min_resolution_seed" in layer:
            self.options.zoom = [resolutions.index(layer["min_resolution_seed"])]
        else:
            self.options.zoom = [len(resolutions) - 1]

    def _filter_zoom_outside_grid(
        self,
        resolutions: list[int | float],
        grid_name: str,
        layer_name: str,
    ) -> None:
        if self.options.zoom is None:
            return
        zoom_max = len(resolutions) - 1
        for zoom in self.options.zoom:
            if zoom > zoom_max:
                _LOGGER.warning(
                    "zoom %i is greater than the maximum zoom %i of grid %s of layer %s, ignored.",
                    zoom,
                    zoom_max,
                    grid_name,
                    layer_name,
                )
        self.options.zoom = [z for z in self.options.zoom if z <= zoom_max]

    def _apply_min_resolution_seed_filter(
        self,
        layer: configuration.Layer,
        resolutions: list[int | float],
        layer_name: str,
    ) -> None:
        if "min_resolution_seed" not in layer:
            return
        min_resolution_seed = layer["min_resolution_seed"]
        if self.options.zoom is None:
            self.options.zoom = [
                z for z, resolution in enumerate(resolutions) if resolution >= min_resolution_seed
            ]
            return
        for zoom in self.options.zoom:
            resolution = resolutions[zoom]
            if resolution < min_resolution_seed:
                _LOGGER.warning(
                    "zoom %i corresponds to resolution %s is smaller"
                    " than the 'min_resolution_seed' %s of layer %s, ignored.",
                    zoom,
                    resolution,
                    min_resolution_seed,
                    layer_name,
                )
        self.options.zoom = [z for z in self.options.zoom if resolutions[z] >= min_resolution_seed]

    def _resolve_grid_zooms(
        self,
        layer: configuration.Layer,
        resolutions: list[int | float],
        grid_name: str,
        layer_name: str,
    ) -> list[int]:
        self._set_default_zoom_for_time(layer, resolutions)
        self._filter_zoom_outside_grid(resolutions, grid_name, layer_name)
        self._apply_min_resolution_seed_filter(layer, resolutions, layer_name)
        if self.options.zoom is None:
            self.options.zoom = [z for z, _ in enumerate(resolutions)]
        return list(self.options.zoom)

    @staticmethod
    def _has_only_nan_bounds(bounds: tuple[float, float, float, float]) -> bool:
        return all(math.isnan(value) for value in bounds)

    def _get_sparse_grid_tilecoords(
        self,
        config: DatedConfig,
        layer_name: str,
        grid_name: str,
        layer: configuration.Layer,
        grid: configuration.Grid,
        geoms: dict[str | int, BaseGeometry],
        zooms: list[int],
        resolutions: list[int | float],
    ) -> Iterator[TileCoord]:
        meta_size = layer.get("meta_size", configuration.LAYER_META_SIZE_DEFAULT)
        px_buffer = layer.get("px_buffer", configuration.LAYER_PIXEL_BUFFER_DEFAULT)
        tilegrid = self.get_grid(config, get_grid_name(config, layer_name, grid_name))
        sparse_bounding_pyramid = SparseMetaTileBoundingPyramid(
            tilegrid=tilegrid,
            grid=grid,
            geoms=geoms,
            zooms=zooms,
            resolutions=resolutions,
            px_buffer=px_buffer,
        )
        return sparse_bounding_pyramid.metatilecoords(meta_size)

    def _get_default_grid_tilecoords(
        self,
        config: DatedConfig,
        layer_name: str,
        grid_name: str,
        layer: configuration.Layer,
        geoms: dict[str | int, BaseGeometry],
        zooms: list[int],
        resolutions: list[int | float],
    ) -> Iterable[TileCoord]:
        tilegrid = self.get_grid(config, get_grid_name(config, layer_name, grid_name))
        bounding_pyramid = BoundingPyramid(tilegrid=tilegrid)
        for zoom in zooms:
            if zoom not in geoms:
                continue
            extent = geoms[zoom].bounds
            if self._has_only_nan_bounds(extent):
                _LOGGER.warning("bounds empty for zoom %s", zoom)
                continue
            minx, miny, maxx, maxy = extent
            px_buffer = layer.get("px_buffer", configuration.LAYER_PIXEL_BUFFER_DEFAULT)
            m_buffer = px_buffer * resolutions[zoom]
            minx -= m_buffer
            miny -= m_buffer
            maxx += m_buffer
            maxy += m_buffer
            bounding_pyramid.add(
                tilegrid.tilecoord(
                    zoom,
                    max(minx, tilegrid.max_extent[0]),
                    max(miny, tilegrid.max_extent[1]),
                ),
            )
            bounding_pyramid.add(
                tilegrid.tilecoord(
                    zoom,
                    min(maxx, tilegrid.max_extent[2]),
                    min(maxy, tilegrid.max_extent[3]),
                ),
            )
        if layer["meta"]:
            return bounding_pyramid.metatilecoords(
                layer.get("meta_size", configuration.LAYER_META_SIZE_DEFAULT)
            )
        return bounding_pyramid

    def init_tilecoords(
        self,
        config: DatedConfig,
        layer_name: str,
        used_grid_name: str | None,
        sparse_meta_seed: bool = False,
    ) -> None:
        """Initialize the tilestream for the given layer."""
        if layer_name not in config.config.get("layers", {}):
            _LOGGER.warning("Layer %s not found in config %s", layer_name, config.file)
            return
        layer = config.config["layers"][layer_name]
        grid_names = get_grid_names(config, layer_name, used_grid_name)
        _LOGGER.debug(
            "Initialize tilecoords for layer %s with grids %s (%s)",
            layer_name,
            ", ".join(grid_names),
            used_grid_name or "-",
        )
        grid_tilecoords: dict[str, Iterable[TileCoord]] = {}
        for grid_name in grid_names:
            grid = get_grid_config(config, layer_name, grid_name)
            resolutions = grid["resolutions"]
            zooms = self._resolve_grid_zooms(layer, resolutions, grid_name, layer_name)
            geoms = self.get_geoms(config, layer_name, grid_name)

            if sparse_meta_seed and layer["meta"]:
                grid_tilecoords[grid_name] = self._get_sparse_grid_tilecoords(
                    config,
                    layer_name,
                    grid_name,
                    layer,
                    grid,
                    geoms,
                    zooms,
                    resolutions,
                )
                continue

            grid_tilecoords[grid_name] = self._get_default_grid_tilecoords(
                config,
                layer_name,
                grid_name,
                layer,
                geoms,
                zooms,
                resolutions,
            )
        self.set_tilecoords(config, grid_tilecoords, layer_name)

    @staticmethod
    async def _tilestream(
        grid_tilecoords: dict[str, Iterable[TileCoord]],
        default_metadata: dict[str, str],
        all_dimensions: list[dict[str, str]],
    ) -> AsyncIterator[Tile]:
        for grid_name, tilecoords in grid_tilecoords.items():
            for tilecoord in tilecoords:
                for dimensions in all_dimensions:
                    assert "grid" not in default_metadata, "grid should not be in default_metadata"
                    metadata = {
                        "grid": grid_name,
                    }
                    if default_metadata is not None:
                        metadata.update(default_metadata)
                    for k, v in dimensions.items():
                        metadata["dimension_" + k] = v
                    yield Tile(tilecoord, metadata=metadata)

    def set_tilecoords(
        self,
        config: DatedConfig,
        grid_tilecoords: dict[str, Iterable[TileCoord]],
        layer_name: str,
    ) -> None:
        """Set the tilestream for the given tilecoords."""
        if layer_name not in config.config.get("layers", {}):
            _LOGGER.warning("Layer %s not found in config %s", layer_name, config.file)
            return
        layer = config.config["layers"][layer_name]

        metadata = {"layer": layer_name, "config_file": str(config.file)}
        if hasattr(self.options, "job_id") and self.options.job_id:
            metadata["job_id"] = self.options.job_id
        if self.options.host is not None:
            metadata["host"] = self.options.host
        self.tilestream = self._tilestream(grid_tilecoords, metadata, self.get_all_dimensions(layer))

    def set_store(self, store: AsyncTileStore) -> None:
        """Set the store for the tilestream."""
        self.tilestream = store.list()

    def counter(self) -> "Count":
        """Count the number of generated tile."""
        count = Count()
        self.imap(count)
        return count

    def counter_size(self) -> "CountSize":
        """Count the number of generated tile and measure the total generated size."""
        count = CountSize()
        self.imap(count)
        return count

    async def process(self, name: str | None = None, key: str = "post_process") -> None:
        """Add a process to the tilestream."""
        gene = self

        async def get_process(config_file: Path, layer_name: str) -> Process | None:
            config = await gene.get_config(config_file)
            if layer_name not in config.config.get("layers", {}):
                _LOGGER.warning("Layer %s not found in config %s", layer_name, config_file)
                return None
            layer = config.config["layers"][layer_name]
            name_ = name
            if name_ is None:
                name_ = layer.get(key)  # type: ignore[assignment]
            if name_ is not None:
                return Process(config.config["process"][name_], self.options)
            return None

        self.imap(MultiAction(get_process))

    def get(self, store: AsyncTileStore, time_message: str | None = None) -> None:
        """Get the tiles from the store."""
        assert store is not None
        self.imap(store.get_one, time_message)

    def put(self, store: AsyncTileStore, time_message: str | None = None) -> None:
        """Put the tiles in the store."""
        assert store is not None

        async def put_internal(tile: Tile) -> Tile:
            await store.put_one(tile)
            return tile

        self.imap(put_internal, time_message)

    def delete(self, store: AsyncTileStore, time_message: str | None = None) -> None:
        """Delete the tiles from the store."""
        assert store is not None

        async def delete_internal(tile: Tile) -> Tile:
            await store.delete_one(tile)
            return tile

        self.imap(delete_internal, time_message)

    def imap(
        self,
        func: Callable[[Tile], Awaitable[Tile | None]],
        time_message: str | None = None,
    ) -> None:
        """Add a function to the tilestream."""
        assert func is not None

        class Func:
            """Function with an additional field used to names it in timing messages."""

            def __init__(
                self,
                func: Callable[[Tile], Awaitable[Tile | None]],
                time_message: str | None,
            ) -> None:
                self.func = func
                self.time_message = time_message

            async def __call__(self, tile: Tile) -> Tile | None:
                return await self.func(tile)

            def __str__(self) -> str:
                return f"Func: {self.func}"

            def __repr__(self) -> str:
                return f"Func: {self.func!r}"

        self.functions.append(Func(func, time_message))

    async def consume(self, test: int | None = None) -> None:
        """Consume the tilestream."""
        assert self.tilestream is not None

        test = self.options.test if test is None else test

        start = dt.datetime.now(tz=dt.UTC)

        run = Run(self, self.functions_metatiles, out=self.out)
        await run.init()

        if test is None:
            nb_tasks = settings.nb_tasks if self.multi_task else 1

            async def target() -> None:
                _LOGGER.debug("Start run")
                end = False
                while not end:
                    assert self.tilestream is not None
                    # Get the next tile with lock protection
                    async with self.tilestream_lock:
                        try:
                            tile = await anext(self.tilestream)
                        except StopAsyncIteration:
                            if not self.daemon:
                                end = True
                                break
                            # If we're in daemon mode, we should wait and try again
                            continue

                    host_token = _HOST_CONTEXT.set(tile.metadata.get("host"))
                    layer_token = _LAYER_CONTEXT.set(tile.metadata.get("layer"))
                    meta_tilecoord_token = _META_TILE_COORD_CONTEXT.set(str(tile.tilecoord))

                    try:
                        await run(tile)
                    except TooManyError:
                        _LOGGER.exception("Too many errors")
                        end = True
                    finally:
                        _HOST_CONTEXT.reset(host_token)
                        _LAYER_CONTEXT.reset(layer_token)
                        _META_TILE_COORD_CONTEXT.reset(meta_tilecoord_token)
                _LOGGER.debug("End run")

            tasks = [asyncio.create_task(target(), name=f"Run {i}") for i in range(nb_tasks)]
            await asyncio.gather(*tasks)

        else:
            for _ in range(test):
                await run(await anext(self.tilestream))

        self.error += run.error
        self.duration = dt.datetime.now(tz=dt.UTC) - start
        for ca in self._close_actions:
            ca()


class Count:
    """Count the number of generated tile."""

    def __init__(self) -> None:
        self.nb = 0
        self.lock = asyncio.Lock()

    async def __call__(self, tile: Tile | None = None) -> Tile | None:
        """Count the number of generated tile."""
        async with self.lock:
            self.nb += 1
        return tile

    def __str__(self) -> str:
        return f"Count: {self.nb}"

    def __repr__(self) -> str:
        return f"Count: {self.nb}"


class CountSize:
    """Count the number of generated tile and measure the total generated size."""

    def __init__(self) -> None:
        self.nb = 0
        self.size = 0
        self.lock = asyncio.Lock()

    async def __call__(self, tile: Tile | None = None) -> Tile | None:
        """Count the number of generated tile and measure the total generated size."""
        if tile and tile.data:
            async with self.lock:
                self.nb += 1
                self.size += len(tile.data)
        return tile

    def __str__(self) -> str:
        return f"CountSize: {self.nb} {self.size}"

    def __repr__(self) -> str:
        return f"CountSize: {self.nb} {self.size}"


class HashDropper:
    """
    Create a filter to remove the tiles data where they have the specified size and hash.

    Used to drop the empty tiles.

    The ``store`` is used to delete the empty tiles.
    """

    def __init__(
        self,
        size: int,
        hash_code: str,
        store: AsyncTileStore | None = None,
        queue_store: AsyncTileStore | None = None,
        count: Count | None = None,
    ) -> None:
        self.size = size
        self.hash_code = hash_code
        if re.fullmatch(r"[0-9a-fA-F]{40}", hash_code) is not None:
            # SHA-1 is deprecated but still accepted to not break the existing configurations,
            # it is progressively replaced by SHA-256
            self.algorithm: Literal["sha1", "sha256"] = "sha1"
        elif re.fullmatch(r"[0-9a-fA-F]{64}", hash_code) is not None:
            self.algorithm = "sha256"
        else:
            raise InvalidHashDropperConfigurationError(hash_code)
        self.hash_digest = bytes.fromhex(hash_code)
        self.store = store
        self.queue_store = queue_store
        self.count = count

    async def __call__(self, tile: Tile) -> Tile | None:
        """Drop the tile if the size and hash are the same as the specified ones."""
        assert tile.data
        if len(tile.data) != self.size:
            return tile
        digest = (
            sha1(tile.data).digest() if self.algorithm == "sha1" else sha256(tile.data).digest()  # noqa: S324
        )
        if digest != self.hash_digest:
            return tile
        if self.store is not None:
            if tile.tilecoord.n != 1:
                for tilecoord in tile.tilecoord:
                    await self.store.delete_one(Tile(tilecoord, metadata=tile.metadata))
            else:
                await self.store.delete_one(tile)
        _LOGGER.info("The tile %s %s is dropped", tile.tilecoord, tile.formated_metadata)
        if hasattr(tile, "metatile"):
            metatile: Tile = tile.metatile
            metatile.elapsed_togenerate -= 1  # type: ignore[attr-defined]
            if metatile.elapsed_togenerate == 0 and self.queue_store is not None:  # type: ignore[attr-defined]
                await self.queue_store.delete_one(metatile)
        elif self.queue_store is not None:
            await self.queue_store.delete_one(tile)
        tile.queue_acked = True  # type: ignore[attr-defined]

        if self.count:
            await self.count()

        return None


@dataclass
class _DatedAction:
    """Dated action."""

    mtime: float
    checked_at: float
    action: Callable[[Tile], Awaitable[Tile | None]]


class MultiAction:
    """
    Used to perform an action based on the tile's layer name.

    E.g a HashDropper or Process
    """

    def __init__(
        self,
        get_action: Callable[[Path, str], Awaitable[Callable[[Tile], Awaitable[Tile | None]] | None]],
    ) -> None:
        self.get_action = get_action
        self.actions: dict[tuple[Path, str], _DatedAction] = {}
        self._cache_ttl_seconds = 10.0

    async def _get_action(
        self,
        config_file: Path,
        layer: str,
    ) -> Callable[[Tile], Awaitable[Tile | None]] | None:
        """Get the action based on the tile's layer name."""
        now = time.monotonic()
        action = self.actions.get((config_file, layer))
        if action is None or now - action.checked_at >= self._cache_ttl_seconds:
            if not await config_file.exists():
                _LOGGER.warning("Config file %s does not exist", config_file)
                self.actions.pop((config_file, layer), None)
                return None

            config_stat = await config_file.stat()
            mtime = config_stat.st_mtime

            if action is None or action.mtime != mtime:
                action_item = await self.get_action(config_file, layer)
                if action_item is not None:
                    action = _DatedAction(mtime, now, action_item)
                    self.actions[(config_file, layer)] = action
                else:
                    self.actions.pop((config_file, layer), None)
                    return None
            else:
                action.checked_at = now
        return action.action

    async def __call__(self, tile: Tile) -> Tile | None:
        """Run the action."""
        layer = tile.metadata["layer"]
        config_file = Path(tile.metadata["config_file"])
        action = await self._get_action(config_file, layer)
        if action:
            _LOGGER.debug("[%s] Run action %s.", tile.tilecoord, action)
            return await action(tile)
        return tile

    def __str__(self) -> str:
        """Return a string representation of the object."""
        actions = {str(action.action) for action in self.actions.values()}
        keys = {f"{config_file}:{layer}" for config_file, layer in self.actions}
        return f"{self.__class__.__name__}({', '.join(actions)} - {', '.join(keys)})"

    def __repr__(self) -> str:
        """Return a string representation of the object."""
        actions = {repr(action.action) for action in self.actions.values()}
        keys = {f"{config_file}:{layer}" for config_file, layer in self.actions}
        return f"{self.__class__.__name__}({', '.join(actions)} - {', '.join(keys)})"


class HashLogger:
    """Log the tile size and hash."""

    def __init__(self, block: str, out: IO[str] | None) -> None:
        self.block = block
        self.out = out

    async def __call__(self, tile: Tile) -> Tile:
        """Log the tile size and hash."""
        ref = None
        try:
            assert tile.data
            image = Image.open(BytesIO(tile.data))
        except OSError as ex:
            assert tile.data
            _LOGGER.error("%s: %s", str(ex), tile.data)  # noqa: TRY400
            raise
        rgba_image = image.convert("RGBA")
        pixels = memoryview(rgba_image.tobytes())
        for index in range(0, len(pixels), 4):
            alpha = pixels[index + 3]
            normalized_px = (
                (0, 0, 0, 0) if alpha == 0 else (pixels[index], pixels[index + 1], pixels[index + 2], alpha)
            )
            if ref is None:
                ref = normalized_px
            elif normalized_px != ref:
                print("Error: image is not uniform.", file=self.out)
                _LOGGER.debug("Error: image is not uniform.")
                sys.exit(1)

        assert tile.data
        print(
            f"""Tile: {tile.tilecoord} {tile.formated_metadata}
    {self.block}:
        size: {len(tile.data)}
        hash: {sha256(tile.data).hexdigest()}
        sha1-hash: {sha1(tile.data).hexdigest()}""",  # noqa: S324
            file=self.out,
        )
        return tile


class LocalProcessFilter:
    """
    Drop the tiles (coordinate) that shouldn't be generated in this process.

    Process 1: process tiles 0 of 3
    Process 2: process tiles 1 of 3
    Process 3: process tiles 2 of 3
    """

    def __init__(self, nb_process: int, process_nb: int) -> None:
        self.nb_process = nb_process
        self.process_nb = int(process_nb)

    def filter(self, tilecoord: TileCoord) -> bool:
        """Filter the tilecoord."""
        nb = round(tilecoord.z + tilecoord.x / tilecoord.n + tilecoord.y / tilecoord.n)
        return nb % self.nb_process == self.process_nb

    async def __call__(self, tile: Tile) -> Tile | None:
        """Filter the tile."""
        return tile if self.filter(tile.tilecoord) else None


class IntersectGeometryFilter:
    """Drop the tiles (coordinates) it she didn't intersect the configured geom."""

    def __init__(
        self,
        gene: TileGeneration,
    ) -> None:
        self.gene = gene

    def filter_tilecoord(
        self,
        config: DatedConfig,
        tilecoord: TileCoord,
        layer_name: str,
        grid_name: str,
        host: str | None = None,
    ) -> bool:
        """Filter the tilecoord."""
        if layer_name not in config.config.get("layers", {}):
            _LOGGER.warning("Layer %s not found in config %s", layer_name, config.file)
            return True
        layer = config.config["layers"][layer_name]
        if not layer.get("geom_filter", configuration.LAYER_GEOMETRY_FILTER_DEFAULT):
            return True
        grid = config.config["grids"][grid_name]
        tile_grid = self.gene.get_grid(config, grid_name)
        px_buffer = (
            layer.get("px_buffer", configuration.LAYER_PIXEL_BUFFER_DEFAULT)
            + layer.get("meta_buffer", configuration.LAYER_META_BUFFER_DEFAULT)
            if layer["meta"]
            else 0
        )
        geoms = self.gene.get_geoms(config, layer_name, grid_name, host=host)
        return self.bbox_polygon(  # type: ignore[no-any-return]
            tile_grid.extent(tilecoord, grid["resolutions"][tilecoord.z] * px_buffer),
        ).intersects(geoms[tilecoord.z])

    async def __call__(self, tile: Tile) -> Tile | None:
        """Filter the tile on a geometry."""
        return (
            tile
            if self.filter_tilecoord(
                await self.gene.get_tile_config(tile),
                tile.tilecoord,
                tile.metadata["layer"],
                tile.metadata["grid"],
            )
            else None
        )

    @staticmethod
    def bbox_polygon(bbox: tuple[float, float, float, float]) -> Polygon:
        """Create a polygon from a bbox."""
        return Polygon(
            (
                (bbox[0], bbox[1]),
                (bbox[0], bbox[3]),
                (bbox[2], bbox[3]),
                (bbox[2], bbox[1]),
            ),
        )


class DropEmpty:
    """Create a filter for dropping all tiles with errors."""

    def __init__(self, gene: TileGeneration) -> None:
        self.gene = gene

    async def __call__(self, tile: Tile) -> Tile | None:
        """Filter the enpty tile."""
        config = await self.gene.get_tile_config(tile)
        if not tile or not tile.data:
            _LOGGER.error(
                "The tile: %s%s is empty",
                tile.tilecoord if tile else "not defined",
                " " + tile.formated_metadata if tile else "",
            )
            if "error_file" in config.config["generation"] and tile:
                await self.gene.log_tiles_error(tile=tile, message="The tile is empty")
            return None
        return tile


def quote(arg: str) -> str:
    """Add some quote and escape to pass the argument to an externa command."""
    if " " in arg or "'" in arg or '"' in arg:
        if "'" in arg:
            if '"' in arg:
                formatted_arg = arg.replace("'", "\\'")
                return f"'{formatted_arg}'"
            return f'"{arg}"'
        return f"'{arg}'"
    if arg == "":
        return "''"
    return arg


def parse_tilecoord(string_representation: str) -> TileCoord:
    """Parce the tile coordinates (z/x/y => TileCoord object)."""
    parts = string_representation.split(":")
    coords = [int(v) for v in parts[0].split("/")]
    if len(coords) != 3:
        message = "Wrong number of coordinates"
        raise ValueError(message)
    z, x, y = coords
    if len(parts) == 1:
        tilecoord = TileCoord(z, x, y)
    elif len(parts) == 2:
        meta = parts[1].split("/")
        if len(meta) != 2:
            message = "No one '/' in meta coordinates"
            raise ValueError(message)
        tilecoord = TileCoord(z, x, y, int(meta[0]))
    else:
        message = "More than on ':' in the tilecoord"
        raise ValueError(message)
    return tilecoord


class Process:
    """Process a tile throw an external command."""

    def __init__(self, config: configuration.ProcessCommand, options: Namespace) -> None:
        self.config = config
        self.options: list[Literal["verbose", "debug", "quiet", "default"]] = []
        if options.verbose:
            self.options.append("verbose")
        if options.debug:
            self.options.append("debug")
        if options.quiet:
            self.options.append("quiet")
        if not self.options:
            self.options.append("default")

    async def __call__(self, tile: Tile) -> Tile | None:
        """Process the tile."""
        if tile and tile.data:
            fd_in, name_in = tempfile.mkstemp()
            name_in_path = Path(name_in)
            async with await name_in_path.open("wb") as file_in:
                await file_in.write(tile.data)

            for cmd in self.config:
                args = [cmd["arg"][option] for option in self.options if option in cmd["arg"]]

                if cmd.get("need_out", configuration.NEED_OUT_DEFAULT):
                    fd_out, name_out = tempfile.mkstemp()
                    name_out_path = Path(name_out)
                    await name_out_path.unlink()
                else:
                    name_out = name_in

                command = cmd["cmd"] % {
                    "in": name_in,
                    "out": name_out,
                    "args": " ".join(args),
                    "x": tile.tilecoord.x,
                    "y": tile.tilecoord.y,
                    "z": tile.tilecoord.z,
                }
                commands = command.split(";")
                for command in commands:
                    command_split = shlex.split(command)
                    if command_split[0] not in _ALLOWED_COMMANDS:
                        _LOGGER.error("Command '%s' not allowed", command_split[0])
                        tile.error = f"Command '{command}' not allowed"
                        tile.data = None
                        return tile
                    _LOGGER.debug("[%s] process: %s", tile.tilecoord, command)
                    result = await asyncio.create_subprocess_exec(  # pylint: disable=subprocess-run-check
                        *command_split,
                        stdout=asyncio.subprocess.PIPE,
                        stderr=asyncio.subprocess.PIPE,
                    )
                    stdout, stderr = await result.communicate()
                    if result.returncode != 0:
                        tile.error = (
                            f"Command '{command}' on tile {tile.tilecoord} "
                            f"return error code {result.returncode}:\n{stderr.decode()}\n{stdout.decode()}"
                        )
                        tile.data = None
                        return tile

                if cmd.get("need_out", configuration.NEED_OUT_DEFAULT):
                    os.close(fd_in)
                    await name_in_path.unlink()
                    name_in = name_out
                    name_in_path = Path(name_in)
                    fd_in = fd_out

            async with await name_in_path.open("rb") as file_out:
                tile.data = await file_out.read()
            os.close(fd_in)
            await name_in_path.unlink()

        return tile

    def __str__(self) -> str:
        return f"{self.__class__.__name__}({', '.join(self.options)} - {self.config})"

    def __repr__(self) -> str:
        return self.__str__()


class TilesFileStore(AsyncTileStore):
    """Load tiles to be generate from a file."""

    def __init__(self, tiles_file: Path) -> None:
        super().__init__()
        self.tiles_file_path = tiles_file

    async def list(self) -> AsyncIterator[Tile]:
        """List the tiles."""
        async with await self.tiles_file_path.open(encoding="utf-8") as tiles_file:
            while True:
                line = await tiles_file.readline()
                if not line:
                    return
                line = line.split("#")[0].strip()
                if line != "":
                    splitted_line = line.split(" ")
                    try:
                        tilecoord = parse_tilecoord(splitted_line[0])
                    except ValueError as e:
                        _LOGGER.exception(
                            "A tile '%s' is not in the format 'z/x/y' or z/x/y:+n/+n\n%s",
                            line,
                            repr(e),  # noqa: TRY401
                        )
                        continue

                    yield Tile(
                        tilecoord,
                        metadata=dict([cast("tuple[str, str]", e.split("=")) for e in splitted_line[1:]]),
                    )

    async def get_one(self, tile: Tile) -> Tile | None:
        """Get the tile."""
        raise NotImplementedError

    async def put_one(self, tile: Tile) -> Tile:
        """Put the tile."""
        raise NotImplementedError

    async def delete_one(self, tile: Tile) -> Tile:
        """Delete the tile."""
        raise NotImplementedError


def _await_message(_: Any) -> bool:
    try:
        # Just sleep, the SQSTileStore will try again after that...
        time.sleep(10)
    except KeyboardInterrupt as e:
        raise StopAsyncIteration from e  # pylint: disable=raise-missing-from
    else:
        return False


async def get_queue_store(config: DatedConfig, daemon: bool) -> TimedTileStoreWrapper:
    """Get the quue tile store."""
    queue_store = config.config.get("queue_store", configuration.QUEUE_STORE_DEFAULT)

    if queue_store == "postgresql":
        # Create a postgreSQL queue
        from tilecloud_chain.store.postgresql import (  # pylint: disable=import-outside-toplevel
            get_postgresql_queue_store,
        )

        return TimedTileStoreWrapper(
            await get_postgresql_queue_store(config),
            store_name="postgresql",
        )
    if queue_store == "redis":
        # Create a Redis queue
        conf = config.config.get("redis", {})
        tilestore_kwargs: dict[str, Any] = {
            "name": settings.redis.queue or conf.get("queue", configuration.REDIS_QUEUE_DEFAULT),
            "stop_if_empty": not daemon,
            "timeout": (
                settings.redis.timeout.total_seconds()
                if settings.redis.timeout is not None
                else conf.get("timeout", configuration.TIMEOUT_DEFAULT)
            ),
            "pending_timeout": conf.get("pending_timeout", configuration.PENDING_TIMEOUT_DEFAULT),
            "max_retries": conf.get("max_retries", configuration.MAX_RETRIES_DEFAULT),
            "max_errors_age": conf.get("max_errors_age", configuration.MAX_ERRORS_AGE_DEFAULT),
            "max_errors_nb": conf.get("max_errors_nb", configuration.MAX_ERRORS_NUMBER_DEFAULT),
            "connection_kwargs": conf.get("connection_kwargs", {}),
            "sentinel_kwargs": conf.get("sentinel_kwargs"),
        }
        socket_timeout = settings.redis.socket_timeout or conf.get("socket_timeout")
        if socket_timeout is not None:
            tilestore_kwargs["connection_kwargs"]["socket_timeout"] = (
                socket_timeout.total_seconds()
                if isinstance(socket_timeout, dt.timedelta)
                else int(socket_timeout)
            )
        db = settings.redis.db if settings.redis.db is not None else conf.get("db")
        if db is not None:
            tilestore_kwargs["connection_kwargs"]["db"] = db
        url = settings.redis.url or conf.get("url")
        if url is not None:
            tilestore_kwargs["url"] = url
        else:
            sentinels: list[tuple[str, int]] = []
            if settings.redis.sentinels:
                sentinels = [
                    (host, int(port))
                    for host, port in (s.split(":") for s in settings.redis.sentinels.split(","))
                ]
            elif "sentinels" in conf:
                sentinels = [(host, int(port)) for host, port in conf["sentinels"]]

            tilestore_kwargs["sentinels"] = sentinels
            tilestore_kwargs["service_name"] = (
                settings.redis.sentinel_service_name
                or settings.redis.service_name
                or conf.get(
                    "service_name",
                    configuration.SERVICE_NAME_DEFAULT,
                )
            )
        if "pending_count" in conf:
            tilestore_kwargs["pending_count"] = conf["pending_count"]
        if "pending_max_count" in conf:
            tilestore_kwargs["pending_max_count"] = conf["pending_max_count"]
        return TimedTileStoreWrapper(TileStoreWrapper(RedisTileStore(**tilestore_kwargs)), store_name="redis")
    if queue_store == "sqs":
        # Create a SQS queue
        return TimedTileStoreWrapper(
            TileStoreWrapper(
                SQSTileStore(
                    _get_sqs_queue(config),
                    on_empty=_await_message if daemon else _maybe_stop,
                ),
            ),
            store_name="SQS",
        )
    raise NotImplementedError(f"Unknown queue store: {queue_store}")


def _get_sqs_queue(config: DatedConfig) -> "botocore.client.SQS":
    if "sqs" not in config.config:
        sys.exit("The config hasn't any configured queue")
    sqs = boto3.resource("sqs", region_name=config.config["sqs"].get("region", "eu-west-1"))
    return sqs.get_queue_by_name(QueueName=config.config["sqs"]["queue"])
