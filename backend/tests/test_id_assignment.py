"""The database assigns ids, so every supported database behaves the same.

Runs on SQLite by default; set TEST_DATABASE_URL for PostgreSQL or MySQL.
"""

import asyncio
import os
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
import sqlalchemy as sa
from alembic.config import Config
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from alembic import command
from app.api.v1.filaments import create_filament, create_manufacturer
from app.api.v1.schemas_filament import FilamentCreate, ManufacturerCreate
from app.api.v1.schemas_spool import SpoolCreate
from app.api.v1.spools import create_spool
from app.core.seeds import run_all_seeds
from app.models import Base, Filament, Manufacturer, Spool, SpoolStatus

PREVIOUS = "c7e3a9f1d542"
REVISION = "a8c412358892"
DATABASE_URL = os.environ.get("TEST_DATABASE_URL", "")


@pytest.fixture
def api(auth_client):
    client, csrf_token = auth_client

    async def request(method, path, **kwargs):
        response = await client.request(
            method, f"/api/v1{path}", headers={"X-CSRF-Token": csrf_token}, **kwargs
        )
        assert response.is_success, response.text
        return response.json() if response.content else None

    return request


async def _create(api, kind, name):
    """Create one row through the API, with the parents it needs."""
    if kind == "manufacturers":
        return (await api("POST", "/manufacturers", json={"name": name}))["id"]
    if kind == "filaments":
        manufacturer_id = await _create(api, "manufacturers", f"{name} maker")
        body = {
            "manufacturer_id": manufacturer_id,
            "designation": name,
            "material_type": "PLA",
            "diameter_mm": 1.75,
        }
        return (await api("POST", "/filaments", json=body))["id"]
    filament_id = await _create(api, "filaments", f"{name} filament")
    return (await api("POST", "/spools", json={"filament_id": filament_id}))["id"]


@pytest.mark.parametrize("kind", ["manufacturers", "filaments", "spools"])
@pytest.mark.parametrize("deleted", ["lowest", "highest"])
async def test_api_never_reuses_a_deleted_id(api, kind, deleted):
    ids = [await _create(api, kind, name) for name in ("a", "b", "c")]
    victim = min(ids) if deleted == "lowest" else max(ids)
    suffix = "/permanent" if kind == "spools" else ""
    await api("DELETE", f"/{kind}/{victim}{suffix}")

    assert await _create(api, kind, "d") > max(ids)


async def test_bulk_create_never_reuses_a_deleted_id(api):
    first = await _create(api, "spools", "a")
    filament_id = (await api("GET", f"/spools/{first}"))["filament_id"]
    await api("DELETE", f"/spools/{first}/permanent")

    created = await api(
        "POST", "/spools/bulk", json={"filament_id": filament_id, "quantity": 3}
    )

    ids = [spool["id"] for spool in created]
    assert len(set(ids)) == 3
    assert min(ids) > first


@pytest.mark.parametrize("kind", ["manufacturers", "filaments", "spools"])
async def test_concurrent_requests_get_different_ids(kind, db_engine, tmp_path):
    """Each request has its own connection, as it does across worker processes."""
    engine = db_engine
    if engine.dialect.name == "sqlite":  # the in-memory database is one shared connection
        engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'ids.db'}")
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    async with sessions() as db:
        await run_all_seeds(db)
        maker = Manufacturer(name="Maker")
        db.add(maker)
        await db.flush()
        pla = {
            "manufacturer_id": maker.id,
            "designation": "PLA",
            "material_type": "PLA",
            "diameter_mm": 1.75,
        }
        filament = Filament(**pla)
        db.add(filament)
        await db.commit()

    async def create(number):
        async with sessions() as db:
            if kind == "manufacturers":
                row = await create_manufacturer(
                    ManufacturerCreate(name=f"Maker {number}"), db, None
                )
            elif kind == "filaments":
                row = await create_filament(FilamentCreate(**pla), db, None)
            else:
                row = await create_spool(SpoolCreate(filament_id=filament.id), db, None)
            return row.id

    try:
        ids = await asyncio.gather(*(create(number) for number in range(5)))
    finally:
        if engine is not db_engine:
            await engine.dispose()
    assert len(set(ids)) == 5


async def test_rows_added_without_the_api_do_not_collide(api, db_session):
    """Plugins add rows through the ORM and leave the id to the database."""
    spool_id = await _create(api, "spools", "a")
    filament_id = (await api("GET", f"/spools/{spool_id}"))["filament_id"]
    status_id = await db_session.scalar(sa.select(SpoolStatus.id).limit(1))

    manufacturer = Manufacturer(name="plugin")
    db_session.add(manufacturer)
    await db_session.flush()
    filament = Filament(
        manufacturer_id=manufacturer.id,
        designation="plugin",
        material_type="PLA",
        diameter_mm=1.75,
        color_mode="single",
    )
    spool = Spool(filament_id=filament_id, status_id=status_id)
    db_session.add_all([filament, spool])
    await db_session.commit()

    assert spool.id > spool_id
    assert filament.id > filament_id


async def test_tag_lookup_creates_rows_that_do_not_collide(api):
    known = await _create(api, "filaments", "a")

    created = await api(
        "POST",
        "/filaments/resolve-from-tag",
        json={"brand": "Tag brand", "type": "PLA"},
    )

    assert created["filament_id"] > known


@pytest.mark.parametrize("backup_format", ["json", "jsonl"])
async def test_new_ids_follow_the_restored_ones(
    api, auth_client, db_session, monkeypatch, tmp_path, backup_format
):
    from app.api.v1 import system

    monkeypatch.setattr(system, "_get_backup_dir", lambda: tmp_path)
    # The test schema has no alembic_version table; on PostgreSQL the failed
    # query would abort the transaction.
    monkeypatch.setattr(system, "_get_schema_version", AsyncMock(return_value=REVISION))
    await _create(api, "spools", "a")
    db_session.add(Manufacturer(id=50, name="restored"))
    await db_session.commit()
    client, csrf_token = auth_client
    backup = await client.get(
        f"/api/v1/admin/system/backup/export-inventory?format={backup_format}"
    )
    assert backup.status_code == 200, backup.text

    await api(
        "POST",
        "/admin/system/backup/import-inventory",
        files={
            "file": ("backup", backup.content, backup.headers["content-type"])
        },
    )

    assert await _create(api, "manufacturers", "new") > 50


@pytest.mark.skipif(
    not DATABASE_URL.startswith("postgresql"), reason="PostgreSQL only"
)
def test_migration_moves_postgres_sequences_past_existing_ids(monkeypatch):
    from app.core.config import settings

    monkeypatch.setattr(settings, "database_url", DATABASE_URL)
    engine = sa.create_engine(DATABASE_URL.replace("+asyncpg", "+psycopg2"))

    def reset():
        with engine.begin() as connection:
            connection.exec_driver_sql("DROP SCHEMA public CASCADE")
            connection.exec_driver_sql("CREATE SCHEMA public")

    def add(connection, name, row_id="DEFAULT"):
        return connection.exec_driver_sql(
            "INSERT INTO manufacturers (id, name, created_at, updated_at) "
            f"VALUES ({row_id}, '{name}', now(), now()) RETURNING id"
        ).scalar_one()

    config = Config()  # no ini: its logging setup would silence later tests
    config.set_main_option("script_location", str(Path(__file__).parents[1] / "alembic"))
    reset()
    try:
        command.upgrade(config, PREVIOUS)
        with engine.begin() as connection:
            for row_id in (1, 2, 7):
                add(connection, f"explicit {row_id}", row_id)
            connection.exec_driver_sql("SELECT setval('locations_id_seq', 30)")

        command.upgrade(config, REVISION)

        with engine.begin() as connection:
            assert add(connection, "assigned") == 8
            # Never moved back, or a deleted id would return.
            assert connection.exec_driver_sql(
                "SELECT nextval('locations_id_seq')"
            ).scalar_one() == 31
            # An empty, unused table still starts at 1.
            assert connection.exec_driver_sql(
                "SELECT nextval('spools_id_seq')"
            ).scalar_one() == 1
    finally:
        reset()
        engine.dispose()
