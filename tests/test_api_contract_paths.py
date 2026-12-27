"""真实 ASGI 路由配合临时账户文件，同时断言并发响应和最终存储，保留解析与鉴权顺序。"""

import asyncio

import httpx
import pytest

import main
from services.electricity import AcademicAccountPool


@pytest.fixture
async def api(tmp_path, monkeypatch):
    monkeypatch.setenv("CRAWLER_INTERNAL_TOKEN", "contract-token")
    accounts_file = tmp_path / "accounts.json"
    accounts_file.write_text('{"accounts": []}', encoding="utf-8")
    pool = AcademicAccountPool(accounts_file)

    async def dependency():
        return pool

    main.app.dependency_overrides[main.get_academic_account_pool] = dependency
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=main.app), base_url="http://test"
    ) as client:
        yield client
    main.app.dependency_overrides.pop(main.get_academic_account_pool, None)


@pytest.mark.parametrize(
    "authorization", [None, "Bearer wrong", "Basic contract-token", "Bearer "]
)
async def test_invalid_auth_does_not_write(api, authorization):
    headers = {} if authorization is None else {"Authorization": authorization}
    response = await api.post(
        "/api/v1/academic/accounts",
        headers=headers,
        json={"xh": "user", "pwd": "secret"},
    )
    assert response.status_code == 401
    assert response.headers["www-authenticate"] == "Bearer"
    response = await api.get(
        "/api/v1/academic/accounts", headers={"Authorization": "Bearer contract-token"}
    )
    assert response.json()["accounts"] == []


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"xh": "user"},
        {"pwd": "secret"},
        {"xh": None, "pwd": "secret"},
        {"xh": "", "pwd": "secret"},
    ],
)
async def test_missing_empty_null_parameters(api, body):
    response = await api.post(
        "/api/v1/academic/accounts",
        headers={"Authorization": "Bearer contract-token"},
        json=body,
    )
    assert response.status_code == 422


async def test_parallel_duplicate_creation_has_one_winner(api):
    headers = {"Authorization": "Bearer contract-token"}
    results = await asyncio.gather(
        *(
            api.post(
                "/api/v1/academic/accounts",
                headers=headers,
                json={"xh": "same-user", "pwd": "never-return-secret"},
            )
            for _ in range(30)
        )
    )
    statuses = [response.status_code for response in results]
    assert statuses.count(201) == 1
    assert statuses.count(409) == 29
    response = await api.get("/api/v1/academic/accounts", headers=headers)
    assert len(response.json()["accounts"]) == 1
    assert "never-return-secret" not in response.text
    assert (
        await api.delete("/api/v1/academic/accounts/same-user", headers=headers)
    ).status_code == 204
    assert (
        await api.delete("/api/v1/academic/accounts/same-user", headers=headers)
    ).status_code == 404


async def test_unconfigured_auth_is_unavailable(api, monkeypatch):
    monkeypatch.delenv("CRAWLER_INTERNAL_TOKEN")
    assert (await api.get("/api/v1/academic/accounts")).status_code == 503


async def test_account_patch_and_legacy_put(api):
    headers = {"Authorization": "Bearer contract-token"}
    path = "/api/v1/academic/accounts"
    created = await api.post(
        path, headers=headers, json={"xh": "test", "pwd": "initial"}
    )
    assert created.status_code == 201
    assert (await api.patch(path + "/test", json={"pwd": "other"})).status_code == 401
    for method in ("PATCH", "PUT"):
        result = await api.request(
            method, path + "/test", headers=headers, json={"pwd": "changed"}
        )
        assert result.status_code == 200
        assert result.json() == {"school": "HNUCM", "xh": "test"}
    assert (
        await api.patch(path + "/test", headers=headers, json={})
    ).status_code == 422
    for kind in ("academic", "electricity"):
        methods = main.app.openapi()["paths"][f"/api/v1/{kind}/accounts/{{username}}"]
        assert methods["put"]["deprecated"] and "patch" in methods
