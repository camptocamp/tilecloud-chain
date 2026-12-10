# Copyright (c) 2026 by Camptocamp
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
import pytest_asyncio
from anyio import Path as AnyioPath
from sqlalchemy import and_
from sqlalchemy.engine import create_engine
from sqlalchemy.orm import sessionmaker
from tilecloud import Tile, TileCoord

from tilecloud_chain import DatedConfig, TileGeneration, controller
from tilecloud_chain.settings import settings
from tilecloud_chain.store.postgresql import (
    _STATUS_CANCELLED,
    _STATUS_CREATED,
    _STATUS_DONE,
    _STATUS_ERROR,
    _STATUS_PENDING,
    _STATUS_RETRY,
    _STATUS_STARTED,
    Job,
    PostgresqlTileStore,
    Queue,
    _format_duration,
    get_postgresql_queue_store,
)


@pytest_asyncio.fixture
async def tilestore() -> PostgresqlTileStore:
    return await get_postgresql_queue_store(DatedConfig({}, 0, "config.yaml"))


@pytest.fixture
def SessionMaker() -> sessionmaker:
    engine = create_engine(os.environ["TILECLOUD_CHAIN__POSTGRESQL__SQLALCHEMY_URL"])
    return sessionmaker(engine)  # noqa


@pytest_asyncio.fixture
async def queue(SessionMaker: sessionmaker, tilestore: PostgresqlTileStore) -> tuple[int, int, int]:
    with SessionMaker() as session:
        for job in session.query(Job).filter(Job.name == "test").all():
            session.delete(job)
        session.commit()
    await tilestore.create_job("test", "generate-tiles", Path("config.yaml"))
    with SessionMaker() as session:
        job = session.query(Job).filter(Job.name == "test").one()
        job.status = _STATUS_STARTED
        job_id = job.id
        session.commit()

    await tilestore.put_one(
        Tile(
            TileCoord(0, 0, 0),
            metadata={
                "job_id": job_id,
            },
        ),
    )
    await tilestore.put_one(
        Tile(
            TileCoord(1, 0, 0),
            metadata={
                "job_id": job_id,
            },
        ),
    )
    await tilestore.close()

    with SessionMaker() as session:
        metatile_0_id = session.query(Queue.id).filter(and_(Queue.job_id == job_id, Queue.zoom == 0)).one()[0]
        metatile_1_id = session.query(Queue.id).filter(and_(Queue.job_id == job_id, Queue.zoom == 1)).one()[0]

    yield job_id, metatile_0_id, metatile_1_id

    with SessionMaker() as session:
        session.query(Queue).filter(Queue.job_id == job_id).delete()
        session.query(Job).filter(Job.id == job_id).delete()
        session.commit()


@pytest.mark.asyncio
async def test_retry(queue: tuple[int, int, int], SessionMaker: sessionmaker, tilestore: PostgresqlTileStore):
    job_id, _, _ = queue

    tile_1 = await anext(tilestore.list())
    tile_2 = await anext(tilestore.list())

    tile_1.error = "test error"

    await tilestore.delete_one(tile_1)
    await tilestore.delete_one(tile_2)

    with SessionMaker() as session:
        metatiles = session.query(Queue).filter(Queue.job_id == job_id).all()
        assert len(metatiles) == 1
        assert metatiles[0].error == "test error"

    # The maintenance was already run by list(), force a new run
    tilestore._last_maintenance = None
    await tilestore._maintenance()

    with SessionMaker() as session:
        job = session.query(Job).filter(Job.id == job_id).one()
        assert job.status == _STATUS_ERROR
        assert job.finished_at is not None

    await tilestore.retry(job_id, Path("config.yaml"))

    with SessionMaker() as session:
        job = session.query(Job).filter(Job.id == job_id).one()
        assert job.status == _STATUS_STARTED
        assert job.tiles_started_at is None
        assert job.finished_at is None
        assert job.meta_tiles_total == 1
        metatiles = session.query(Queue).filter(Queue.job_id == job_id).all()
        assert len(metatiles) == 1
        assert metatiles[0].status == _STATUS_CREATED


@pytest.mark.asyncio
async def test_tiles_started_at_set_on_first_tile(
    queue: tuple[int, int, int],
    SessionMaker: sessionmaker,
    tilestore: PostgresqlTileStore,
):
    job_id, _, _ = queue
    with SessionMaker() as session:
        job = session.query(Job).filter(Job.id == job_id).one()
        assert job.tiles_started_at is None

    _ = await anext(tilestore.list())

    with SessionMaker() as session:
        job = session.query(Job).filter(Job.id == job_id).one()
        assert job.tiles_started_at is not None


@pytest.mark.asyncio
async def test_start_job_sets_meta_tiles_total(
    queue: tuple[int, int, int],
    SessionMaker: sessionmaker,
    tilestore: PostgresqlTileStore,
) -> None:
    job_id, _, _ = queue
    with SessionMaker() as session:
        job = session.query(Job).filter(Job.id == job_id).one()
        job.status = _STATUS_PENDING
        job.meta_tiles_total = 0
        session.commit()

    await tilestore.start_job(job_id)

    with SessionMaker() as session:
        job = session.query(Job).filter(Job.id == job_id).one()
        assert job.status == _STATUS_STARTED
        assert job.meta_tiles_total == 2


@pytest.mark.asyncio
async def test_get_status_with_eta(
    queue: tuple[int, int, int],
    SessionMaker: sessionmaker,
    tilestore: PostgresqlTileStore,
):
    job_id, _metatile_0_id, _metatile_1_id = queue
    with SessionMaker() as session:
        job = session.query(Job).filter(Job.id == job_id).one()
        job.meta_tiles_total = 10
        job.tiles_started_at = datetime.now(tz=UTC) - timedelta(seconds=100)
        session.commit()

    statuses = await tilestore.get_status(Path("config.yaml"))
    status = next(status for status in statuses if status[0].id == job_id)
    assert status[3] is not None


@pytest.mark.asyncio
async def test_get_status_with_eta_when_remaining_exceeds_total(
    queue: tuple[int, int, int],
    SessionMaker: sessionmaker,
    tilestore: PostgresqlTileStore,
):
    job_id, _metatile_0_id, _metatile_1_id = queue
    with SessionMaker() as session:
        job = session.query(Job).filter(Job.id == job_id).one()
        job.meta_tiles_total = 1
        job.tiles_started_at = datetime.now(tz=UTC) - timedelta(seconds=100)
        session.commit()

    statuses = await tilestore.get_status(Path("config.yaml"))
    status = next(status for status in statuses if status[0].id == job_id)
    assert status[3] is None


def test_format_duration_days_hours_text() -> None:
    assert _format_duration(2 * 86400 + 2 * 3600) == "2 days 2 hours"


def test_format_duration_one_day_one_hour_text() -> None:
    assert _format_duration(86400 + 3600) == "1 day 1 hour"


def test_format_duration_seconds_text() -> None:
    assert _format_duration(0) == "0 seconds"
    assert _format_duration(1) == "1 second"
    assert _format_duration(45) == "45 seconds"


def test_format_duration_minutes_unchanged_for_over_a_minute() -> None:
    assert _format_duration(60) == "1 minutes"
    assert _format_duration(59 * 60 + 59) == "59 minutes"


@pytest.mark.asyncio
async def test_cancel(
    queue: tuple[int, int, int],
    SessionMaker: sessionmaker,
    tilestore: PostgresqlTileStore,
):
    job_id, _, _ = queue

    tile_1 = await anext(tilestore.list())

    await tilestore.delete_one(tile_1)

    with SessionMaker() as session:
        metatiles = session.query(Queue).filter(Queue.job_id == job_id).all()
        assert len(metatiles) == 1

    await tilestore.cancel(job_id, Path("config.yaml"))

    with SessionMaker() as session:
        metatiles = session.query(Queue).filter(Queue.job_id == job_id).all()
        assert len(metatiles) == 0
        job = session.query(Job).filter(Job.id == job_id).one()
        assert job.status == _STATUS_CANCELLED
        assert job.finished_at is not None


@pytest.mark.asyncio
async def test_maintenance_status_done(
    queue: tuple[int, int, int],
    SessionMaker: sessionmaker,
    tilestore: PostgresqlTileStore,
):
    job_id, _, _ = queue

    tile_1 = await anext(tilestore.list())
    tile_2 = await anext(tilestore.list())

    await tilestore.delete_one(tile_1)
    await tilestore.delete_one(tile_2)

    with SessionMaker() as session:
        metatiles = session.query(Queue).filter(Queue.job_id == job_id).all()
        assert len(metatiles) == 0

    # The maintenance was already run by list(), force a new run
    tilestore._last_maintenance = None
    await tilestore._maintenance()

    with SessionMaker() as session:
        job = session.query(Job).filter(Job.id == job_id).one()
        assert job.status == _STATUS_DONE
        assert job.finished_at is not None


@pytest.mark.asyncio
async def test_get_status_with_duration(
    queue: tuple[int, int, int],
    SessionMaker: sessionmaker,
    tilestore: PostgresqlTileStore,
):
    job_id, _, _ = queue

    tile_1 = await anext(tilestore.list())
    tile_2 = await anext(tilestore.list())

    await tilestore.delete_one(tile_1)
    await tilestore.delete_one(tile_2)

    # The maintenance was already run by list(), force a new run
    tilestore._last_maintenance = None
    await tilestore._maintenance()

    statuses = await tilestore.get_status(Path("config.yaml"))
    status = next(status for status in statuses if status[0].id == job_id)
    assert status[3] is None
    assert status[4] is not None


@pytest.mark.asyncio
async def test_maintenance_pending_tile(
    queue: tuple[int, int, int],
    SessionMaker: sessionmaker,
    tilestore: PostgresqlTileStore,
):
    _job_id, metatile_0_id, metatile_1_id = queue

    with SessionMaker() as session:
        metatile_0 = session.query(Queue).filter(Queue.id == metatile_0_id).one()
        metatile_0.status = _STATUS_PENDING
        metatile_0.started_at = datetime.now(tz=UTC) - timedelta(hours=1)
        metatile_1 = session.query(Queue).filter(Queue.id == metatile_1_id).one()
        metatile_1.status = _STATUS_PENDING
        metatile_1.started_at = datetime.now(tz=UTC) - timedelta(hours=1)
        session.commit()

    await tilestore._maintenance()
    with SessionMaker() as session:
        metatile_0 = session.query(Queue).filter(Queue.id == metatile_0_id).one()
        assert metatile_0.status == _STATUS_CREATED
        metatile_1 = session.query(Queue).filter(Queue.id == metatile_1_id).one()
        assert metatile_1.status == _STATUS_CREATED


@pytest.mark.asyncio
async def test_maintenance_pending_job(
    queue: tuple[int, int, int],
    SessionMaker: sessionmaker,
    tilestore: PostgresqlTileStore,
):
    job_id, _metatile_0_id, _metatile_1_id = queue
    with SessionMaker() as session:
        job = session.query(Job).filter(Job.id == job_id).one()
        job.status = _STATUS_PENDING
        job.started_at = datetime.now(tz=UTC) - timedelta(hours=1)

    await tilestore._maintenance()

    with SessionMaker() as session:
        job = session.query(Job).filter(Job.id == job_id).one()
        assert job.status == _STATUS_STARTED


@pytest.mark.asyncio
async def test_put_one_batch_insert(SessionMaker: sessionmaker, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings.postgresql, "queue_insert_batch_size", 2)
    tilestore = await get_postgresql_queue_store(DatedConfig({}, 0, "config.yaml"))

    await tilestore.create_job("test-batch", "generate-tiles", Path("config.yaml"))
    with SessionMaker() as session:
        job = session.query(Job).filter(Job.name == "test-batch").one()
        job.status = _STATUS_STARTED
        job_id = job.id
        session.commit()

    await tilestore.put_one(Tile(TileCoord(0, 0, 0), metadata={"job_id": job_id}))
    with SessionMaker() as session:
        assert session.query(Queue).filter(Queue.job_id == job_id).count() == 0

    await tilestore.put_one(Tile(TileCoord(1, 0, 0), metadata={"job_id": job_id}))
    with SessionMaker() as session:
        assert session.query(Queue).filter(Queue.job_id == job_id).count() == 2

    await tilestore.put_one(Tile(TileCoord(2, 0, 0), metadata={"job_id": job_id}))
    with SessionMaker() as session:
        assert session.query(Queue).filter(Queue.job_id == job_id).count() == 2

    await tilestore.close()
    with SessionMaker() as session:
        assert session.query(Queue).filter(Queue.job_id == job_id).count() == 3
        session.query(Queue).filter(Queue.job_id == job_id).delete()
        session.query(Job).filter(Job.id == job_id).delete()
        session.commit()


@pytest.mark.asyncio
async def test_controller_status_postgresql(SessionMaker: sessionmaker) -> None:
    config_filename = AnyioPath(str(Path(__file__).parent / "tilegeneration/test-postgresql.yaml"))
    gene = TileGeneration(config_filename, configure_logging=False)
    await gene.ainit()
    job_id = None
    try:
        status_lines = await controller.get_status(gene)
        assert "Number of jobs: 0" in status_lines

        tilestore = await get_postgresql_queue_store(DatedConfig({}, 0, config_filename))
        await tilestore.create_job(
            "status-job",
            "generate-tiles --layer=point",
            config_filename,
        )
        with SessionMaker() as session:
            job = session.query(Job).filter(Job.name == "status-job").one()
            job.status = _STATUS_STARTED
            job_id = job.id
            session.commit()

        await tilestore.put_one(Tile(TileCoord(0, 0, 0), metadata={"job_id": job_id}))
        await tilestore.close()

        status_lines = await controller.get_status(gene)
        status_text = "\n".join(status_lines)
        assert "Number of jobs:" in status_text
        assert f"Job {job_id} (status-job) [started]" in status_text
        assert "  To generate: 1" in status_text
    finally:
        if job_id is not None:
            with SessionMaker() as session:
                session.query(Queue).filter(Queue.job_id == job_id).delete()
                session.query(Job).filter(Job.id == job_id).delete()
                session.commit()
        await gene.close()


@pytest.mark.asyncio
async def test_list_picks_next_job_when_first_job_has_only_pending_metatiles(
    SessionMaker: sessionmaker,
    tilestore: PostgresqlTileStore,
):
    """When a job has only pending meta-tiles, list() should pick from the next job."""
    with SessionMaker() as session:
        for job in session.query(Job).filter(Job.name.in_(["test-job-1", "test-job-2"])).all():
            session.delete(job)
        session.commit()

    await tilestore.create_job("test-job-1", "generate-tiles", Path("config.yaml"))
    await tilestore.create_job("test-job-2", "generate-tiles", Path("config.yaml"))

    with SessionMaker() as session:
        job1 = session.query(Job).filter(Job.name == "test-job-1").one()
        job2 = session.query(Job).filter(Job.name == "test-job-2").one()
        job1.status = _STATUS_STARTED
        job2.status = _STATUS_STARTED
        job1_id = job1.id
        job2_id = job2.id
        session.commit()

    await tilestore.put_one(
        Tile(TileCoord(0, 0, 0), metadata={"job_id": job1_id}),
    )
    await tilestore.put_one(
        Tile(TileCoord(1, 0, 0), metadata={"job_id": job2_id}),
    )
    await tilestore.close()

    with SessionMaker() as session:
        session.query(Queue).filter(Queue.job_id == job1_id).update(
            {Queue.status: _STATUS_PENDING},
        )
        session.commit()

    await tilestore._maintenance()

    tile = await anext(tilestore.list())
    assert tile.tilecoord.z == 1
    assert tile.metadata["job_id"] == job2_id

    with SessionMaker() as session:
        session.query(Queue).filter(Queue.job_id.in_([job1_id, job2_id])).delete()
        session.query(Job).filter(Job.id.in_([job1_id, job2_id])).delete()
        session.commit()


@pytest.mark.asyncio
async def test_maintenance_rate_limit(
    queue: tuple[int, int, int],
    SessionMaker: sessionmaker,
    tilestore: PostgresqlTileStore,
    monkeypatch: pytest.MonkeyPatch,
):
    """The maintenance is run at most once per maintenance_interval."""
    _job_id, metatile_0_id, metatile_1_id = queue
    metatile_ids = (metatile_0_id, metatile_1_id)

    def set_pending_expired() -> None:
        with SessionMaker() as session:
            for metatile_id in metatile_ids:
                metatile = session.query(Queue).filter(Queue.id == metatile_id).one()
                metatile.status = _STATUS_PENDING
                metatile.started_at = datetime.now(tz=UTC) - timedelta(hours=1)
            session.commit()

    def get_statuses() -> list[str]:
        with SessionMaker() as session:
            return [session.query(Queue).filter(Queue.id == metatile_id).one().status for metatile_id in metatile_ids]

    set_pending_expired()

    # First maintenance run: the expired pending meta tiles are reset to created
    await tilestore._maintenance()
    assert get_statuses() == [_STATUS_CREATED, _STATUS_CREATED]
    first_run = tilestore._last_maintenance
    assert first_run is not None

    # Second call inside the interval: skipped, the expired pending meta tiles are kept as-is
    set_pending_expired()
    await tilestore._maintenance()
    assert tilestore._last_maintenance == first_run
    assert get_statuses() == [_STATUS_PENDING, _STATUS_PENDING]

    # With a zero interval the maintenance is run again
    monkeypatch.setattr(settings.postgresql, "maintenance_interval", 0)
    await tilestore._maintenance()
    assert tilestore._last_maintenance is not None
    assert tilestore._last_maintenance > first_run
    assert get_statuses() == [_STATUS_CREATED, _STATUS_CREATED]


@pytest.mark.asyncio
async def test_delete_one_transient_error_requeued(
    queue: tuple[int, int, int],
    SessionMaker: sessionmaker,
    tilestore: PostgresqlTileStore,
):
    """A transient error, with retry attempts left, queues the meta tile again on the retry lane."""
    _job_id, metatile_0_id, _metatile_1_id = queue

    tile = await anext(tilestore.list())
    tile.error = "TimeoutError: <no message>"  # type: ignore[assignment]
    tile.retryable = True
    tile.retry_attempts = 2
    await tilestore.delete_one(tile)

    with SessionMaker() as session:
        metatile = session.query(Queue).filter(Queue.id == metatile_0_id).one()
        assert metatile.status == _STATUS_RETRY
        assert metatile.error_count == 1
        assert metatile.error == "TimeoutError: <no message>"


@pytest.mark.asyncio
async def test_delete_one_transient_error_exhausted(
    queue: tuple[int, int, int],
    SessionMaker: sessionmaker,
    tilestore: PostgresqlTileStore,
):
    """When all the retry attempts are done the meta tile is reported in error."""
    _job_id, metatile_0_id, _metatile_1_id = queue
    with SessionMaker() as session:
        metatile = session.query(Queue).filter(Queue.id == metatile_0_id).one()
        metatile.error_count = 2
        session.commit()

    tile = await anext(tilestore.list())
    tile.error = "TimeoutError: <no message>"  # type: ignore[assignment]
    tile.retryable = True
    tile.retry_attempts = 2
    await tilestore.delete_one(tile)

    with SessionMaker() as session:
        metatile = session.query(Queue).filter(Queue.id == metatile_0_id).one()
        assert metatile.status == _STATUS_ERROR
        assert metatile.error_count == 2


@pytest.mark.asyncio
async def test_delete_one_not_retryable_error(
    queue: tuple[int, int, int],
    SessionMaker: sessionmaker,
    tilestore: PostgresqlTileStore,
):
    """A non transient error is reported in error without retry."""
    _job_id, metatile_0_id, _metatile_1_id = queue

    tile = await anext(tilestore.list())
    tile.error = "404: Not Found"  # type: ignore[assignment]
    tile.retryable = False
    tile.retry_attempts = 2
    await tilestore.delete_one(tile)

    with SessionMaker() as session:
        metatile = session.query(Queue).filter(Queue.id == metatile_0_id).one()
        assert metatile.status == _STATUS_ERROR
        assert metatile.error_count == 0


@pytest.mark.asyncio
async def test_list_prefers_created_over_retry(
    queue: tuple[int, int, int],
    SessionMaker: sessionmaker,
    tilestore: PostgresqlTileStore,
):
    """The meta tiles to retry are given only when there is no more meta tile to generate."""
    _job_id, metatile_0_id, _metatile_1_id = queue
    with SessionMaker() as session:
        metatile = session.query(Queue).filter(Queue.id == metatile_0_id).one()
        metatile.status = _STATUS_RETRY
        metatile.error_count = 1
        session.commit()

    tile = await anext(tilestore.list())
    assert tile.tilecoord == TileCoord(1, 0, 0)
    assert not getattr(tile, "is_retry", False)

    tile = await anext(tilestore.list())
    assert tile.tilecoord == TileCoord(0, 0, 0)
    assert tile.is_retry is True


@pytest.mark.asyncio
async def test_maintenance_pending_tile_restarted_as_retry(
    queue: tuple[int, int, int],
    SessionMaker: sessionmaker,
    tilestore: PostgresqlTileStore,
):
    """A too long pending meta tile which already failed is restarted on the retry lane."""
    _job_id, metatile_0_id, metatile_1_id = queue

    with SessionMaker() as session:
        metatile = session.query(Queue).filter(Queue.id == metatile_0_id).one()
        metatile.status = _STATUS_PENDING
        metatile.started_at = datetime.now(tz=UTC) - timedelta(hours=1)
        metatile.error_count = 1
        metatile = session.query(Queue).filter(Queue.id == metatile_1_id).one()
        metatile.status = _STATUS_PENDING
        metatile.started_at = datetime.now(tz=UTC) - timedelta(hours=1)
        session.commit()

    await tilestore._maintenance()

    with SessionMaker() as session:
        metatile = session.query(Queue).filter(Queue.id == metatile_0_id).one()
        assert metatile.status == _STATUS_RETRY
        metatile = session.query(Queue).filter(Queue.id == metatile_1_id).one()
        assert metatile.status == _STATUS_CREATED


@pytest.mark.asyncio
async def test_maintenance_status_not_done_with_retry(
    queue: tuple[int, int, int],
    SessionMaker: sessionmaker,
    tilestore: PostgresqlTileStore,
):
    """A job with meta tiles left on the retry lane is not done."""
    job_id, _metatile_0_id, _metatile_1_id = queue

    tile_1 = await anext(tilestore.list())
    tile_2 = await anext(tilestore.list())

    await tilestore.delete_one(tile_1)
    tile_2.error = "TimeoutError: <no message>"  # type: ignore[assignment]
    tile_2.retryable = True
    tile_2.retry_attempts = 2
    await tilestore.delete_one(tile_2)

    tilestore._last_maintenance = None
    await tilestore._maintenance()

    with SessionMaker() as session:
        job = session.query(Job).filter(Job.id == job_id).one()
        assert job.status == _STATUS_STARTED


@pytest.mark.asyncio
async def test_get_status_counts_retry(
    queue: tuple[int, int, int],
    SessionMaker: sessionmaker,
    tilestore: PostgresqlTileStore,
):
    """The meta tiles on the retry lane are displayed with their own counter."""
    job_id, metatile_0_id, _metatile_1_id = queue
    with SessionMaker() as session:
        metatile = session.query(Queue).filter(Queue.id == metatile_0_id).one()
        metatile.status = _STATUS_RETRY
        metatile.error_count = 1
        session.commit()

    statuses = await tilestore.get_status(Path("config.yaml"))
    status = next(entry for entry in statuses if entry[0].id == job_id)
    zoom_statuses = {entry["zoom"]: entry for entry in status[1]}
    assert zoom_statuses[0]["retry"] == 1


@pytest.mark.asyncio
async def test_cancel_removes_retry_tiles(
    queue: tuple[int, int, int],
    SessionMaker: sessionmaker,
    tilestore: PostgresqlTileStore,
):
    """Cancelling a job also removes the meta tiles waiting for a retry."""
    job_id, metatile_0_id, _metatile_1_id = queue
    with SessionMaker() as session:
        metatile = session.query(Queue).filter(Queue.id == metatile_0_id).one()
        metatile.status = _STATUS_RETRY
        metatile.error_count = 1
        session.commit()

    await tilestore.cancel(job_id, Path("config.yaml"))

    with SessionMaker() as session:
        assert session.query(Queue).filter(Queue.job_id == job_id).count() == 0
