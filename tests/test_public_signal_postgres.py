"""Run the same frozen history inside a rolled-back, isolated PostgreSQL schema."""

import json
import os
from uuid import uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.db.models import Base
from app.evaluation.signal_replay import _run, replay_history
from app.evaluation.signal_sources import FROZEN
from app.repositories.diagnosis import SQLAlchemyDiagnosisRepository


@pytest.mark.integration
async def test_real_postgres_replays_public_history_without_dispatch():
    url = os.environ.get("TEST_DATABASE_URL")
    if not url:
        pytest.skip("TEST_DATABASE_URL is not configured")
    history = json.loads(FROZEN.read_bytes())
    expected = await replay_history(history)
    assert expected["passed"] and expected["cycles"] > 0
    engine = create_async_engine(url)
    schema = "signal_test_" + uuid4().hex
    try:
        async with engine.connect() as conn:
            tx = await conn.begin()
            try:
                await conn.execute(text("SET LOCAL lock_timeout = '3s'"))
                await conn.execute(text("SET LOCAL statement_timeout = '20s'"))
                await conn.execute(text(f'CREATE SCHEMA "{schema}"'))
                await conn.execute(text(f'SET LOCAL search_path TO "{schema}"'))
                assert await conn.scalar(text("select current_schema()")) == schema
                await conn.run_sync(Base.metadata.create_all)
                sessions = async_sessionmaker(
                    conn, expire_on_commit=False, join_transaction_mode="create_savepoint"
                )
                report = await _run(history, SQLAlchemyDiagnosisRepository(sessions))
                assert report == expected
                assert (
                    await conn.scalar(text("select count(*) from diagnosis_jobs"))
                    == expected["cycles"]
                )
                assert (
                    await conn.scalar(text("select count(*) from outbox_events"))
                    == expected["cycles"]
                )
            finally:
                await tx.rollback()
            assert (
                await conn.scalar(text("select to_regnamespace(:name)"), {"name": schema}) is None
            )
    finally:
        await engine.dispose()
