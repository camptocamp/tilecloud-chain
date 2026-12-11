# Copyright (c) 2026 by Camptocamp
"""Generate the contextual file like the legends."""

import asyncio
import logging
import sys
from argparse import ArgumentParser
from dataclasses import dataclass
from hashlib import sha1
from io import BytesIO, StringIO
from math import exp, log
from typing import IO, cast
from urllib.parse import urlencode

import aiobotocore.session
import PIL.ImageFile
import requests
import ruamel.yaml
import yaml
from anyio import Path
from azure.storage.blob import ContentSettings
from PIL import Image
from prometheus_client import Summary
from tilecloud.lib.PIL_ import FORMAT_BY_CONTENT_TYPE

import tilecloud_chain.configuration
from tilecloud_chain import (
    TileGeneration,
    add_common_options,
    configuration,
    get_azure_container_client,
    get_queue_store,
)
from tilecloud_chain.settings import settings

_LOGGER = logging.getLogger(__name__)
_GET_STATUS_SUMMARY = Summary("tilecloud_chain_get_status", "Number of get_stats", ["type", "queue"])

# Constants
_ONE_DAY_IN_SECONDS = 86400


# Memory cache for legend configurations (expiration set to _ONE_DAY_IN_SECONDS)
@dataclass
class LegendLayerCache:
    """Cache for legend layer configurations."""

    data: tilecloud_chain.configuration.LayerLegendItem
    timestamp: float


_LEGEND_CONFIG_CACHE: dict[str, LegendLayerCache] = {}
_LEGEND_CONFIG_CACHE_LOCK: asyncio.Lock | None = None


def main(args: list[str] | None = None, out: IO[str] | None = None) -> None:
    """Generate the contextual file like the legends."""
    asyncio.run(async_main(args, out))


async def async_main(args: list[str] | None = None, out: IO[str] | None = None) -> None:
    """Generate the contextual file like the legends."""
    try:
        parser = ArgumentParser(
            description="Used to generate the contextual file like the capabilities, the legends, "
            "the OpenLayers example",
            prog=args[0] if args else sys.argv[0],
        )
        add_common_options(parser, tile_pyramid=False, no_geom=False, default_config_file=True)
        parser.add_argument(
            "--status",
            default=False,
            action="store_true",
            help="Display the queue status and exit",
        )
        parser.add_argument(
            "--legends",
            "--generate-legend-images",
            default=False,
            action="store_true",
            dest="legends",
            help="Generate the legend images",
        )
        parser.add_argument(
            "--dump-config",
            default=False,
            action="store_true",
            help="Dump the used config with default values and exit",
        )

        options = parser.parse_args(args[1:] if args else sys.argv[1:])
        gene = TileGeneration(options.config, options, out=out)
        await gene.ainit(layer_name=options.layer)
        assert gene.config_file
        config = await gene.get_config(gene.config_file)

        if options.status:
            await status(gene)
            sys.exit(0)

        if options.cache is None:
            options.cache = config.config["generation"].get(
                "default_cache",
                configuration.DEFAULT_CACHE_DEFAULT,
            )

        if options.dump_config:
            validate_generate_wmts_capabilities(
                config.config["caches"][options.cache],
                options.cache,
                exit_=True,
            )
            ru_yaml = ruamel.yaml.YAML()
            yaml_out = StringIO()
            ru_yaml.dump(config.config, yaml_out)
            print(yaml_out.getvalue())
            return

        if options.legends:
            await _generate_legend_images(gene, out)

    except SystemExit:
        raise
    except:  # pylint: disable=bare-except
        _LOGGER.exception("Exit with exception")
        if settings.tests:
            raise
        sys.exit(1)


async def _send(
    data: bytes | str,
    path: str,
    mime_type: str,
    cache: tilecloud_chain.configuration.Cache,
) -> None:
    if cache["type"] == "s3":
        cache_s3 = cast("tilecloud_chain.configuration.CacheS3", cache)
        session = aiobotocore.session.AioSession()
        async with session.create_client(
            "s3",
            endpoint_url=(f"https://{cache_s3.get('host')}/") if cache_s3.get("host") else None,
        ) as client:
            key_name = Path(cache["folder"]) / path
            await client.put_object(
                ACL="public-read",
                Body=data,
                Key=str(key_name),
                Bucket=cache_s3["bucket"],
                ContentEncoding="utf-8",
                ContentType=mime_type,
            )
    if cache["type"] == "azure":
        cache_azure = cast("tilecloud_chain.configuration.CacheAzure", cache)
        key_name = Path(cache["folder"]) / path
        async with get_azure_container_client(cache_azure["container"]) as container:
            blob = container.get_blob_client(str(key_name))
            await blob.upload_blob(
                data,
                overwrite=True,
                content_settings=ContentSettings(
                    content_type=mime_type,
                    content_encoding="utf-8",
                    cache_control=cache_azure["cache_control"],
                ),
            )
    else:
        if isinstance(data, str):
            data = data.encode("utf-8")

        folder = Path(cache["folder"] or "")
        filename = folder / path
        await filename.parent.mkdir(parents=True, exist_ok=True)
        async with await filename.open("wb") as f:
            await f.write(data)


def _get_legend_image(
    layer_name: str,
    wms_layer: str,
    resolution: float,
    url: str,
    session: requests.Session,
    main_mime_type: str,
    out: IO[str] | None = None,
) -> PIL.ImageFile.ImageFile | None:
    _LOGGER.debug(
        "Get legend image for layer '%s'-'%s', resolution '%s': %s",
        layer_name,
        wms_layer,
        resolution,
        url,
    )
    try:
        response = session.get(url)
    except Exception as e:
        if out is not None:
            print(
                "\n".join(
                    [
                        f"Unable to get legend image for layer '{layer_name}'-'{wms_layer}', resolution '{resolution}'",
                        url,
                        str(e),
                    ],
                ),
                file=out,
            )
        _LOGGER.debug(
            "Unable to get legend image for layer '%s'-'%s', resolution '%s'",
            layer_name,
            wms_layer,
            resolution,
            exc_info=True,
        )
        return None
    if response.status_code != 200:
        if out is not None:
            print(
                "\n".join(
                    [
                        f"Unable to get legend image for layer '{layer_name}'-'{wms_layer}', resolution '{resolution}'",
                        url,
                        f"status code: {response.status_code}: {response.reason}",
                        response.text,
                    ],
                ),
                file=out,
            )
        _LOGGER.debug(
            "Unable to get legend image for layer '%s'-'%s', resolution '%s': %s",
            layer_name,
            wms_layer,
            resolution,
            response.text,
        )
        return None
    if not response.headers["Content-Type"].startswith(main_mime_type):
        if out is not None:
            print(
                "\n".join(
                    [
                        f"Unable to get legend image for layer '{layer_name}'-'{wms_layer}', resolution '{resolution}'",
                        url,
                        f"Content-Type: {response.headers['Content-Type']}",
                        response.text,
                    ],
                ),
                file=out,
            )
        _LOGGER.debug(
            "Unable to get legend image for layer '%s'-'%s', resolution '%s', content-type: %s: %s",
            layer_name,
            wms_layer,
            resolution,
            response.headers["Content-Type"],
            response.text,
        )
        return None
    try:
        return Image.open(BytesIO(response.content))
    except Exception:
        if out is not None:
            print(
                "\n".join(
                    [
                        f"Unable to read legend image for layer '{layer_name}'-'{wms_layer}', resolution '{resolution}'",
                        url,
                        response.text,
                    ],
                ),
                file=out,
            )
        _LOGGER.debug(
            "Unable to read legend image for layer '%s'-'%s', resolution '%s': %s",
            layer_name,
            wms_layer,
            resolution,
            response.text,
            exc_info=True,
        )
        return None


async def _generate_legend_images(gene: TileGeneration, out: IO[str] | None = None) -> None:
    assert gene.config_file
    config = await gene.get_config(gene.config_file)
    cache = config.config["caches"][gene.options.cache]

    for layer_name, layer in config.config.get("layers", {}).items():
        grids = tilecloud_chain.get_grid_names(config, layer_name)
        all_resolutions = set()
        legend = layer.get("legend", {})
        legend_mime = legend.get(
            "mime_type",
            layer.get("legend_mime", configuration.LAYER_LEGEND_MIME_TYPE_DEFAULT),
        )
        legend_extension = legend.get(
            "extension",
            layer.get("legend_extension", configuration.LAYER_LEGEND_EXTENSION_DEFAULT),
        )
        legend_enabled = legend.get("enabled", configuration.LAYER_LEGEND_ENABLED_DEFAULT)
        legend_items = legend.get("items", layer.get("legends"))
        if (
            legend_enabled
            and legend_items is None
            and legend_mime is not None
            and legend_extension is not None
            and layer["type"] == "wms"
        ):
            for grid_name in grids:
                grid = tilecloud_chain.get_grid_config(config, layer_name, grid_name)
                all_resolutions.update(grid["resolutions"])
            session = requests.session()
            session.headers.update(layer["headers"])
            previous_hash = None
            metadata = []
            previous_resolution = None
            previous_resolution_metadata = None
            for resolution in sorted(all_resolutions):
                legends = []
                for wms_layer in layer.get("layers", "").split(","):
                    url = (
                        layer["url"]
                        + "?"
                        + urlencode(
                            {
                                **layer.get("params", {}),
                                "SERVICE": "WMS",
                                "VERSION": layer.get("version", "1.0.0"),
                                "REQUEST": "GetLegendGraphic",
                                "LAYER": wms_layer,
                                "FORMAT": legend_mime,
                                "TRANSPARENT": "TRUE"
                                if legend_mime in ("image/png", "image/webp")
                                else "FALSE",
                                "STYLE": layer["wmts_style"],
                                "SCALE": resolution / 0.00028,
                            },
                        )
                    )
                    legend_image = _get_legend_image(
                        layer_name,
                        wms_layer,
                        resolution,
                        url,
                        session,
                        legend_mime.split("/")[0],
                        out,
                    )
                    if legend_image is not None:
                        legends.append(legend_image)

                width = max(1, max(i.size[0] for i in legends) if legends else 0)
                height = max(1, sum(i.size[1] for i in legends) if legends else 0)
                image = Image.new("RGBA", (width, height))
                y = 0
                for i in legends:
                    image.paste(i, (0, y))
                    y += i.size[1]
                string_io = BytesIO()
                image.save(string_io, FORMAT_BY_CONTENT_TYPE[legend_mime])
                result = string_io.getvalue()
                new_hash = sha1(result).hexdigest()  # nosec # noqa: S324
                if new_hash != previous_hash:
                    previous_hash = new_hash
                    resolution_metadata = {
                        "mime_type": legend_mime,
                        "path": f"1.0.0/{layer_name}/{layer['wmts_style']}/legend-{resolution}.{legend_extension}",
                        "width": width,
                        "height": height,
                    }
                    if previous_resolution_metadata is not None:
                        assert previous_resolution is not None
                        middle_res = exp((log(previous_resolution) + log(resolution)) / 2)
                        previous_resolution_metadata["max_resolution"] = middle_res
                        resolution_metadata["min_resolution"] = middle_res
                    metadata.append(resolution_metadata)
                    previous_resolution_metadata = resolution_metadata
                    previous_resolution = resolution

                    await _send(
                        result,
                        f"1.0.0/{layer_name}/{layer['wmts_style']}/legend-{resolution}.{legend_extension}",
                        legend_mime,
                        cache,
                    )
                metadata_str = StringIO()
                yaml.dump(
                    {
                        "metadata": metadata,
                    },
                    metadata_str,
                    Dumper=yaml.SafeDumper,
                )

                await _send(
                    metadata_str.getvalue(),
                    f"1.0.0/{layer_name}/{layer['wmts_style']}/legend.yaml",
                    "application/x-yaml",
                    cache,
                )


async def status(gene: TileGeneration) -> None:
    """Print th tilegeneration status."""
    print("\n".join(await get_status(gene)))


async def get_status(gene: TileGeneration) -> list[str]:
    """Get the tile generation status."""
    config = await gene.get_main_config()
    store = await get_queue_store(config, daemon=False)
    queue_store = config.config.get("queue_store", configuration.QUEUE_STORE_DEFAULT)
    if queue_store == "postgresql":
        with _GET_STATUS_SUMMARY.labels("postgresql", "postgresql").time():
            jobs_status = await store.get_status(config.file)

        if not jobs_status:
            return ["Number of jobs: 0"]

        lines = [f"Number of jobs: {len(jobs_status)}"]
        for job, status_by_zoom, errors, eta, duration in jobs_status:
            nb_generate = sum(data.get("generate", 0) for data in status_by_zoom)
            nb_pending = sum(data.get("pending", 0) for data in status_by_zoom)
            nb_retry = sum(data.get("retry", 0) for data in status_by_zoom)
            nb_error = sum(data.get("error", 0) for data in status_by_zoom)
            lines.extend(
                [
                    f"Job {job.id} ({job.name}) [{job.status}]",
                    f"  To generate: {nb_generate}",
                    f"  Pending: {nb_pending}",
                    f"  To retry: {nb_retry}",
                    f"  In error: {nb_error}",
                    f"  ETA: {eta or '-'}",
                    f"  Duration: {duration or '-'}",
                ],
            )
            if errors:
                lines.append(f"  Last error: {errors[0]}")
        return lines

    type_ = "redis" if queue_store == "redis" else "sqs"
    queue_name: str
    if type_ == "redis":
        redis_conf = config.config.get("redis", {})
        queue_name = redis_conf.get("queue", configuration.REDIS_QUEUE_DEFAULT)
    else:
        sqs_conf = config.config.get("sqs", {})
        queue_name = sqs_conf.get("queue", configuration.SQS_QUEUE_DEFAULT)

    with _GET_STATUS_SUMMARY.labels(type_, queue_name).time():
        status_ = store.get_status()
    return [name + ": " + str(value) for name, value in status_.items()]


def validate_generate_wmts_capabilities(
    cache: tilecloud_chain.configuration.Cache,
    cache_name: str,
    exit_: bool,
) -> bool:
    """Validate the cache configuration for generating WMTS capabilities."""
    if "http_url" not in cache and "http_urls" not in cache:
        _LOGGER.error(
            "The attribute 'http_url' or 'http_urls' is required in the object cache[%s].",
            cache_name,
        )
        if exit_:
            sys.exit(1)
        return False
    return True
