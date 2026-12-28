"""Share links: read and copy, never outputs, and they stop working when they should."""

import asyncio

import pytest
from fastapi.testclient import TestClient

from arche.core import conformance
from nixstudio.app import build_engine, create_app
from nixstudio.auth import AuthProtocol
from nixstudio.notebooks import NotebooksProtocol
from nixstudio.notebooks.models import CellDraft, CellType
from nixstudio.share import ShareDisabledError, ShareNotFoundError, ShareProtocol


@pytest.fixture
def engine(monkeypatch, tmp_path):
    monkeypatch.setenv("ARCHE_AUTH_MODE", "open")
    monkeypatch.setenv("ARCHE_DB_PATH", str(tmp_path / "db.sqlite3"))
    return build_engine()


def test_the_link_is_read_copied_and_turned_off(engine):
    with TestClient(create_app(engine), backend_options={"use_uvloop": True}) as api:
        body = {"title": "Lesson", "cells": [{"kind": "nix", "source": "1 + 1"}]}
        made = api.post("/api/notebooks", json=body)
        assert made.status_code == 201, made.text
        notebook = made.json()["id"]
        token = api.post(f"/api/notebooks/{notebook}/share").json()["token"]
        seen = api.get(f"/api/shared/{token}").json()
        assert seen["title"] == "Lesson"
        assert [(c["kind"], c["source"]) for c in seen["cells"]] == [("nix", "1 + 1")]
        assert "outputs" not in seen["cells"][0]
        copy = api.post(f"/api/shared/{token}/copy")
        assert copy.status_code == 201 and copy.json()["notebook_id"] != notebook

        newer = api.post(f"/api/notebooks/{notebook}/share").json()["token"]
        assert api.get(f"/api/shared/{token}").status_code == 404  # replaced
        assert api.delete(f"/api/notebooks/{notebook}/share").status_code == 204
        assert api.get(f"/api/shared/{newer}").status_code == 404
        assert api.post("/api/notebooks/nothing/share").status_code == 404


def test_only_the_owner_shares_and_erasure_ends_the_link(engine):
    async def story():
        await engine.start()
        try:
            shares, notebooks = engine.get(ShareProtocol), engine.get(NotebooksProtocol)
            assert conformance(ShareProtocol, shares) == ()
            assert "share" in engine.get(AuthProtocol)._erasers
            draft = CellDraft(CellType.MARKDOWN, "# hi")
            mine = await notebooks.create("ann", title="T", cells=[draft])
            with pytest.raises(Exception, match="not"):
                await shares.create("bob", mine.id)
            token = await shares.create("ann", mine.id)
            copied = await shares.copy(token, "bob")
            assert (await notebooks.get("bob", copied)).cells[0].source == "# hi"
            assert await shares.erase_owner("ann") == 1
            with pytest.raises(ShareNotFoundError):
                await shares.view(token)
        finally:
            await engine.stop()

    asyncio.run(story())


def test_sharing_can_be_switched_off(engine, monkeypatch):
    monkeypatch.setenv("ARCHE_SHARE_ENABLED", "false")

    async def story():
        await engine.start()
        try:
            with pytest.raises(ShareDisabledError):
                await engine.get(ShareProtocol).view("anything")
        finally:
            await engine.stop()

    asyncio.run(story())
