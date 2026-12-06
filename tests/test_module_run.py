"""Tests for module-scoped auth (`run:<module_id>`) and POST /modules/{id}/run."""

import asyncio
import json

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import sweatpants.api.scheduler as scheduler_module
from sweatpants.api.routes import router
from sweatpants.engine.module_loader import ModuleLoader
from sweatpants.engine.state import init_database
from sweatpants.sdk.callback import sign_callback_token

MASTER = "master-token-for-tests"
SECRET = "signed-secret-for-tests"

FAKE_MODULE = '''
import asyncio
from sweatpants import Module


class Fake(Module):
    @classmethod
    def validate_inputs(cls, inputs):
        if inputs.get("bad"):
            raise ValueError("bad input rejected")

    async def run(self, inputs, settings):
        delay = float(inputs.get("delay", 0))
        if delay:
            await asyncio.sleep(delay)
        if inputs.get("fail"):
            raise RuntimeError("boom")
        yield {"echo": inputs.get("value"), "setting": settings.get("s")}
'''


def _write_module(root, module_id):
    directory = root / "src" / module_id
    directory.mkdir(parents=True)
    (directory / "module.json").write_text(json.dumps({
        "id": module_id,
        "name": module_id,
        "version": "0.0.1",
        "inputs": [{"id": "value", "type": "text", "required": True}],
    }))
    (directory / "main.py").write_text(FAKE_MODULE)
    return directory


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("SWEATPANTS_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("SWEATPANTS_MODULES_DIR", str(tmp_path / "modules"))
    monkeypatch.setenv("SWEATPANTS_DB_PATH", str(tmp_path / "test.db"))
    monkeypatch.setenv("SWEATPANTS_API_AUTH_TOKEN", MASTER)
    monkeypatch.setenv("SWEATPANTS_API_SIGNED_TOKEN_SECRET", SECRET)
    monkeypatch.setenv("SWEATPANTS_SYNC_RUN_MAX_DURATION", "1")
    (tmp_path / "modules").mkdir()

    async def setup():
        await init_database()
        loader = ModuleLoader()
        for module_id in ("fake-x", "fake-y"):
            await loader.install(str(_write_module(tmp_path, module_id)))

    asyncio.run(setup())
    monkeypatch.setattr(scheduler_module, "_scheduler", None)

    app = FastAPI()
    app.include_router(router)
    with TestClient(app) as c:
        yield c
    scheduler_module._scheduler = None


def _auth(scope):
    if scope == "*":
        token = MASTER
    else:
        token = sign_callback_token(SECRET, user_id=7, scope=scope)
    return {"Authorization": f"Bearer {token}"}


def _run(client, module_id, scope, **body):
    body.setdefault("inputs", {"value": "hi"})
    return client.post(f"/modules/{module_id}/run", json=body, headers=_auth(scope))


def test_run_scope_can_run_its_module(client):
    resp = _run(client, "fake-x", "run:fake-x", settings={"s": 1})
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["status"] == "completed"
    assert body["results"] == [{"echo": "hi", "setting": 1}]
    assert body["error"] is None
    assert body["id"]


def test_run_scope_cannot_run_other_module(client):
    assert _run(client, "fake-y", "run:fake-x").status_code == 403


def test_run_scope_can_health_check_only_its_module(client):
    assert client.get("/modules/fake-x", headers=_auth("run:fake-x")).status_code == 200
    assert client.get("/modules/fake-y", headers=_auth("run:fake-x")).status_code == 403
    assert client.get("/modules", headers=_auth("run:fake-x")).status_code == 403


def test_run_scope_cannot_use_jobs_or_status(client):
    headers = _auth("run:fake-x")
    job_id = _run(client, "fake-x", "run:fake-x").json()["id"]
    assert client.post(
        "/jobs", json={"module_id": "fake-x", "inputs": {"value": "a"}}, headers=headers
    ).status_code == 403
    assert client.get("/jobs", headers=headers).status_code == 403
    assert client.get(f"/jobs/{job_id}", headers=headers).status_code == 403
    assert client.get(f"/jobs/{job_id}/results", headers=headers).status_code == 403
    assert client.post(f"/jobs/{job_id}/stop", headers=headers).status_code == 403
    assert client.get("/status", headers=headers).status_code == 403


def test_jobs_write_does_not_grant_sync_run(client):
    assert _run(client, "fake-x", "jobs:write jobs:read").status_code == 403


def test_master_can_do_everything(client):
    headers = _auth("*")
    body = _run(client, "fake-y", "*").json()
    assert body["status"] == "completed"
    assert client.get("/modules/fake-y", headers=headers).status_code == 200
    assert client.get("/status", headers=headers).status_code == 200
    assert client.get(f"/jobs/{body['id']}/results", headers=headers).status_code == 200
    assert client.post(
        "/jobs", json={"module_id": "fake-x", "inputs": {"value": "a"}}, headers=headers
    ).status_code == 200


def test_unknown_module_returns_404(client):
    assert _run(client, "nope", "*").status_code == 404
    assert _run(client, "nope", "run:nope").status_code == 404


def test_invalid_inputs_return_400(client):
    assert _run(client, "fake-x", "run:fake-x", inputs={}).status_code == 400
    resp = _run(client, "fake-x", "run:fake-x", inputs={"value": "a", "bad": True})
    assert resp.status_code == 400
    assert "bad input rejected" in resp.json()["detail"]
    assert _run(client, "fake-x", "run:fake-x", max_duration=0).status_code == 400


def test_failed_job_reports_error(client):
    resp = _run(client, "fake-x", "run:fake-x", inputs={"value": "a", "fail": True})
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "failed"
    assert "boom" in body["error"]
    assert body["results"] == []


def test_timeout_stops_job_and_returns_504(client):
    # Server cap is 1s (env), so a larger request is clamped.
    resp = _run(
        client, "fake-x", "run:fake-x", inputs={"value": "a", "delay": 5}, max_duration=60
    )
    assert resp.status_code == 504
    body = resp.json()
    assert body["status"] == "timeout"
    assert body["results"] == []
    job = client.get(f"/jobs/{body['id']}", headers=_auth("*")).json()
    assert job["status"] == "stopped"
