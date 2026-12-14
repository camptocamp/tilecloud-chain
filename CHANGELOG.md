# Changelog

## 2.1.0

- Fix DOMXSS vulnerabilities in the admin interface: the command output and the errors are now rendered as plain text instead of being injected as HTML.
- Build the target of the `{route_prefix}c2c` redirection from the configured route prefix instead of the request URL, to rule out any open redirect.
- Support SHA-256 hashes in the `empty_tile_detection` and `empty_metatile_detection` configuration, in addition to the deprecated SHA-1 hashes, which are still accepted to not break the existing configurations. `generate-tiles --get-hash` now outputs the SHA-256 digest as `hash`.
- Run the Docker image as `www-data` (uid/gid `33`) instead of `root`: the mounted volumes and the filesystem cache folders must be writable by uid `33` (e.g. with `fsGroup: 33` on Kubernetes). The `/var/sig/tiles` folder used by the example configurations is created in the image with the correct ownership. The `run` helper still requires root, run it with `--user=root`.
- Use the c2casgiutils `Duration` type for the `TILECLOUD_CHAIN__MAX_GENERATION_TIME`, `TILECLOUD_CHAIN__POSTGRESQL__INIT_TIMEOUT`, `TILECLOUD_CHAIN__REDIS__TIMEOUT` and `TILECLOUD_CHAIN__REDIS__SOCKET_TIMEOUT` environment variables. Values now also accept ISO 8601 durations (e.g. `PT1M`) and the short format (e.g. `1m`, `2m30`); plain numbers remain interpreted as seconds.
- Add an automatic retry, slower than the initial generation, of the PostgreSQL queue meta tiles that failed with a transient error (timeout, connection error or HTTP status 429/5xx), which generally happens on the heavy tiles. It is configured in the `retry` section of the `generation` section of the main configuration: `attempts` is the number of times the meta tile is queued again before being reported in error (0, no automatic retry, by default), `concurrent` is the limit of concurrent requests on the host for the retried meta tiles (1 by default), both can be overridden per host name in `retry.hosts`. The retry concurrency can never exceed the `concurrent` limit of the host in the host limit configuration, it is capped to it with a warning when configured higher. The meta tiles to retry are only processed when there is no more meta tile to generate, they are displayed in the admin interface and in the `generate-controller --status` output, and restarting a too long pending meta tile which already failed keeps it on the retry lane. The semaphores of the host limit file are now rebuilt when the file changes.

## 2.0.4

- Fix the `/admin/test` page displaying the content at a wrong position (around 100 meters) when switching between the grids of different projections (e.g. `EPSG:2056` and `EPSG:3857`): the `proj4js` definitions built with `pyproj.CRS.to_proj4()` lost the datum shift parameters (`+towgs84`) of `EPSG:2056`/`EPSG:21781`, then the transformations done in the browser were shifted compared to the server side ones. The known SRS now use the same `proj4` literals as the generation pipeline, the `openlayers.proj4js_def` configuration can still be used to override the definition of `openlayers.srs`.
- Fix the generation zones read from PostGIS shifted by around 100 meters when the grid SRS is different from the geometry SRID (e.g. `EPSG:2056` geometries with an `EPSG:3857` grid): the destination CRS was built from the grid `proj4` literal whose Web Mercator definition (`+nadgrids=@null`) makes PROJ silently skip the datum shift of a source CRS built from its EPSG code. The meta tiles were then queued around the shifted zone, producing missing tiles on the real zone and spurious ones outside. The destination CRS is now built from the grid SRS EPSG code when the `proj4` literal is the standard one of that code.
- Display the configuration validation errors instead of the misleading `No configuration found for host '<host>'` message: the WMTS endpoints now answer `500` with a generic message when the host configuration is invalid (the details stay in the logs), and the admin interface shows the full validation errors (in the `/admin/` page for the authorized users and in the `/admin/test` response). Invalid YAML files are now reported as configuration errors instead of crashing with an internal server error.
- Make `generate-tiles` stop gracefully on `SIGTERM`/`SIGINT`: the CLI now installs signal handlers that cancel the running generation, so containers running it as PID 1 (e.g. `generate-tiles --role=slave --daemon`) shut down cleanly instead of being killed after the stop grace period.
- Add `TILECLOUD_CHAIN__SECURITY__ADMIN_TEST_IMG_SRC` environment variable to configure a comma-separated list of additional URLs allowed by the `img-src` Content-Security-Policy directive of the `/admin/test` page.
- Fix the list settings environment variables (`TILECLOUD_CHAIN__ALLOWED_PROCESS_COMMANDS`, `TILECLOUD_CHAIN__SECURITY__TRUSTED_HOSTS`, `TILECLOUD_CHAIN__SECURITY__CORS_*`): the values are now comma-separated lists as documented, they were previously parsed as JSON and comma-separated values failed.
- Fix the tile deletion on an Azure Blob Storage cache: `exists()` and `delete_blob()` were not awaited, then the tiles were never deleted and `RuntimeWarning: coroutine ... was never awaited` warnings were logged.
- Run the PostgreSQL queue maintenance at most once per minute (configurable with the new `TILECLOUD_CHAIN__POSTGRESQL__MAINTENANCE_INTERVAL` environment variable, in seconds): when a job was started but no meta-tile was consumable, the maintenance was re-run continuously (about once per second), flooding the logs with the `Start maintenance` message and hammering the database. The queue consumer now also waits one second when it finds no meta-tile to consume.
- Fix the admin interface losing the output of failed commands run from the command form: `SystemExit` (raised by all the `generate-tiles` error paths through `sys.exit(1)`) was not caught, resulting in an internal server error with no displayed message. The captured output (e.g. `Error: image is not uniform.`) is now returned and displayed, like it already was for the PostgreSQL jobs.
- Report an explicit error in `generate-tiles --get-hash` when the tile is dropped because the source returned no data (HTTP `204`/`404`): the command previously ended successfully with an empty output, and the admin interface displayed a `done` job without any message or hash. The tile must return a uniform empty image for the hash to be computed.
- Display the elapsed time of the failing request on its own `Elapsed: <duration> s` line in the tile error messages, instead of appending it as a `(after <duration> s)` suffix to the URL line.
- Display the total duration of a finished job, from its creation to its end, in the jobs list of the admin interface: the PostgreSQL job records now have a `finished_at` column, set when the job reaches `done`, `error` or `cancelled`, and cleared when the job is retried. Job durations shorter than a minute are displayed in seconds.
- Treat an HTTP `404` returned by a WMS source as a tile error instead of an empty tile: only `204` (No Content) is still considered a legitimate empty response. A `404` from a `GetMap` request means the map, layer or OGC server is missing, so it is now reported as an error (visible in the job status and the admin interface) instead of being silently dropped. Also fix the source error message that displayed the `response.text` coroutine object instead of the response body.
- Release the queue entry of a meta tile dropped before it was stored (e.g. the source returned no data, or the meta tile was filtered out): previously such a meta tile stayed `pending` forever, so the admin interface kept showing it as "being generated", the job never reached the `done`/`error` state, and the maintenance retried it endlessly. Drops that already released the queue themselves (empty meta tile / tile detection) are not released twice.
- Add details to the tile error messages, which were sometimes just the exception message (and even empty for an exception without message, like an HTTP timeout). The messages displayed in the admin interface, in the logs, in the job status and in the `error_file` now contain the type of the exception, the URL of the request with the elapsed time, the failing step of the generation, the layer, the host and the cause of the error.
- Fix the tiles failing with `Connector is closed.` or `Session is closed` when a tile store was closed while some of its requests were still in flight (a configuration file change or a shutdown): a replaced store is now closed in the background and waits for its own requests, and the stores are closed in parallel. Add the `TILECLOUD_CHAIN__HTTP__TIMEOUT`, `TILECLOUD_CHAIN__HTTP__CONNECT_TIMEOUT` and `TILECLOUD_CHAIN__HTTP__CLOSE_GRACE_PERIOD` environment variables to configure, respectively, the timeout of the requests to the sources (previously the `aiohttp` default of `300` s), the timeout of the connection, and the maximum time a closing store waits for the requests it still has in flight.

## 2.0.1

- Replace `TILECLOUD_CHAIN__ROUTE_PREFIX` with `C2C__ROUTE_PREFIX` (from c2casgiutils) for the route prefix environment variable. The default remains `/tiles/` when using the Docker image.

## 2.0.0

- Add a read-only mode to the admin interface: the configured `authentication.github_access_type` grants read-write access, while users with only a `pull` access on the configured `authentication.github_repository` can see the status and jobs but cannot start, cancel or retry generations.
- Surface generation errors in the admin interface by writing error messages to the job output before exiting, so they are captured in `job.message` and displayed in the admin UI.
- Fix unclosed aiohttp connector and client session warnings by properly closing Azure blob storage clients and aiohttp sessions in `URLTileStore` and `AzureStorageBlobTileStore`.
- Close stale tile store instances in `Server.get_store()` and `MultiTileStore._get_store()` when the cached store is invalidated by a configuration file change.
- Persist admin test map state in the URL on `/admin/test` with map position (`x`, `y`, `z`) and selected layer (`layer`).
- Add `TILECLOUD_CHAIN__WMTS_PATH` environment variable to configure the path used in WMTS capabilities URLs, defaulting to the route prefix without a leading slash.
- Add a Pydantic-based settings hierarchy for environment variables.
- Update server, queue, admin, and generation code to read configuration from `tilecloud_chain.settings`.
- Document the new nested environment variable scheme in `tilecloud_chain/USAGE.rst`.
- Improve WMTS REST error messages for invalid dimensions by returning a 400 with missing, empty, unexpected, or not-allowed dimension values instead of a server error.
- Replace `unsafe-inline` in admin CSP with c2casgiutils nonce-based CSP for inline scripts/styles.
- Conditionally enable `headers.ForwardedHeadersMiddleware` from `config.settings.proxy_headers` to rewrite host, scheme, and port from trusted proxy headers.
- Document `C2C__PROXY_HEADERS__TYPE` and `C2C__PROXY_HEADERS__TRUSTED_HOSTS` for proxy header configuration.
- Fix PostgreSQL queue cleanup on generation errors so child tiles release their parent metatile queue item instead of failing with missing `postgresql_id`.
- In `/tiles/admin/test` add layer dimension selectors.
- Batch PostgreSQL queue inserts (default 10,000 rows) for large metatile pyramids and add `TILECLOUD_CHAIN__POSTGRESQL__QUEUE_INSERT_BATCH_SIZE` to configure batch size.
- Use WMTS GetFeatureInfo in the `/admin/test` OpenLayers page by querying the active layer on map click and showing the response in a feature info panel.
- Fix `/admin/test` WMTS FeatureInfo requests by building KVP `GetFeatureInfo` URLs directly from WMTS source metadata instead of relying on a non-existent OpenLayers WMTS `getFeatureInfoUrl` method.
- Advertise WMTS FeatureInfo REST endpoints in capabilities with `ResourceURL` (`resourceType="FeatureInfo"`) and update the `/admin/test` page to read info formats from those entries (with `InfoFormat` fallback) for OpenLayers compatibility.
- Update example tilegeneration configs to enable tile optimization (`post_process` with `optipng`/`jpegoptim` and Pillow `meta_save_options`).
- Document how to combine `post_process` and `meta_save_options` to optimize PNG/JPEG tiles.
- Add `TileMatrixSetLimits` entries in WMTS capabilities when a layer defines a `bbox`, so clients can restrict tile requests to the advertised extent.
- Add `generate-tiles --tile=<z/x/y>` support to generate a specific tile or metatile without preparing a tiles file.
- Expose `--tile` in admin command validation and command help examples.
- Restore per-zoom admin job status counters for PostgreSQL queue jobs by correctly wiring the master generation queue store.
- Fix `generate-controller --status` on PostgreSQL queue configurations so it reports job status instead of failing with a `KeyError`.
- Keep WMS XML error newlines in tile error logs and remove extra spaces in the admin job status header `(date, status)` display.
- Auto-create a PostgreSQL job when `generate-tiles --role=master` runs without `--job-id`, using `User call` as default title and allowing override with `--job-title=<title>`.
- Speed up `generate-tiles --role=master` queue seeding for metatile layers by using per-row metatile scanline intervals instead of full bounding-pyramid scans, reducing candidate metatiles especially on sparse datasets.
- Add support for `layers.<name>.geoms[].datasource` to load geometry masks from a GDAL datasource (for example a Shapefile), with relative paths resolved from the layer configuration file.
- Add layer option `geom_filter` (default `true`) to disable the second geometry intersection filter in the generation pipeline when geometry-based seeding is already sufficient.
- Fix geometry/bbox reprojection edge cases by normalizing bbox axis order before TileMatrixSetLimits and geom filtering, and by honoring PostGIS geometry SRID when present before intersecting with grid extents.
- Reproject `geoms.datasource` geometries from layer CRS to grid CRS like PostGIS geoms, to avoid empty intersections when layer and grid use different SRS.
- Show a clear admin error message when a generation command fails before producing output (for example, an unknown grid), and clarify PostgreSQL job ETA text with explicit units like `2 days 2 hours`.
- Fix PostgreSQL admin retry action so it requeues only errored meta tiles instead of restarting full queue seeding for the whole job.
- Add Python 3.14 support and use the PyPI Mapnik bindings instead of the removed Ubuntu `python3-mapnik` package.
- Mark PostgreSQL metatile queue entries as `error` (instead of deleting them) when a child tile fails during write/store, so generation failures are visible in job status.
- Allow PostgreSQL queue workers to pick meta-tiles from any started job when the current job has only pending meta-tiles, so workers are not blocked waiting for other workers to finish.

Environment variable migration (legacy -> new)

Tile generation:

- `TILEGENERATION_CONFIGFILE` -> `TILECLOUD_CHAIN__CONFIG_FILE`
- `TILEGENERATION_MAIN_CONFIGFILE` -> `TILECLOUD_CHAIN__MAIN_CONFIG_FILE`
- `TILEGENERATION_HOSTSFILE` -> `TILECLOUD_CHAIN__HOSTS_FILE`
- `TILEGENERATION_HOSTS_LIMIT` -> `TILECLOUD_CHAIN__HOSTS_LIMIT`
- `TILEGENERATION_IGNORE_CONFIG_ERROR` -> `TILECLOUD_CHAIN__IGNORE_CONFIG_ERROR`
- `TILEGENERATION_MAX_GENERATION_TIME` -> `TILECLOUD_CHAIN__MAX_GENERATION_TIME`
- `TILEGENERATION_ALLOWED_PROCESS_COMMANDS` -> `TILECLOUD_CHAIN__ALLOWED_PROCESS_COMMANDS`

Logging:

- `LOG_TYPE` -> `TILECLOUD_CHAIN__LOGGING__LOG_TYPE`
- `OTHER_LOG_LEVEL` -> `TILECLOUD_CHAIN__LOGGING__OTHER_LOG_LEVEL`
- `SQL_LOG_LEVEL` -> `TILECLOUD_CHAIN__LOGGING__SQL_LOG_LEVEL`
- `C2CWSGIUTILS_LOG_LEVEL` -> `TILECLOUD_CHAIN__LOGGING__C2CASGIUTILS_LOG_LEVEL`
- `TILECLOUD_LOG_LEVEL` -> `TILECLOUD_CHAIN__LOGGING__TILECLOUD_LOG_LEVEL`
- `TILECLOUD_CHAIN_LOG_LEVEL` -> `TILECLOUD_CHAIN__LOGGING__TILECLOUD_CHAIN_LOG_LEVEL`
- `TILE_SERVER_LOGLEVEL` -> `TILECLOUD_CHAIN__LOGGING__SERVER_LOG_LEVEL`
- `TILE_MAPCACHE_LOGLEVEL` -> `TILECLOUD_CHAIN__LOGGING__MAPCACHE_LOG_LEVEL`
- `CI` -> `TILECLOUD_CHAIN__LOGGING__CI`

Server:

- `FRONTEND` -> `TILECLOUD_CHAIN__FRONTEND`
- `DEVELOPMENT` -> `TILECLOUD_CHAIN__DEVELOPMENT`
- `VISIBLE_ENTRY_POINT` -> `TILECLOUD_CHAIN__ROUTE_PREFIX`

Worker:

- `TILECLOUD_CHAIN_NB_TASKS` -> `TILECLOUD_CHAIN__NB_TASKS`
- `TILECLOUD_CHAIN_MAX_OUTPUT_LENGTH` -> `TILECLOUD_CHAIN__MAX_OUTPUT_LENGTH`
- `TILECLOUD_CHAIN_SLAVE` -> `TILECLOUD_CHAIN__SLAVE`
- `TILECLOUD_CHAIN_OBJGRAPH_LIMIT` -> `TILECLOUD_CHAIN__OBJGRAPH_LIMIT`
- `TILECLOUD_CHAIN_OBJGRAPH_GENE` -> `TILECLOUD_CHAIN__OBJGRAPH_GENE`

Tests:

- `TESTS` -> `TILECLOUD_CHAIN__TESTS`
- `TEST_USER` -> `C2C__AUTH__TEST__USERNAME`

PostgreSQL:

- `TILECLOUD_CHAIN_POSTGRESQL_SCHEMA` -> `TILECLOUD_CHAIN__POSTGRESQL__SCHEMA_NAME`
- `TILECLOUD_CHAIN_SQLALCHEMY_URL` -> `TILECLOUD_CHAIN__POSTGRESQL__SQLALCHEMY_URL`
- `TILECLOUD_CHAIN_OBJGRAPH_POSTGRESQL` -> `TILECLOUD_CHAIN__POSTGRESQL__OBJGRAPH_POSTGRESQL`
- `TILECLOUD_CHAIN_OBJGRAPH_LIMIT` -> `TILECLOUD_CHAIN__POSTGRESQL__OBJGRAPH_LIMIT`

Redis:

- `TILECLOUD_CHAIN_REDIS_URL` -> `TILECLOUD_CHAIN__REDIS__URL`
- `TILECLOUD_CHAIN_REDIS_DB` -> `TILECLOUD_CHAIN__REDIS__DB`
- `TILECLOUD_CHAIN_REDIS_SOCKET_TIMEOUT` -> `TILECLOUD_CHAIN__REDIS__SOCKET_TIMEOUT`
- `TILECLOUD_CHAIN_REDIS_SENTINELS` -> `TILECLOUD_CHAIN__REDIS__SENTINELS`
- `TILECLOUD_CHAIN_REDIS_SERVICE_NAME` -> `TILECLOUD_CHAIN__REDIS__SERVICE_NAME`
- `TILECLOUD_CHAIN_REDIS_SENTINEL_SERVICE_NAME` -> `TILECLOUD_CHAIN__REDIS__SENTINEL_SERVICE_NAME`
- `TILECLOUD_CHAIN_REDIS_OPTIONS` -> `TILECLOUD_CHAIN__REDIS__OPTIONS`
- `TILECLOUD_CHAIN_REDIS_QUEUE` -> `TILECLOUD_CHAIN__REDIS__QUEUE`
- `TILECLOUD_CHAIN_REDIS_TIMEOUT` -> `TILECLOUD_CHAIN__REDIS__TIMEOUT`

Azure:

- `AZURE_STORAGE_CONNECTION_STRING` -> `TILECLOUD_CHAIN__AZURE__STORAGE_CONNECTION_STRING`
- `AZURE_STORAGE_BLOB_CONTAINER_URL` -> `TILECLOUD_CHAIN__AZURE__STORAGE_BLOB_CONTAINER_URL`
- `AZURE_STORAGE_BLOB_VALIDATE_CONTAINER_NAME` -> `TILECLOUD_CHAIN__AZURE__STORAGE_BLOB_VALIDATE_CONTAINER_NAME`
- `AZURE_STORAGE_ACCOUNT_URL` -> `TILECLOUD_CHAIN__AZURE__STORAGE_ACCOUNT_URL`

There is also all the `c2cwsgiutils` environment variables that should be migrated to `c2casgiutils`
See: c2casgiutils [environment variables](https://github.com/camptocamp/c2casgiutils?tab=readme-ov-file#environment-variables) and [correspondences](https://github.com/camptocamp/c2casgiutils/blob/master/C2CWSGIUTILS.md).

## 1.22

- In the layer, `legend_mime`, `legend_extension` and `legends` became deprecated and are replaced by `legend.mime_type`, `legend.extension` and `legend.items`.

## 1.17

- The validator/parser changed, duplicate keys now produce an error and `on`/`off` are no longer considered booleans.
- `--layer=<a_layer>` is no longer used with `--tiles=<path/to/file>` (the layer is read from the tiles file).
- Added support to mutualize the service.
- Added Azure Blob storage support.
- Removed Apache and MapCache.
- Removed `log_format` in `generation` config and switched to logging configuration from `development.ini`.

## 1.16

- The config validator became stricter.

## 1.4

- Added optional `metadata` section to the config file.

## 0.9

- Corrected slash-related issues.
- Improved error handling.
- Added support for one error file per layer.

## 0.8

- Corrected slash-related issues.
- Added `pre_hash_post_process` and `post_process`.
- Added the copy command.

## 0.7

- Added support for different geoms per layer. Configuration changed from:

```yaml
connection: user=www-data password=www-data dbname=<db> host=localhost
sql: <column> AS geom FROM <table>
```

to:

```yaml
connection: user=www-data password=www-data dbname=<db> host=localhost
geoms:
  - sql: <column> AS geom FROM <table>
```

- Migrated from `optparse` to `argparse` and refactored arguments.
- Added Blackberry DB (`bsddb`) support.
- Rewrote the tile server to support all caches, `REST` and `KVP` interfaces, `GetFeatureInfo` requests, and Pyramid/`WSGI` usage.
- Added three proxy/cache bypass strategies:
  - `Cache-Control: no-cache, no-store` and `Pragma: no-cache` (default)
  - Use localhost URL + `Host: <host_name>` header (recommended)
  - Add random `SALT` argument.
- Improved dimensions handling by adding them to WMS requests and adding `--dimensions` to `generate-tiles`.
- Extracted `generate_cost` and `generate_amazon` from `generate_controler`.
- Added legends support.
- Added generation statistics at the end of tile generation.
- Moved EC2 configuration to a separate structure.

### 0.6

- Apache configuration can be generated with `.build/venv/bin/generate-controller --generate-apache-config` for filesystem cache and MapCache.
- Added Windows fixes.
- Added console rewrite (`\r`) for generated tile coordinates logging.
- If no layers are specified in `generation:default_layers`, all layers are generated by default.
- `bbox` values now accept floats.
- Added `--get-bbox` option to get tile bbox.
- Added coveralls support.
- Added `generation:error_file` config option and `--tiles` command option to store and regenerate errored tiles.

### 0.5

- SQS config changed to:

```yaml
layers:
  layer_name:
    sqs:
      # The region where the SQS queue is
      region: eu-west-1
      # The SQS queue name, it should already exists
      queue: the_name
```

- Added debug option (`--debug`).
- The `sql` request can now return a set of geometries in a `geom` column with syntax `<column> AS geom FROM <table>`.
