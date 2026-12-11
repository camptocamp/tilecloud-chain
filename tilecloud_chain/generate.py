# Copyright (c) 2026 by Camptocamp
"""Generate the tiles, generate the queue, ..."""

import asyncio
import datetime as dt
import gc
import logging
import os
import random
import signal
import socket
import sys
from argparse import ArgumentParser, Namespace
from collections.abc import Awaitable, Callable
from getpass import getuser
from typing import IO, cast

import aiobotocore.session
import objgraph
import prometheus_client
import tilecloud.filter.error
from anyio import Path
from c2casgiutils.config import settings as c2c_settings
from tilecloud import Tile, TileCoord
from tilecloud.filter.logger import Logger
from tilecloud.layout.wms import WMSTileLayout

import tilecloud_chain
from tilecloud_chain import (
    WMS_RESERVED_PARAMS,
    Count,
    CountSize,
    HashDropper,
    HashLogger,
    LocalProcessFilter,
    MultiAction,
    TileGeneration,
    TilesFileStore,
    add_common_options,
    configuration,
    get_grid_config,
    get_queue_store,
    parse_tilecoord,
    quote,
)
from tilecloud_chain.database_logger import DatabaseLogger, DatabaseLoggerCommon, DatabaseLoggerInit
from tilecloud_chain.format import default_int, duration_format, size_format
from tilecloud_chain.multitilestore import MultiTileStore
from tilecloud_chain.settings import settings
from tilecloud_chain.store import AsyncTileStore, CallWrapper
from tilecloud_chain.store.url import URLTileStore
from tilecloud_chain.timedtilestore import TimedTileStoreWrapper

_LOGGER = logging.getLogger(__name__)


async def _objgraph(tile: Tile) -> Tile:
    """Log the objgraph."""
    for generation in range(3):
        gc.collect(generation)
    values = [
        f"{name}: {number} {diff}"
        for name, number, diff in objgraph.growth(
            limit=settings.objgraph_limit,
        )
    ]
    if values:
        _LOGGER.debug("Objgraph growth in queue:\n%s", "\n".join(values))
    return tile


class Generate:
    """Generate the tiles, generate the queue, ..."""

    def __init__(
        self,
        options: Namespace,
        gene: TileGeneration,
        out: IO[str] | None,
    ) -> None:
        self._count_meta_tiles: Count | None = None
        self._count_metatiles_dropped: Count | None = None
        self._count_tiles: Count | None = None
        self._count_tiles_dropped: Count | None = None
        self._count_tiles_stored: CountSize | None = None
        self._queue_tilestore: AsyncTileStore | None = None
        self._cache_tilestore: AsyncTileStore | None = None
        self._database_loggers: list[DatabaseLoggerCommon] = []
        self._options = options
        self._gene = gene
        self.out = out

        if getattr(self._options, "get_hash", None) is not None:
            self._options.role = "hash"
            self._options.test = 1

        if getattr(self._options, "tiles", None) is not None:
            self._options.role = "slave"

    async def init(self, server: bool = False) -> None:
        """Initialize the generation."""
        await self._generate_init()
        if self._options.role != "master" and not server:
            await self._generate_tiles()

    async def gene(self, layer_name: str | None = None) -> None:
        """Generate the tiles."""
        if self._count_tiles is not None:
            self._count_tiles.nb = 0
        if self._count_tiles_dropped is not None:
            self._count_tiles_dropped.nb = 0
        if self._count_tiles_stored is not None:
            self._count_tiles_stored.nb = 0
            self._count_tiles_stored.size = 0
        if self._count_meta_tiles is not None:
            self._count_meta_tiles.nb = 0
        if self._count_metatiles_dropped is not None:
            self._count_metatiles_dropped.nb = 0
        self._gene.error = 0

        if self._options.role != "slave" and not self._options.get_hash and not self._options.get_bbox:
            assert layer_name
            await self._gene.create_log_tiles_error(layer_name)

        if self._options.role != "slave" or self._options.tiles:
            await self._generate_queue(layer_name)

        if settings.objgraph_gene:
            self._gene.imap(_objgraph)

        await self.generate_consume()
        await self.generate_resume(layer_name)
        for database_logger in self._database_loggers:
            await database_logger.close()

    async def _generate_init(self) -> None:
        if self._options.role != "server":
            self._count_metatiles_dropped = Count()
            self._count_tiles = Count()
            self._count_tiles_dropped = Count()

        if self._options.role in ("master", "slave") and not self._options.tiles:
            main_config = await self._gene.get_main_config()
            self._queue_tilestore = await get_queue_store(main_config, self._options.daemon)
            if self._options.role == "master":
                self._gene.init(self._queue_tilestore, daemon=self._options.daemon)

        if self._options.role in ("local", "master"):
            self._gene.add_geom_filter()

        main_config = await self._gene.get_main_config()
        if self._options.role in ("local", "master") and "logging" in main_config.config:
            database_logger = DatabaseLoggerInit(
                main_config.config["logging"],
                self._options is not None and self._options.daemon,
            )
            self._database_loggers.append(database_logger)
            self._gene.imap(database_logger)

        if self._options.local_process_number is not None:
            await self.add_local_process_filter()

        # At this stage, the tilestream contains metatiles that intersect geometry
        self._gene.add_logger()

        if self._options.role == "master":
            assert self._queue_tilestore is not None
            # Put the metatiles into the SQS or Redis queue
            self._gene.put(self._queue_tilestore)
            self._count_tiles = self._gene.counter()

        if self._options.role in ("local", "slave"):
            self._cache_tilestore = self._gene.get_tilesstore(self._options.cache)
            assert self._cache_tilestore is not None

    async def add_local_process_filter(self) -> None:
        """Add the local process filter to the gene."""
        main_config = await self._gene.get_main_config()
        self._gene.imap(
            LocalProcessFilter(
                main_config.config["generation"].get("number_process", configuration.NUMBER_PROCESS_DEFAULT),
                self._options.local_process_number,
            ),
        )

    async def _generate_queue(self, layer_name: str | None) -> None:
        if self._options.tiles:
            self._gene.set_store(TilesFileStore(self._options.tiles))
            return

        assert layer_name is not None
        assert self._gene.config_file is not None
        config = await self._gene.get_config(self._gene.config_file)
        if layer_name not in config.config.get("layers", {}):
            msg = f"Layer '{layer_name}' not found in the configuration file '{self._gene.config_file}'"
            _LOGGER.warning(msg)
            if self.out:
                self.out.write(msg + "\n")
            sys.exit(1)
        layer = config.config["layers"][layer_name]

        if self._options.get_bbox:
            try:
                tilecoord = parse_tilecoord(self._options.get_bbox)
                grid_name = tilecloud_chain.get_grid_name(config, layer_name, self._options.grid)
                bounds = default_int(self._gene.get_grid(config, grid_name).extent(tilecoord))
                print(f"Tile bounds: [{','.join([str(b) for b in bounds])}]", file=self.out)
                sys.exit()
            except ValueError:
                msg = f"Tile '{self._options.get_bbox}' is not in the format 'z/x/y' or z/x/y:+n/+n"
                _LOGGER.exception(msg)
                if self.out:
                    self.out.write(msg + "\n")
                sys.exit(1)

        if self._options.tile:
            try:
                tilecoord = parse_tilecoord(self._options.tile)
                grid_name = tilecloud_chain.get_grid_name(config, layer_name, self._options.grid)
                self._gene.set_tilecoords(config, {grid_name: [tilecoord]}, layer_name)
            except ValueError:
                msg = f"Tile '{self._options.tile}' is not in the format 'z/x/y' or z/x/y:+n/+n"
                _LOGGER.exception(msg)
                if self.out:
                    self.out.write(msg + "\n")
                sys.exit(1)
            return

        if self._options.role in ("local", "master"):
            # Generate a stream of metatiles
            self._gene.init_tilecoords(
                config,
                layer_name,
                self._options.grid,
                sparse_meta_seed=self._options.role == "master",
            )

        elif self._options.role == "hash":
            if layer_name not in config.config.get("layers", {}):
                msg = f"Layer '{layer_name}' not found in the configuration file '{self._gene.config_file}'"
                _LOGGER.warning(msg)
                if self.out:
                    self.out.write(msg + "\n")
                sys.exit(1)
            layer = config.config["layers"][layer_name]
            try:
                z, x, y = (int(v) for v in self._options.get_hash.split("/"))
                if layer.get("meta"):
                    grid_name = tilecloud_chain.get_grid_name(config, layer_name, self._options.grid)
                    self._gene.set_tilecoords(
                        config,
                        {
                            grid_name: [
                                TileCoord(
                                    z,
                                    x,
                                    y,
                                    layer.get("meta_size", configuration.LAYER_META_SIZE_DEFAULT),
                                ),
                            ],
                        },
                        layer_name,
                    )
                else:
                    grid_name = tilecloud_chain.get_grid_name(config, layer_name, self._options.grid)
                    self._gene.set_tilecoords(config, {grid_name: [TileCoord(z, x, y)]}, layer_name)
            except ValueError:
                _LOGGER.exception("Tile '%s' is not in the format 'z/x/y'", self._options.get_hash)
                sys.exit(1)

    async def _generate_tiles(self) -> None:
        # Get main config once and reuse it
        main_config = await self._gene.get_main_config()

        if self._options.role in ("slave") and not self._options.tiles:
            assert self._queue_tilestore is not None
            # Get the meta tiles from the SQS/Redis queue
            self._gene.set_store(self._queue_tilestore)

            async def _layer_filter(tile: Tile) -> Tile | None:
                if "layer" in tile.metadata:
                    return tile
                return None

            self._gene.imap(_layer_filter)

        if self._options.role != "server":
            self._count_meta_tiles = self._gene.counter()

        self._gene.get(MultiTileStore(TilestoreGetter(self)), "Get tile")

        main_config = await self._gene.get_main_config()
        if self._options.role in ("local", "slave") and "logging" in main_config.config:
            database_logger = DatabaseLogger(
                main_config.config["logging"],
                self._options is not None and self._options.daemon,
            )
            self._database_loggers.append(database_logger)
            self._gene.imap(database_logger)
            self._gene.init(
                (self._queue_tilestore if "error_file" in main_config.config["generation"] else None),
                self._options.daemon,
            )
        else:
            self._gene.init(self._queue_tilestore, daemon=self._options.daemon)

        if self._options.role == "hash":
            self._gene.imap(HashLogger("empty_metatile_detection", self.out))
        elif not self._options.near:
            assert self._count_metatiles_dropped is not None
            self._gene.imap(
                MultiAction(HashDropperGetter(self, meta=True, count=self._count_metatiles_dropped)),
            )

        async def add_elapsed_togenerate(metatile: Tile) -> Tile | None:
            if metatile is not None:
                metatile.elapsed_togenerate = metatile.tilecoord.n**2  # type: ignore[attr-defined]
                return metatile
            return None

        self._gene.imap(add_elapsed_togenerate)

        # Split the metatile image into individual tiles
        await self._gene.add_metatile_splitter()
        self._gene.imap(CallWrapper(Logger(_LOGGER, logging.INFO, "%(tilecoord)s, %(formated_metadata)s")))

        if self._count_tiles is not None:
            self._gene.imap(self._count_tiles)

        await self._gene.process(key="pre_hash_post_process")

        if self._options.role == "hash":
            self._gene.imap(HashLogger("empty_tile_detection", self.out))
        elif not self._options.near:
            assert self._count_tiles_dropped is not None
            self._gene.imap(MultiAction(HashDropperGetter(self, meta=False, count=self._count_tiles_dropped)))

        if self._options.role != "server":
            await self._gene.process()

        if self._options.role in ("local", "slave"):
            self._count_tiles_stored = self._gene.counter_size()

            if self._options.time:

                async def log_size(tile: Tile) -> Tile:
                    assert tile.data is not None
                    sys.stdout.write(f"size: {len(tile.data)}\n")
                    return tile

                self._gene.imap(log_size)

            assert self._cache_tilestore is not None
            self._gene.put(self._cache_tilestore, "Store the tile")

        if self._options.role == "slave" and not self._options.tiles:

            async def delete_from_store(tile: Tile) -> Tile:
                assert self._queue_tilestore is not None
                if hasattr(tile, "metatile"):
                    metatile: Tile = tile.metatile
                    metatile.elapsed_togenerate -= 1  # type: ignore[attr-defined]
                    if metatile.elapsed_togenerate == 0:  # type: ignore[attr-defined]
                        await self._queue_tilestore.delete_one(metatile)
                else:
                    await self._queue_tilestore.delete_one(tile)
                return tile

            self._gene.imap(delete_from_store)

        if self._options.role in ("local", "slave") and "logging" in main_config.config:
            database_logger = DatabaseLogger(
                main_config.config["logging"],
                self._options is not None and self._options.daemon,
            )
            self._database_loggers.append(database_logger)
            self._gene.imap(database_logger)
        self._gene.init(self._queue_tilestore, daemon=self._options.daemon)

    async def generate_consume(self) -> None:
        """Consume the tiles and log the time if needed."""
        if self._options.time is not None:
            options = self._options

            class LogTime:
                """Log the generation time."""

                n = 0
                t1 = None

                async def __call__(self, tile: Tile) -> Tile:
                    self.n += 1
                    assert options.time
                    if self.n == options.time:
                        self.t1 = dt.datetime.now(tz=dt.UTC)
                    elif self.n == 2 * options.time:
                        t2 = dt.datetime.now(tz=dt.UTC)
                        assert self.t1
                        duration = (t2 - self.t1) / options.time
                        time = (
                            duration.days * 24 * 3600 + duration.seconds
                        ) * 1000000 + duration.microseconds
                        sys.stdout.write(f"time: {time}\n")
                    return tile

            self._gene.imap(LogTime())

            await self._gene.consume(self._options.time * 3)
        else:
            await self._gene.consume()

    async def generate_resume(self, layer_name: str | None) -> None:
        """Generate the resume message and close the tilestore connection."""
        config = (
            await self._gene.get_config(self._gene.config_file)
            if self._gene.config_file is not None
            else None
        )
        if self._options.time is None:
            layer = None
            if layer_name is not None:
                assert config is not None
                if layer_name not in config.config.get("layers", {}):
                    msg = (
                        f"Layer '{layer_name}' not found in the configuration file '{self._gene.config_file}'"
                    )
                    _LOGGER.warning(msg)
                    if self.out:
                        self.out.write(msg + "\n")
                    sys.exit(1)
                layer = config.config["layers"][layer_name]
                all_dimensions = self._gene.get_all_dimensions(layer)
                formatted_dimensions = " - ".join(
                    [", ".join(["=".join(d) for d in dimensions.items()]) for dimensions in all_dimensions],
                )
                suffix = (
                    ""
                    if ((len(all_dimensions) == 1 and len(all_dimensions[0]) == 0) or layer["type"] != "wms")
                    else f" ({formatted_dimensions})"
                )
                message = [f"The tile generation of layer '{layer_name}{suffix}' is finish"]
            else:
                message = ["The tile generation is finish"]
            if self._options.role == "master":
                assert self._count_tiles
                message.append(f"Nb of generated jobs: {self._count_tiles.nb}")
            elif layer.get("meta") if layer is not None else self._options.role == "slave":
                assert self._count_meta_tiles is not None
                assert self._count_metatiles_dropped is not None
                message += [
                    f"Nb generated metatiles: {self._count_meta_tiles.nb}",
                    f"Nb metatiles dropped: {self._count_metatiles_dropped.nb}",
                ]

            if self._options.role != "master":
                assert self._count_tiles is not None
                assert self._count_tiles_dropped is not None
                message += [
                    f"Nb generated tiles: {self._count_tiles.nb}",
                    f"Nb tiles dropped: {self._count_tiles_dropped.nb}",
                ]
                if self._options.role in ("local", "slave"):
                    assert self._count_tiles_stored is not None
                    assert self._count_tiles is not None
                    message += [
                        f"Nb tiles stored: {self._count_tiles_stored.nb}",
                        f"Nb tiles in error: {self._gene.error}",
                        f"Total time: {duration_format(self._gene.duration)}",
                    ]
                    if self._count_tiles_stored.nb != 0:
                        message.append(f"Total size: {size_format(self._count_tiles_stored.size)}")
                    if self._count_tiles.nb != 0:
                        message.append(
                            "Time per tile: "
                            f"{(self._gene.duration / self._count_tiles.nb * 1000).seconds:0.0f} ms",
                        )
                    if self._count_tiles_stored.nb != 0:
                        message.append(
                            "Size per tile: "
                            f"{self._count_tiles_stored.size / self._count_tiles_stored.nb:0.0f} o",
                        )

            if not self._options.quiet and self._options.role in ("local", "slave", "master") and message:
                print("\n".join(message) + "\n", file=self.out)

        if self._cache_tilestore is not None and hasattr(self._cache_tilestore, "connection"):
            self._cache_tilestore.connection.close()

        if (
            self._options.role != "hash"
            and self._options.time is None
            and config is not None
            and "sns" in config.config
        ):
            sns_message = [message[0]]
            sns_message += [
                f"Layer: {layer_name if layer_name is not None else '(All layers)'}",
                f"Role: {self._options.role}",
                f"Host: {socket.getfqdn()}",
                f"Command: {' '.join([quote(arg) for arg in sys.argv])}",
            ]
            sns_message += message[1:]
            session = aiobotocore.session.AioSession()
            region = config.config["sns"].get("region")
            async with session.create_client(
                "sns",
                **({"region_name": region} if region else {}),
            ) as sns_client:
                await sns_client.publish(
                    TopicArn=config.config["sns"]["topic"],
                    Message="\n".join(sns_message),
                    Subject=f"Tile generation ({layer_name if layer_name is not None else 'All layers'} - "
                    f"{self._options.role})",
                )


class TilestoreGetter:
    """Used to get the correct tilestore based on the layername config file any layer type."""

    def __init__(self, gene: Generate) -> None:
        self.gene = gene

    async def __call__(
        self,
        config_file: Path,
        layer_name: str,
        grid_name: str | None,
    ) -> AsyncTileStore | None:
        """Get the tilestore based on the layername config file any layer type."""
        config = await self.gene._gene.get_config(config_file)  # noqa: SLF001
        if layer_name not in config.config.get("layers", {}):
            _LOGGER.warning("Layer '%s' not found in the configuration file '%s'", layer_name, config_file)
            return None
        layer = config.config["layers"][layer_name]
        grid_name = tilecloud_chain.get_grid_name(config, layer_name, grid_name)
        grid = tilecloud_chain.get_grid_config(config, layer_name, grid_name)
        if layer["type"] == "wms":
            params = layer.get("params", {}).copy()
            reserved = params.keys() & WMS_RESERVED_PARAMS
            if reserved:
                _LOGGER.warning(
                    "Reserved WMS parameters ignored in layer '%s' params: %s",
                    layer_name,
                    ", ".join(sorted(reserved)),
                )
                for key in reserved:
                    del params[key]
            if "STYLES" not in params:
                params["STYLES"] = ",".join(layer["wmts_style"] for _ in layer.get("layers", "").split(","))
            if layer.get("generate_salt", False):
                params["SALT"] = str(random.randint(0, 999999))  # nosec # noqa: S311

            srs = get_grid_config(config, layer_name, grid_name).get(
                "srs",
                configuration.SRS_DEFAULT,
            )
            # Get the metatile image from the WMS server
            tile_layout = WMSTileLayout(
                url=layer["url"],
                layers=layer.get("layers", ""),
                srs=srs,
                format_pattern=layer["mime_type"],
                border=(
                    layer.get("meta_buffer", configuration.LAYER_META_BUFFER_DEFAULT) if layer["meta"] else 0
                ),
                tilegrid=self.gene._gene.get_grid(config, grid_name),  # noqa: SLF001
                params=params,
            )
            if params.get("VERSION", "").startswith("1.3"):
                tile_layout.params["CRS"] = tile_layout.params.pop("SRS")
            main_config = await self.gene._gene.get_main_config()  # noqa: SLF001
            url_tile_store = URLTileStore(
                tile_layouts=(tile_layout,),
                headers=layer["headers"],
                retry=main_config.config.get("generation", {}).get("retry"),
            )
            return TimedTileStoreWrapper(url_tile_store, "wms")
        if layer["type"] == "mapnik":
            try:
                from tilecloud_chain.store.mapnik_ import (  # pylint: disable=import-outside-toplevel
                    MapnikDropActionTileStore,
                    MapnikTileStore,
                )
            except ImportError:
                _LOGGER.exception("Mapnik is not available")
                return None

            if cast("str", layer.get("output_format", "png")) == "grid":
                assert self.gene._count_tiles  # noqa: SLF001
                assert self.gene._count_tiles_dropped  # noqa: SLF001
                return TimedTileStoreWrapper(
                    MapnikDropActionTileStore(
                        tilegrid=self.gene._gene.get_grid(config, grid_name),  # noqa: SLF001
                        mapfile=layer["mapfile"],
                        image_buffer=(
                            layer.get("meta_buffer", configuration.LAYER_META_BUFFER_DEFAULT)
                            if layer.get("meta")
                            else 0
                        ),
                        data_buffer=layer.get("data_buffer", 128),
                        output_format=layer.get("output_format", "png"),
                        resolution=layer.get("resolution", 4),
                        layers_fields=layer.get("layers_fields", {}),
                        drop_empty_utfgrid=layer.get("drop_empty_utfgrid", False),
                        store=self.gene._cache_tilestore,  # noqa: SLF001
                        queue_store=self.gene._queue_tilestore,  # noqa: SLF001
                        count=[self.gene._count_tiles, self.gene._count_tiles_dropped],  # noqa: SLF001
                        proj4_literal=grid["proj4_literal"],
                    ),
                    "mapnik-drop",
                )
            return TimedTileStoreWrapper(
                MapnikTileStore(
                    tilegrid=self.gene._gene.get_grid(config, grid_name),  # noqa: SLF001
                    mapfile=layer["mapfile"],
                    image_buffer=(
                        layer.get("meta_buffer", configuration.LAYER_META_BUFFER_DEFAULT)
                        if layer.get("meta")
                        else 0
                    ),
                    data_buffer=layer.get("data_buffer", 128),
                    output_format=cast("str", layer.get("output_format", "png")),
                    proj4_literal=grid["proj4_literal"],
                ),
                "mapnik",
            )
        return None

    def __str__(self) -> str:
        return self.__class__.__name__

    def __repr__(self) -> str:
        return self.__str__()


def detach() -> None:
    """Detach to the parent process."""
    try:
        pid = os.fork()
        if pid > 0:
            print(f"Detached with pid {pid}.")
            sys.stderr.write(str(pid))
            # exit parent
            sys.exit(0)
    except OSError as e:
        _LOGGER.exception("fork #1 failed: %d (%s)", e.errno, e.strerror)
        sys.exit(1)


async def _ensure_postgresql_job_id(
    options: Namespace,
    gene: TileGeneration,
    args: list[str] | None = None,
) -> bool:
    if options.role != "master" or options.job_id is not None:
        return False
    if options.get_hash is not None or options.get_bbox is not None or options.tiles is not None:
        return False

    main_config = await gene.get_main_config()
    if main_config.config.get("queue_store", configuration.QUEUE_STORE_DEFAULT) != "postgresql":
        return False

    queue_store = await get_queue_store(main_config, options.daemon)
    try:
        if not hasattr(queue_store, "create_job"):
            return False

        command_arguments = args if args is not None else sys.argv
        command_arguments = _normalize_job_command_arguments(command_arguments)
        job_title = options.job_title or "User call"
        command = " ".join(quote(argument) for argument in command_arguments)
        options.job_id = await queue_store.create_job(
            job_title,
            command,
            main_config.file,
            initial_status="pending",
        )
        return True
    finally:
        await queue_store.close()


async def _activate_postgresql_job(options: Namespace, queue_store: AsyncTileStore | None) -> None:
    if queue_store is None or options.job_id is None:
        return

    await queue_store.close()
    if hasattr(queue_store, "start_job"):
        await queue_store.start_job(options.job_id)


def _normalize_job_command_arguments(arguments: list[str]) -> list[str]:
    normalized_arguments: list[str] = []
    skip_next = False
    for argument in arguments:
        if skip_next:
            skip_next = False
            continue
        if argument == "--job-title":
            skip_next = True
            continue
        if argument.startswith("--job-title="):
            continue
        normalized_arguments.append(argument)

    if normalized_arguments:
        normalized_arguments[0] = Path(normalized_arguments[0]).name

    return normalized_arguments


def main(args: list[str] | None = None, out: IO[str] | None = None) -> None:
    """Run the tiles generation."""
    try:
        asyncio.run(_cli_main(args, out))
    except asyncio.CancelledError:
        # The generation was stopped by SIGTERM/SIGINT, this is a clean exit.
        _LOGGER.info("Stopped")


async def _cli_main(args: list[str] | None = None, out: IO[str] | None = None) -> None:
    """
    Run the tiles generation from the CLI.

    Install signal handlers to stop gracefully on SIGTERM/SIGINT, this is required
    when the process runs as PID 1 in a container because the kernel ignores the
    signals with default disposition for PID 1.
    """
    loop = asyncio.get_running_loop()
    task = asyncio.current_task()

    def _stop() -> None:
        _LOGGER.warning("Stop signal received, stopping")
        if task is not None:
            task.cancel()

    try:
        loop.add_signal_handler(signal.SIGTERM, _stop)
        loop.add_signal_handler(signal.SIGINT, _stop)
    except NotImplementedError:
        # On some platforms (e.g. Windows) the event loop does not support signal handlers.
        pass

    await async_main(args, out)


async def async_main(args: list[str] | None = None, out: IO[str] | None = None) -> None:
    """Run the tiles generation."""
    try:
        parser = ArgumentParser(
            description="Used to generate the tiles",
            prog=args[0] if args else sys.argv[0],
        )
        add_common_options(parser, dimensions=True)
        parser.add_argument(
            "--get-hash",
            metavar="TILE",
            help="get the empty tiles hash, use the specified TILE z/x/y",
        )
        parser.add_argument(
            "--get-bbox",
            metavar="TILE",
            help="get the bbox of a tile, use the specified TILE z/x/y, or z/x/y:+n/+n for metatiles",
        )
        parser.add_argument(
            "--role",
            default="local",
            choices=("local", "master", "slave"),
            help="local/master/slave, master to file the queue and slave to generate the tiles",
        )
        parser.add_argument(
            "--local-process-number",
            default=None,
            help="The number of process that we run in parallel",
        )
        parser.add_argument(
            "--detach",
            default=False,
            action="store_true",
            help="run detached from the terminal",
        )
        parser.add_argument(
            "--daemon",
            default=False,
            action="store_true",
            help="run continuously as a daemon",
        )
        parser.add_argument(
            "--tiles",
            type=Path,
            metavar="FILE",
            help="Generate the tiles from a tiles file, use the format z/x/y, or z/x/y:+n/+n for metatiles",
        )
        parser.add_argument(
            "--tile",
            metavar="TILE",
            help="Generate a specific tile, use the format z/x/y, or z/x/y:+n/+n for metatiles",
        )
        parser.add_argument(
            "--job-id",
            help="The job id in case of Postgres queue",
            type=int,
        )
        parser.add_argument(
            "--job-title",
            help="The title used when auto-creating a PostgreSQL job in master mode",
        )

        options = parser.parse_args(args[1:] if args else sys.argv[1:])

        if options.job_id is not None and options.job_title is not None:
            msg = "The --job-id and --job-title options are mutually exclusive"
            _LOGGER.error(msg)
            if out:
                out.write(msg + "\n")
            sys.exit(1)

        if options.detach:
            detach()

        if options.daemon and c2c_settings.prometheus.port is not None:
            prometheus_client.start_http_server(c2c_settings.prometheus.port)

        config = options.config
        assert isinstance(config, Path) or config is None
        config_file_name = settings.config_file
        gene = TileGeneration(
            config_file=config or config_file_name,
            options=options,
            multi_task=options.get_hash is None,
            out=out,
        )
        await gene.ainit()

        if (
            options.get_hash is None
            and options.get_bbox is None
            and options.config is not None
            and "authorised_user" in (await gene.get_main_config()).config.get("generation", {})
            and (await gene.get_main_config()).config["generation"]["authorised_user"] != getuser()
            and not settings.slave
        ):
            _LOGGER.error(
                "not authorized, authorized user is: %s.",
                (await gene.get_main_config()).config["generation"]["authorised_user"],
            )
            sys.exit(1)

        if options.config:
            config = await gene.get_config(options.config)

            if options.cache is None and options.config:
                options.cache = config.config["generation"].get(
                    "default_cache",
                    configuration.DEFAULT_CACHE_DEFAULT,
                )

        if options.tiles is not None and options.tile is not None:
            msg = "The --tile and --tiles options are mutually exclusive"
            _LOGGER.error(msg)
            if out:
                out.write(msg + "\n")
            sys.exit(1)

        if options.tiles is not None and options.role not in ["local", "master"]:
            msg = "The --tiles option work only with role local or master"
            _LOGGER.error(msg)
            if out:
                out.write(msg + "\n")
            sys.exit(1)

        if options.tile is not None and options.role not in ["local", "master"]:
            msg = "The --tile option work only with role local or master"
            _LOGGER.error(msg)
            if out:
                out.write(msg + "\n")
            sys.exit(1)

        if options.tile is not None and options.layer is None:
            msg = "With --tile option you need to specify a layer"
            _LOGGER.error(msg)
            if out:
                out.write(msg + "\n")
            sys.exit(1)

        auto_created_postgresql_job = await _ensure_postgresql_job_id(options, gene, args)

        try:
            generate = Generate(options, gene, out)
            await generate.init()
            if options.role == "slave":
                await generate.gene()
            elif options.layer:
                await generate.gene(options.layer)
            elif options.get_bbox:
                msg = "With --get-bbox option you need to specify a layer"
                _LOGGER.error(msg)
                if out:
                    out.write(msg + "\n")
                sys.exit(1)
            elif options.get_hash:
                msg = "With --get-hash option you need to specify a layer"
                _LOGGER.error(msg)
                if out:
                    out.write(msg + "\n")
                sys.exit(1)
            elif options.config:
                for layer in config.config["generation"].get(
                    "default_layers",
                    config.config.get("layers", {}).keys(),
                ):
                    await generate.gene(layer)

            if auto_created_postgresql_job:
                await _activate_postgresql_job(options, generate._queue_tilestore)  # noqa: SLF001
        except tilecloud.filter.error.TooManyErrors:
            _LOGGER.exception("Too many errors")
            sys.exit(1)
        finally:
            await gene.close()
    except SystemExit:
        raise
    except asyncio.CancelledError:
        raise
    except:  # pylint: disable=bare-except
        _LOGGER.exception("Exit with exception")
        if settings.tests:
            raise
        sys.exit(1)

    if gene.error != 0:
        sys.exit(1)


class HashDropperGetter:
    """Drop th tiles based on the hash and the size."""

    def __init__(self, gene: Generate, meta: bool, count: Count) -> None:
        self.gene = gene
        self.meta = meta
        self.count = count

    async def __call__(self, config_file: Path, layer_name: str) -> Callable[[Tile], Awaitable[Tile | None]]:
        """Call."""

        async def _no_op(tile: Tile) -> Tile:
            return tile

        config = await self.gene._gene.get_config(config_file)  # noqa: SLF001
        if layer_name not in config.config.get("layers", {}):
            _LOGGER.warning("Layer '%s' not found in the configuration file '%s'", layer_name, config_file)
            return _no_op
        layer = config.config["layers"][layer_name]
        conf_name = "empty_metatile_detection" if self.meta else "empty_tile_detection"
        if conf_name in layer:
            empty_tile = layer["empty_metatile_detection"] if self.meta else layer["empty_tile_detection"]
            return HashDropper(
                empty_tile["size"],
                empty_tile["hash"],
                store=self.gene._gene.get_tilesstore(self.gene._options.cache),  # noqa: SLF001
                queue_store=self.gene._gene.queue_store,  # noqa: SLF001
                count=self.count,
            )
        return _no_op


if __name__ == "__main__":
    main()
