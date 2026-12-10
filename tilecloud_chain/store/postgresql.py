"""PostgreSQL queue."""

# Copyright (c) 2023-2026 by Camptocamp
# All rights reserved.
#
# Redistribution and use in source and binary forms, with or without
# modification, are permitted provided that the following conditions
# are met:
# 1. Redistributions of source code must retain the above copyright
# notice, this list of conditions and the following disclaimer.
# 2. Redistributions in binary form must reproduce the above copyright
# notice, this list of conditions and the following disclaimer in the
# documentation and/or other materials provided with the distribution.
# 3. Neither the name of Camptocamp nor the names of its contributors may
# be used to endorse or promote products derived from this software
# without specific prior written permission.
#
# THIS SOFTWARE IS PROVIDED BY THE COPYRIGHT HOLDERS AND CONTRIBUTORS "AS IS" AND
# ANY EXPRESS OR IMPLIED WARRANTIES, INCLUDING, BUT NOT LIMITED TO, THE IMPLIED
# WARRANTIES OF MERCHANTABILITY AND FITNESS FOR A PARTICULAR PURPOSE ARE
# DISCLAIMED. IN NO EVENT SHALL <COPYRIGHT HOLDER> BE LIABLE FOR ANY
# DIRECT, INDIRECT, INCIDENTAL, SPECIAL, EXEMPLARY, OR CONSEQUENTIAL DAMAGES
# (INCLUDING, BUT NOT LIMITED TO, PROCUREMENT OF SUBSTITUTE GOODS OR SERVICES;
# LOSS OF USE, DATA, OR PROFITS; OR BUSINESS INTERRUPTION) HOWEVER CAUSED AND
# ON ANY THEORY OF LIABILITY, WHETHER IN CONTRACT, STRICT LIABILITY, OR TORT
# (INCLUDING NEGLIGENCE OR OTHERWISE) ARISING IN ANY WAY OUT OF THE USE OF THIS
# SOFTWARE, EVEN IF ADVISED OF THE POSSIBILITY OF SUCH DAMAGE.

import asyncio
import datetime as dt
import gc
import io
import logging
import os
import shlex
from collections.abc import AsyncIterator
from typing import Any, cast

import objgraph
import sqlalchemy
import sqlalchemy.schema
import sqlalchemy.sql.functions
from anyio import Path
from prometheus_client import Counter, Gauge, Summary
from sqlalchemy import JSON, DateTime, Integer, Unicode, and_, case, delete, select, text, update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column
from tilecloud import Tile, TileCoord

from tilecloud_chain import DatedConfig, configuration, controller, generate
from tilecloud_chain.error import format_error
from tilecloud_chain.settings import settings
from tilecloud_chain.store import AsyncTileStore

_LOGGER = logging.getLogger(__name__)

_NB_MESSAGE_COUNTER = Gauge(
    "tilecloud_postgresql_nb_messages",
    "Number of messages in PostgreSQL",
    ["job_id", "config_filename"],
)
_PENDING_COUNTER = Gauge(
    "tilecloud_postgresql_pending",
    "Number of pending messages in PostgreSQL",
    ["job_id", "config_filename"],
)
_RETRY_COUNTER = Gauge(
    "tilecloud_postgresql_retry",
    "Number of messages to retry in PostgreSQL",
    ["job_id", "config_filename"],
)
_READ_ERROR_COUNTER = Counter(
    "tilecloud_postgresql_read_error",
    "Number of read errors on PostgreSQL",
    ["job_id", "config_filename"],
)
_MAINTENANCE_SUMMARY = Summary("tilecloud_postgresql_maintenance", "Time spent in PostgreSQL maintenance")

# Job status:
# - created: the job has been created
# - pending: during the queue creation
# - started: the job queue is created
# - error: the job finish with an error
# - done: the job is done
# - cancelled: the job is cancelled
# Queue status:
# - created: the meta tile job is created
# - pending: the meta tile is processing
# - retry: the meta tile failed with a transient error and is queued again, it will be
#   processed only when there is no more created meta tiles, and with a slower lane
# - error: the meta tile is in error
_STATUS_CREATED = "created"
_STATUS_STARTED = "started"
_STATUS_ERROR = "error"
_STATUS_DONE = "done"
_STATUS_CANCELLED = "cancelled"
_STATUS_PENDING = "pending"
_STATUS_RETRY = "retry"

_schema = settings.postgresql.schema_name


def _encode_message(metatile: Tile) -> dict[str, Any]:
    metadata = dict(metatile.metadata)
    metadata.pop("postgresql_id", None)
    return {
        "z": metatile.tilecoord.z,
        "x": metatile.tilecoord.x,
        "y": metatile.tilecoord.y,
        "n": metatile.tilecoord.n,
        "metadata": metadata,
    }


def _decode_tilecoord(body: dict[str, Any]) -> TileCoord:
    z = cast("int", body.get("z"))
    x = cast("int", body.get("x"))
    y = cast("int", body.get("y"))
    n = cast("int", body.get("n"))
    return TileCoord(z, x, y, n)


def _decode_message(body: dict[str, Any], **kwargs: Any) -> Tile:
    tilecoord = _decode_tilecoord(body)
    metadata = body.get("metadata", {})
    return Tile(tilecoord, metadata=metadata, **kwargs)


def _format_duration(seconds: int) -> str:
    """Format a duration in a short style."""
    seconds = max(seconds, 0)
    days, rem = divmod(seconds, 86400)
    hours, rem = divmod(rem, 3600)
    minutes, secs = divmod(rem, 60)
    if days == 0 and hours == 0 and minutes == 0:
        second_label = "second" if secs == 1 else "seconds"
        return f"{secs} {second_label}"
    if days > 0:
        day_label = "day" if days == 1 else "days"
        hour_label = "hour" if hours == 1 else "hours"
        return f"{days} {day_label} {hours} {hour_label}"
    if hours > 0:
        return f"{hours}:{minutes:02}"
    return f"{minutes} minutes"


class PostgresqlTileStoreError(Exception):
    """PostgreSQL TileStore Exception."""


class Base(DeclarativeBase):
    """Base class for the SQLAlchemy models."""


class Job(Base):
    """SQLAlchemy model for the jobs."""

    __tablename__ = "job"
    __table_args__ = {"schema": _schema}  # noqa: RUF012

    id: Mapped[int] = mapped_column(Integer, primary_key=True, nullable=False, autoincrement=True)
    name: Mapped[str] = mapped_column(Unicode, nullable=False)
    command: Mapped[str] = mapped_column(Unicode, nullable=False)
    config_filename: Mapped[str] = mapped_column(Unicode, nullable=False)
    status: Mapped[str] = mapped_column(Unicode, nullable=False, default=_STATUS_CREATED, index=True)
    message: Mapped[str | None] = mapped_column(Unicode)
    created_at: Mapped[dt.datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=sqlalchemy.sql.functions.now(),
        index=True,
    )
    started_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True), index=True)
    tiles_started_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))
    meta_tiles_total: Mapped[int] = mapped_column(Integer, nullable=False, default=0)

    def __repr__(self) -> str:
        """Return the representation of the job."""
        return f"Job {self.id} {self.name} [{self.status}]"


class Queue(Base):
    """SQLAlchemy model for the queue entries."""

    __tablename__ = "queue"
    __table_args__ = {"schema": _schema}  # noqa: RUF012

    id: Mapped[int] = mapped_column(Integer, primary_key=True, nullable=False, autoincrement=True)
    job_id: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    zoom: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    status: Mapped[str] = mapped_column(Unicode, nullable=False, default=_STATUS_CREATED, index=True)
    error: Mapped[str | None] = mapped_column(Unicode)
    # number of transient errors already retried, used to limit the automatic retries
    error_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    started_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True), index=True)
    # Like this:
    # {
    #     "x": 0,
    #     "y": 0,
    #     "z": 0,
    #     "n": 5,
    #     "metadata": {},
    # }
    meta_tile: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False)

    def __repr__(self) -> str:
        """Return the representation of the queue entry."""
        return f"Queue {self.job_id}.{self.id} zoom={self.zoom} [{self.status}]"


async def _start_job(
    job_id: int,
    sqlalchemy_url: str,
    allowed_commands: list[str],
    allowed_arguments: list[str],
) -> None:
    engine = create_async_engine(sqlalchemy_url)
    try:
        SessionMaker = async_sessionmaker(engine)  # noqa

        async with SessionMaker() as session:
            result = await session.execute(select(Job).where(Job.id == job_id))
            job = result.scalar()

        if job is None:
            _LOGGER.error("Job %d not found", job_id)
            return

        command = shlex.split(job.command)
        command0 = command[0].replace("_", "-")

        if command0 not in allowed_commands:
            async with SessionMaker() as session:
                result = await session.execute(select(Job).where(Job.id == job_id))
                job = result.scalar()
                if job is None:
                    _LOGGER.error("Job %d not found", job_id)
                    return
                job.status = _STATUS_ERROR
                job.finished_at = dt.datetime.now(tz=dt.UTC)
                job.message = (
                    f"The given command '{command0}' is not allowed, allowed command are: "
                    f"{', '.join(allowed_commands)}"
                )
                await session.commit()
            return

        add_role = False
        arguments = {c.split("=")[0]: c.split("=")[1:] for c in command[1:]}
        if command0 == "generate-tiles":
            add_role = "--get-hash" not in arguments and "--get-bbox" not in arguments

        for arg in arguments:
            if arg.startswith("-") and arg not in allowed_arguments:
                async with SessionMaker() as session:
                    result = await session.execute(select(Job).where(Job.id == job_id))
                    job = result.scalar()
                    if job is None:
                        _LOGGER.error("Job %d not found", job_id)
                        return
                    job.status = _STATUS_ERROR
                    job.finished_at = dt.datetime.now(tz=dt.UTC)
                    job.message = f"The argument {arg} is not allowed, allowed arguments are: {', '.join(allowed_arguments)}"
                    await session.commit()
                return

        final_command = [
            command0,
            f"--config={job.config_filename}",
        ]
        if add_role:
            final_command += ["--role=master", "--quiet", f"--job-id={job.id}"]
        final_command += command[1:]

        display_command = shlex.join(final_command)
        env: dict[str, str] = {**os.environ, "FRONTEND": "noninteractive"}

        main = None
        if final_command[0] in ["generate-tiles", "generate_tiles"]:
            main = generate.async_main
        elif final_command[0] in ["generate-controller", "generate_controller"]:
            main = controller.async_main
        if main is not None:
            # Delete potentially already existing queue entries
            async with SessionMaker() as session:
                await session.execute(delete(Queue).where(Queue.job_id == job_id))
                await session.commit()

            display_command = shlex.join(final_command)
            error = False
            out = io.StringIO()
            try:
                _LOGGER.info("Running the command `%s` using the function directly", display_command)
                await main(final_command, out)
                _LOGGER.info("Successfully ran the command `%s` using the function directly", display_command)
            except SystemExit as exception:
                if exception.code is not None and exception.code != 0:
                    _LOGGER.exception("Error while running the command `%s`", display_command)
                    error = True
            except Exception:  # pylint: disable=broad-exception-caught
                _LOGGER.exception("Error while running the command `%s`", display_command)
                error = True

            async with SessionMaker() as session:
                result = await session.execute(select(Job).where(Job.id == job_id).with_for_update(of=Job))
                job = result.scalar()
                if job is not None:
                    count_result = await session.scalar(
                        select(sqlalchemy.sql.functions.count(Queue.id)).where(Queue.job_id == job_id),
                    )
                    assert count_result is not None
                    job.meta_tiles_total = count_result
                    job.status = _STATUS_ERROR if error else _STATUS_STARTED
                    job.message = out.getvalue()[: settings.max_output_length]
                    if error:
                        job.tiles_started_at = None
                        job.finished_at = dt.datetime.now(tz=dt.UTC)
                await session.commit()
            return

        _LOGGER.info("Run the command `%s`", display_command)

        completed_process = await asyncio.create_subprocess_exec(
            *final_command,
            env=env,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, stderr = await completed_process.communicate()

        async with SessionMaker() as session:
            result = await session.execute(select(Job).where(Job.id == job_id).with_for_update(of=Job))
            job = result.scalar()
            assert job is not None
            job.status = _STATUS_DONE if completed_process.returncode == 0 else _STATUS_ERROR
            job.finished_at = dt.datetime.now(tz=dt.UTC)
            job.message = stdout.decode()
            if stderr:
                job.message += "\nError:\n" + stderr.decode()
            await session.commit()

        if completed_process.returncode != 0:
            _LOGGER.warning(
                "The command `%s` exited with an error code: %s\nstdout:\n%s\nstderr:\n%s",
                display_command,
                completed_process.returncode,
                stdout.decode(),
                stderr.decode(),
            )
    finally:
        await engine.dispose()


class PostgresqlTileStore(AsyncTileStore):
    """PostgreSQL queue."""

    def __init__(
        self,
        allowed_commands: list[str],
        allowed_arguments: list[str],
        max_pending_minutes: int,
        sqlalchemy_url: str,
    ) -> None:
        self.sqlalchemy_url = sqlalchemy_url

        # Used to mix the generation for each the projects
        self.allowed_commands = allowed_commands
        self.allowed_arguments = allowed_arguments
        self.max_pending_minutes = max_pending_minutes
        self._insert_batch_size = max(1, settings.postgresql.queue_insert_batch_size)
        self._insert_buffer: list[dict[str, Any]] = []
        self._insert_lock = asyncio.Lock()
        self._flush_lock = asyncio.Lock()
        self.SessionMaker: async_sessionmaker[AsyncSession] | None = None  # pylint: disable=invalid-name
        self._engine: AsyncEngine | None = None
        self._last_maintenance: dt.datetime | None = None

    async def _flush_put_buffer(self, session: AsyncSession | None = None) -> None:
        async with self._flush_lock:
            rows: list[dict[str, Any]] = []
            async with self._insert_lock:
                if self._insert_buffer:
                    rows = list(self._insert_buffer)

            if not rows:
                return

            try:
                if session is not None:
                    await session.execute(sqlalchemy.insert(Queue), rows)
                else:
                    assert self.SessionMaker is not None
                    async with self.SessionMaker() as current_session:
                        await current_session.execute(sqlalchemy.insert(Queue), rows)
                        await current_session.commit()
            except Exception:
                async with self._insert_lock:
                    self._insert_buffer[:0] = rows
                raise

            async with self._insert_lock:
                if self._insert_buffer[: len(rows)] == rows:
                    del self._insert_buffer[: len(rows)]

    async def init(self) -> None:
        """Initialize the store."""
        self._engine = create_async_engine(self.sqlalchemy_url)

        async def _do_init() -> None:
            assert self._engine is not None
            async with self._engine.connect() as connection:
                await connection.execute(sqlalchemy.schema.CreateSchema(_schema, if_not_exists=True))
                await connection.run_sync(Base.metadata.create_all)

                result = await connection.execute(
                    text(
                        "SELECT column_name FROM information_schema.columns "
                        "WHERE table_schema = :schema AND table_name = 'job' "
                        "AND column_name IN ('tiles_started_at', 'finished_at', 'meta_tiles_total')",
                    ).bindparams(schema=_schema),
                )
                existing_columns = {row[0] for row in result}

                if "tiles_started_at" not in existing_columns:
                    await connection.execute(
                        text(
                            f'ALTER TABLE "{_schema}"."job" ADD COLUMN tiles_started_at TIMESTAMPTZ',
                        ),
                    )
                if "finished_at" not in existing_columns:
                    await connection.execute(
                        text(
                            f'ALTER TABLE "{_schema}"."job" ADD COLUMN finished_at TIMESTAMPTZ',
                        ),
                    )
                if "meta_tiles_total" not in existing_columns:
                    await connection.execute(
                        text(
                            f'ALTER TABLE "{_schema}"."job" '
                            "ADD COLUMN meta_tiles_total INTEGER NOT NULL DEFAULT 0",
                        ),
                    )

                result = await connection.execute(
                    text(
                        "SELECT column_name FROM information_schema.columns "
                        "WHERE table_schema = :schema AND table_name = 'queue' "
                        "AND column_name = 'error_count'",
                    ).bindparams(schema=_schema),
                )
                if not {row[0] for row in result}:
                    await connection.execute(
                        text(
                            f'ALTER TABLE "{_schema}"."queue" '
                            "ADD COLUMN error_count INTEGER NOT NULL DEFAULT 0",
                        ),
                    )
                await connection.commit()

        try:
            await asyncio.wait_for(_do_init(), timeout=settings.postgresql.init_timeout.total_seconds())
        except TimeoutError:
            _LOGGER.warning(
                "Database initialization timed out after %d seconds",
                int(settings.postgresql.init_timeout.total_seconds()),
            )
            raise

        self.SessionMaker = async_sessionmaker(self._engine)  # pylint: disable=invalid-name

    async def create_job(
        self,
        name: str,
        command: str,
        config_filename: Path,
        initial_status: str = _STATUS_CREATED,
    ) -> int:
        """Create a job."""
        assert self.SessionMaker is not None
        async with self.SessionMaker() as session:
            job = Job(
                name=name,
                command=command,
                config_filename=config_filename.as_posix(),
                status=initial_status,
            )
            session.add(job)
            await session.commit()
            await session.refresh(job)
            return job.id

    async def start_job(self, job_id: int) -> None:
        """Mark a pending job as started."""
        assert self.SessionMaker is not None
        async with self.SessionMaker() as session:
            count_result = await session.scalar(
                select(sqlalchemy.sql.functions.count(Queue.id)).where(Queue.job_id == job_id),
            )
            assert count_result is not None
            await session.execute(
                update(Job)
                .where(and_(Job.id == job_id, Job.status == _STATUS_PENDING))
                .values(
                    status=_STATUS_STARTED,
                    started_at=dt.datetime.now(tz=dt.UTC),
                    meta_tiles_total=count_result,
                ),
            )
            await session.commit()

    async def retry(self, job_id: int, config_filename: Path) -> None:
        """Retry a job."""
        assert self.SessionMaker is not None
        async with self.SessionMaker() as session:
            nb_job = await session.scalar(
                select(sqlalchemy.sql.functions.count(Job.id)).where(
                    and_(
                        Job.id == job_id,
                        Job.status == _STATUS_ERROR,
                        Job.config_filename == config_filename.as_posix(),
                    ),
                ),
            )
            if nb_job == 0:
                message = f"Job {job_id} not found with the correct status, for the host"
                raise PostgresqlTileStoreError(message)
            await session.execute(
                update(Queue)
                .where(and_(Queue.job_id == job_id, Queue.status == _STATUS_ERROR))
                .values(status=_STATUS_CREATED, error=""),
            )
            count_result = await session.scalar(
                select(sqlalchemy.sql.functions.count(Queue.id)).where(Queue.job_id == job_id),
            )
            assert count_result is not None
            await session.execute(
                update(Job)
                .where(Job.id == job_id)
                .values(
                    status=_STATUS_STARTED,
                    tiles_started_at=None,
                    finished_at=None,
                    meta_tiles_total=count_result,
                ),
            )
            await session.commit()

    async def cancel(self, job_id: int, config_filename: Path) -> None:
        """Cancel a job."""
        assert self.SessionMaker is not None
        async with self.SessionMaker() as session:
            result = await session.execute(
                select(Job).where(
                    and_(
                        Job.id == job_id,
                        Job.status == _STATUS_STARTED,
                        Job.config_filename == config_filename.as_posix(),
                    ),
                ),
            )
            job = result.scalar()
            if job is None:
                message = f"Job {job_id} not found, with the correct status, for the host"
                raise PostgresqlTileStoreError(message)
            await session.execute(
                delete(Queue).where(
                    and_(
                        Queue.job_id == job_id,
                        Queue.status.in_((_STATUS_CREATED, _STATUS_RETRY)),
                    ),
                ),
            )
            await session.execute(
                update(Job)
                .where(Job.id == job_id)
                .values(status=_STATUS_CANCELLED, finished_at=dt.datetime.now(tz=dt.UTC))
            )
            await session.commit()

    async def get_status(
        self,
        config_filename: Path,
    ) -> list[tuple[Job, list[dict[str, int]], list[str], str | None, str | None]]:
        """
        Get the jobs.

        Return a list of tuple with:
        - the job
        - the status of the job
        - the last 5 meta tiles errors
        - an estimated remaining time (for started jobs)
        - the total duration (for finished jobs)
        """
        assert self.SessionMaker is not None
        result: list[tuple[Job, list[dict[str, int]], list[str], str | None, str | None]] = []
        async with self.SessionMaker() as session:
            now = dt.datetime.now(tz=dt.UTC)
            jobs_result = await session.execute(
                select(Job)
                .where(Job.config_filename == config_filename.as_posix())
                .order_by(Job.created_at.desc()),
            )
            jobs = list(jobs_result.scalars())
            if not jobs:
                return result

            job_ids = [job.id for job in jobs]
            queue_statuses = (_STATUS_CREATED, _STATUS_PENDING, _STATUS_RETRY, _STATUS_ERROR)
            status_labels = {
                _STATUS_CREATED: "generate",
                _STATUS_PENDING: "pending",
                _STATUS_RETRY: "retry",
                _STATUS_ERROR: "error",
            }

            statuses_result = await session.execute(
                select(
                    Queue.job_id,
                    Queue.zoom,
                    Queue.status,
                    sqlalchemy.sql.functions.count(Queue.id),
                )
                .where(
                    and_(
                        Queue.job_id.in_(job_ids),
                        Queue.status.in_(queue_statuses),
                    ),
                )
                .group_by(Queue.job_id, Queue.zoom, Queue.status),
            )
            status_by_job: dict[int, dict[int, dict[str, int]]] = {}
            for job_id, zoom, queue_status, count in statuses_result:
                label = status_labels.get(queue_status)
                if label is None:
                    continue
                status_by_job.setdefault(job_id, {}).setdefault(zoom, {})[label] = count

            ranked_errors = (
                select(
                    Queue.job_id.label("job_id"),
                    Queue.meta_tile.label("meta_tile"),
                    Queue.error.label("error"),
                    sqlalchemy.func.row_number()
                    .over(partition_by=Queue.job_id, order_by=Queue.started_at.desc())
                    .label("rank"),
                )
                .where(and_(Queue.job_id.in_(job_ids), Queue.status == _STATUS_ERROR))
                .subquery()
            )
            errors_result = await session.execute(
                select(
                    ranked_errors.c.job_id,
                    ranked_errors.c.meta_tile,
                    ranked_errors.c.error,
                )
                .where(ranked_errors.c.rank <= 5)
                .order_by(ranked_errors.c.job_id.asc(), ranked_errors.c.rank.asc()),
            )
            errors_by_job: dict[int, list[str]] = {}
            for job_id, meta_tile, error in errors_result:
                errors_by_job.setdefault(job_id, []).append(f"{_decode_tilecoord(meta_tile)}: {error}")

            for job in jobs:
                result_by_zoom_level = status_by_job.get(job.id, {})
                status = [{"zoom": zoom, **data} for zoom, data in sorted(result_by_zoom_level.items())]

                nb_generate = sum(data.get("generate", 0) for data in result_by_zoom_level.values())
                nb_pending = sum(data.get("pending", 0) for data in result_by_zoom_level.values())
                nb_retry = sum(data.get("retry", 0) for data in result_by_zoom_level.values())
                nb_error = sum(data.get("error", 0) for data in result_by_zoom_level.values())

                eta: str | None = None
                if (
                    job.status == _STATUS_STARTED
                    and job.tiles_started_at is not None
                    and job.meta_tiles_total > 0
                ):
                    remaining = min(nb_generate + nb_pending + nb_retry + nb_error, job.meta_tiles_total)
                    processed = max(job.meta_tiles_total - remaining, 0)
                    elapsed_seconds = int((now - job.tiles_started_at).total_seconds())
                    if processed > 0 and elapsed_seconds > 0:
                        eta = _format_duration(int((remaining * elapsed_seconds) / processed))
                    elif remaining == 0:
                        eta = _format_duration(0)

                duration: str | None = None
                if (
                    job.status in (_STATUS_DONE, _STATUS_ERROR, _STATUS_CANCELLED)
                    and job.finished_at is not None
                ):
                    duration = _format_duration(int((job.finished_at - job.created_at).total_seconds()))

                result.append((job, status, errors_by_job.get(job.id, []), eta, duration))
        return result

    async def _maintenance(self) -> None:
        """
        Manage the queue.

        - Create the job queue
        - Update the job status (error or done) on finish
        - manage the too long pending tile generation
        - Create the job list to be process

        Run at most once per `settings.postgresql.maintenance_interval` seconds.
        """
        assert self.SessionMaker is not None

        now = dt.datetime.now(tz=dt.UTC)
        if self._last_maintenance is not None and now - self._last_maintenance < dt.timedelta(
            seconds=settings.postgresql.maintenance_interval,
        ):
            return
        self._last_maintenance = now

        _LOGGER.debug("Start maintenance")

        await self._flush_put_buffer()
        with _MAINTENANCE_SUMMARY.time():
            # Restart the too long pending jobs (queue generation)
            async with self.SessionMaker() as session:
                await session.execute(
                    update(Job)
                    .where(
                        and_(
                            Job.status == _STATUS_PENDING,
                            Job.started_at
                            < dt.datetime.now(tz=dt.UTC) - dt.timedelta(minutes=self.max_pending_minutes),
                        ),
                    )
                    .values(status=_STATUS_CREATED),
                )
                await session.commit()

            # Create the job queue (one per config file)
            async with self.SessionMaker() as session:
                result = await session.execute(
                    select(Job.config_filename.distinct()).where(Job.status == _STATUS_STARTED)
                )
                config_filenames = set(result.scalars())
                result = await session.execute(
                    select(Job.config_filename.distinct()).where(Job.status == _STATUS_CREATED)
                )
                config_filenames_new = set(result.scalars())
                config_filenames_gen = config_filenames_new - config_filenames
            for config_filename in config_filenames_gen:
                job_id = -1
                async with self.SessionMaker() as session:
                    result_job = await session.execute(
                        select(Job)
                        .with_for_update(of=Job, skip_locked=True)
                        .where(and_(Job.status == _STATUS_CREATED, Job.config_filename == config_filename))
                        .order_by(Job.created_at)
                        .limit(1),
                    )
                    job = result_job.scalar()
                    if job is not None:
                        job_id = job.id
                        job.status = _STATUS_PENDING
                        job.started_at = dt.datetime.now(tz=dt.UTC)
                        job.tiles_started_at = None
                        job.meta_tiles_total = 0
                        await session.commit()
                if job_id != -1:
                    await _start_job(
                        job_id,
                        self.sqlalchemy_url,
                        self.allowed_commands,
                        self.allowed_arguments,
                    )

            # Update the job status (error or done) on finish
            async with self.SessionMaker() as session:
                result_job = await session.execute(
                    select(Job)
                    .with_for_update(of=Job, skip_locked=True)
                    .where(Job.status == _STATUS_STARTED)
                    .order_by(Job.created_at),
                )
                for job in result_job.scalars():
                    nb_messages = await session.scalar(
                        select(sqlalchemy.sql.functions.count(Queue.id)).where(
                            and_(Queue.status == _STATUS_CREATED, Queue.job_id == job.id),
                        ),
                    )
                    assert nb_messages is not None
                    _NB_MESSAGE_COUNTER.labels(job.id, job.config_filename).set(1.0 * nb_messages)
                    nb_pending = await session.scalar(
                        select(sqlalchemy.sql.functions.count(Queue.id)).where(
                            and_(Queue.status == _STATUS_PENDING, Queue.job_id == job.id),
                        ),
                    )
                    assert nb_pending is not None
                    _PENDING_COUNTER.labels(job.id, job.config_filename).set(1.0 * nb_pending)
                    nb_retry = await session.scalar(
                        select(sqlalchemy.sql.functions.count(Queue.id)).where(
                            and_(Queue.status == _STATUS_RETRY, Queue.job_id == job.id),
                        ),
                    )
                    assert nb_retry is not None
                    _RETRY_COUNTER.labels(job.id, job.config_filename).set(1.0 * nb_retry)
                    if nb_messages == 0 and nb_pending == 0 and nb_retry == 0:
                        count_result = await session.scalar(
                            select(sqlalchemy.sql.functions.count(Queue.id)).where(
                                and_(
                                    Queue.status == _STATUS_ERROR,
                                    Queue.job_id == job.id,
                                ),
                            ),
                        )
                        if count_result != 0:
                            job.status = _STATUS_ERROR
                        else:
                            job.status = _STATUS_DONE
                        job.finished_at = dt.datetime.now(tz=dt.UTC)
                await session.commit()
            async with self.SessionMaker() as session:
                too_old = dt.datetime.now(tz=dt.UTC) - dt.timedelta(minutes=self.max_pending_minutes)
                # Restart the too long pending meta tiles which already failed with a transient
                # error on the slower retry lane, the others on the standard lane
                await session.execute(
                    update(Queue)
                    .where(
                        and_(
                            Queue.status == _STATUS_PENDING,
                            Queue.started_at < too_old,
                            Queue.error_count > 0,
                        ),
                    )
                    .values(status=_STATUS_RETRY),
                )
                await session.execute(
                    update(Queue)
                    .where(
                        and_(
                            Queue.status == _STATUS_PENDING,
                            Queue.started_at < too_old,
                            Queue.error_count == 0,
                        ),
                    )
                    .values(status=_STATUS_CREATED),
                )
                await session.commit()

    async def list(self) -> AsyncIterator[Tile]:
        """List the meta tiles in the queue."""
        assert self.SessionMaker is not None
        # Used to balance the generation between the config files
        config_filenames: set[str] = set()
        nb_iter = 0
        while True:
            await self._flush_put_buffer()

            if nb_iter >= 1000 or not config_filenames:
                nb_iter = 0

                await self._maintenance()

                async with self.SessionMaker() as session:
                    result = await session.execute(
                        select(Job.config_filename.distinct()).where(Job.status == _STATUS_STARTED)
                    )
                    config_filenames = set(result.scalars())

                if not config_filenames:
                    await asyncio.sleep(10)
            else:
                nb_iter += 1

            current_config_filenames = set(config_filenames)
            has_tile = False
            for config_filename in current_config_filenames:
                try:
                    if settings.postgresql.objgraph_postgresql:
                        for generation in range(3):
                            gc.collect(generation)
                        values = [
                            f"{name}: {number} {diff}"
                            for name, number, diff in objgraph.growth(
                                limit=settings.postgresql.objgraph_limit,
                            )
                        ]
                        if values:
                            _LOGGER.debug("Objgraph growth in postgresql:\n%s", "\n".join(values))

                    async with self.SessionMaker() as session:
                        result_queue = await session.execute(
                            select(Queue)
                            .join(Job, Queue.job_id == Job.id)
                            .with_for_update(of=Queue, skip_locked=True)
                            .order_by(
                                Job.created_at.asc(),
                                # the meta tiles to retry are processed only when there is no
                                # more meta tile to generate, the retry is slower than the
                                # initial generation
                                case((Queue.status == _STATUS_CREATED, 0), else_=1).asc(),
                                Queue.id.asc(),
                            )
                            .where(
                                and_(
                                    Queue.status.in_((_STATUS_CREATED, _STATUS_RETRY)),
                                    Job.status == _STATUS_STARTED,
                                    Job.config_filename == config_filename,
                                )
                            )
                            .limit(1),
                        )
                        sqlalchemy_tile = result_queue.scalar()
                        if sqlalchemy_tile is None:
                            config_filenames.remove(config_filename)
                            continue
                        job_id = sqlalchemy_tile.job_id
                        is_retry = sqlalchemy_tile.status == _STATUS_RETRY
                        sqlalchemy_tile.status = _STATUS_PENDING
                        now = dt.datetime.now(tz=dt.UTC)
                        sqlalchemy_tile.started_at = now
                        await session.execute(
                            update(Job)
                            .where(
                                and_(
                                    Job.id == job_id,
                                    Job.status == _STATUS_STARTED,
                                    Job.tiles_started_at.is_(None),
                                ),
                            )
                            .values(tiles_started_at=now),
                        )
                        meta_tile = _decode_message(
                            sqlalchemy_tile.meta_tile,
                            postgresql_id=sqlalchemy_tile.id,
                            is_retry=is_retry,
                        )
                        await session.commit()
                    has_tile = True
                    yield meta_tile
                except Exception:  # pylint: disable=broad-except
                    _LOGGER.exception("Error while reading from Postgres")
                    _READ_ERROR_COUNTER.labels(job_id or -1, config_filename or "unknown").inc()
                    await asyncio.sleep(1)
            # Wait a little when there is nothing to consume, to don't loop actively on the database
            if current_config_filenames and not has_tile:
                await asyncio.sleep(1)

    async def put_one(self, tile: Tile) -> Tile:
        """Put the meta tile in the queue."""
        assert self.SessionMaker is not None
        should_flush = False
        async with self._insert_lock:
            self._insert_buffer.append(
                {
                    "job_id": tile.metadata["job_id"],
                    "zoom": tile.tilecoord.z,
                    "meta_tile": _encode_message(tile),
                },
            )
            should_flush = len(self._insert_buffer) >= self._insert_batch_size
        if should_flush:
            async with self.SessionMaker() as session:
                await self._flush_put_buffer(session)
                await session.commit()
        return tile

    async def close(self) -> None:
        """Flush pending queue inserts and close the engine."""
        await self._flush_put_buffer()
        if self._engine is not None:
            await self._engine.dispose()

    async def delete_one(self, tile: Tile) -> Tile:
        """Delete the meta tile from the queue."""
        assert self.SessionMaker is not None
        async with self.SessionMaker() as session:
            if tile.error:
                formatted_error = format_error(tile.error)
                if isinstance(tile.error, Exception):
                    _LOGGER.warning(
                        "Error while processing the tile %s %s:\n%s",
                        tile.tilecoord,
                        tile.formated_metadata,
                        formatted_error,
                        exc_info=tile.error,
                    )

                if not hasattr(tile, "postgresql_id"):
                    _LOGGER.error(
                        "The tile %s %s does not have the postgresql_id attribute",
                        tile.tilecoord,
                        tile.formated_metadata,
                    )
                    return tile
                result = await session.execute(
                    select(Queue)
                    .where(and_(Queue.status == _STATUS_PENDING, Queue.id == tile.postgresql_id))
                    .with_for_update(of=Queue),
                )
                sqlalchemy_tile = result.scalar()
                if sqlalchemy_tile is not None:
                    if getattr(tile, "retryable", False) and sqlalchemy_tile.error_count < getattr(
                        tile,
                        "retry_attempts",
                        0,
                    ):
                        # a transient error, most likely on a heavy tile, the meta tile is queued
                        # again on the slower retry lane, processed only when there is no more
                        # meta tile to generate, with a lower concurrency on its host
                        sqlalchemy_tile.status = _STATUS_RETRY
                        sqlalchemy_tile.error_count += 1
                    else:
                        sqlalchemy_tile.status = _STATUS_ERROR
                    sqlalchemy_tile.error = formatted_error
                    await session.commit()
            else:
                if not hasattr(tile, "postgresql_id"):
                    _LOGGER.error(
                        "The tile %s %s does not have the postgresql_id attribute",
                        tile.tilecoord,
                        tile.formated_metadata,
                    )
                    return tile

                await session.execute(
                    delete(Queue).where(
                        and_(Queue.status == _STATUS_PENDING, Queue.id == tile.postgresql_id),
                    ),
                )
                await session.commit()
        return tile

    async def get_one(self, tile: Tile) -> Tile:
        """Get the meta tile from the queue."""
        raise NotImplementedError


async def get_postgresql_queue_store(config: DatedConfig) -> PostgresqlTileStore:
    """Get the postgreSQL queue tile store."""
    conf = config.config.get("postgresql", {})
    sqlalchemy_url = settings.postgresql.sqlalchemy_url or conf.get("sqlalchemy_url")
    assert sqlalchemy_url is not None

    tilestore = PostgresqlTileStore(
        max_pending_minutes=conf.get("max_pending_minutes", configuration.MAX_PENDING_MINUTES_DEFAULT),
        sqlalchemy_url=sqlalchemy_url,
        allowed_commands=config.config.get("server", {}).get(
            "allowed_commands",
            configuration.ALLOWED_COMMANDS_DEFAULT,
        ),
        allowed_arguments=config.config.get("server", {}).get(
            "allowed_arguments",
            configuration.ALLOWED_ARGUMENTS_DEFAULT,
        ),
    )
    await tilestore.init()
    return tilestore
