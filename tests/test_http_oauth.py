"""HTTP 모드 + 내장 OAuth 전체 흐름 테스트 (Claude 커스텀 커넥터가 하는 일을 그대로 재현)."""

import base64
import contextlib
import hashlib
import secrets
import tempfile
import unittest
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import conftest  # noqa: F401
import httpx2 as httpx

from fake_caldav import FakeCalDAV
from naver_calendar_mcp.app import build_http_app
from naver_calendar_mcp.caldav import CalDAVClient
from naver_calendar_mcp.config import CalDAVConfig, ServerConfig
from naver_calendar_mcp.service import CalendarService

PUBLIC = "https://naver-cal.example.com"
REDIRECT = "https://claude.ai/api/mcp/auth_callback"
PASSWORD = "correct horse battery"
MCP_HEADERS = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}


def _pkce() -> tuple[str, str]:
    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    return verifier, challenge


class HttpOAuthTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.fake = FakeCalDAV()
        self.fake.add_calendar("personal", "내 캘린더")
        caldav = CalDAVConfig(username="tester", password="app-pass")
        self.config = ServerConfig(
            caldav=caldav,
            public_url=PUBLIC,
            admin_password=PASSWORD,
            state_dir=Path(self.tmp.name),
            host="0.0.0.0",
        )

    def tearDown(self):
        self.tmp.cleanup()

    @contextlib.asynccontextmanager
    async def _app(self, base_url: str = PUBLIC):
        service = CalendarService(
            self.config.caldav, CalDAVClient(self.config.caldav, transport=self.fake.transport())
        )
        app, _ = build_http_app(self.config, service)
        async with app.router.lifespan_context(app):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=base_url) as client:
                yield client

    async def _rpc(self, client, token, method, params=None, id_=1):
        headers = dict(MCP_HEADERS)
        if token:
            headers["Authorization"] = f"Bearer {token}"
        body = {"jsonrpc": "2.0", "id": id_, "method": method, "params": params or {}}
        return await client.post("/mcp", json=body, headers=headers)

    async def _initialize(self, client, token):
        res = await self._rpc(
            client,
            token,
            "initialize",
            {
                "protocolVersion": "2025-06-18",
                "capabilities": {},
                "clientInfo": {"name": "test", "version": "0"},
            },
        )
        return res

    async def _authorize(self, client, confidential: bool = False) -> dict:
        meta = {"redirect_uris": [REDIRECT], "client_name": "Claude"}
        if not confidential:
            meta["token_endpoint_auth_method"] = "none"
        reg = await client.post("/register", json=meta)
        self.assertEqual(reg.status_code, 201, reg.text)
        client_id = reg.json()["client_id"]
        secret = {"client_secret": reg.json()["client_secret"]} if confidential else {}
        verifier, challenge = _pkce()
        auth = await client.get(
            "/authorize",
            params={
                "response_type": "code",
                "client_id": client_id,
                "redirect_uri": REDIRECT,
                "code_challenge": challenge,
                "code_challenge_method": "S256",
                "state": "st4te",
                "resource": PUBLIC + "/mcp",
            },
        )
        self.assertEqual(auth.status_code, 302, auth.text)
        login_url = auth.headers["location"]
        self.assertTrue(login_url.startswith(PUBLIC + "/oauth/login?txn="))
        txn = parse_qs(urlsplit(login_url).query)["txn"][0]

        page = await client.get(login_url)
        self.assertEqual(page.status_code, 200)
        self.assertIn("Claude", page.text)
        self.assertIn("claude.ai", page.text)

        bad = await client.post("/oauth/login", data={"txn": txn, "password": "nope"})
        self.assertEqual(bad.status_code, 401)

        ok = await client.post("/oauth/login", data={"txn": txn, "password": PASSWORD})
        self.assertEqual(ok.status_code, 302)
        callback = urlsplit(ok.headers["location"])
        self.assertEqual(f"{callback.scheme}://{callback.netloc}{callback.path}", REDIRECT)
        query = parse_qs(callback.query)
        self.assertEqual(query["state"], ["st4te"])

        token = await client.post(
            "/token",
            data={
                "grant_type": "authorization_code",
                "code": query["code"][0],
                "redirect_uri": REDIRECT,
                "client_id": client_id,
                "code_verifier": verifier,
                "resource": PUBLIC + "/mcp",
                **secret,
            },
        )
        self.assertEqual(token.status_code, 200, token.text)
        data = token.json()
        data["client_id"] = client_id
        data.update(secret)

        reuse = await client.post(
            "/token",
            data={
                "grant_type": "authorization_code",
                "code": query["code"][0],
                "redirect_uri": REDIRECT,
                "client_id": client_id,
                "code_verifier": verifier,
                **secret,
            },
        )
        self.assertEqual(reuse.status_code, 400)
        return data

    async def test_metadata_and_unauthorized(self):
        async with self._app() as client:
            await self._check_metadata(client)

    async def _check_metadata(self, client):
        meta = await client.get("/.well-known/oauth-protected-resource/mcp")
        self.assertEqual(meta.status_code, 200)
        self.assertEqual(meta.json()["resource"], PUBLIC + "/mcp")
        asmeta = await client.get("/.well-known/oauth-authorization-server")
        self.assertEqual(asmeta.json()["registration_endpoint"], PUBLIC + "/register")

        res = await self._initialize(client, None)
        self.assertEqual(res.status_code, 401)
        self.assertIn("resource_metadata", res.headers.get("www-authenticate", ""))

        bad = await self._initialize(client, "not-a-token")
        self.assertEqual(bad.status_code, 401)

        health = await client.get("/healthz")
        self.assertEqual(health.json()["status"], "ok")

    async def test_full_flow_tools_refresh_and_restart(self):
        async with self._app() as client:
            new, tokens = await self._flow(client)
        # 컨테이너 재시작을 흉내: 같은 상태 디렉터리로 새 앱을 만든다
        async with self._app() as restarted:
            again = await self._rpc(restarted, new["access_token"], "tools/list", id_=6)
            self.assertEqual(again.status_code, 200, again.text)
            refreshed2 = await restarted.post(
                "/token",
                data={
                    "grant_type": "refresh_token",
                    "refresh_token": new["refresh_token"],
                    "client_id": tokens["client_id"],
                },
            )
            self.assertEqual(refreshed2.status_code, 200, refreshed2.text)

        state = (Path(self.tmp.name) / "oauth.json").read_text()
        self.assertNotIn(new["access_token"], state)  # 원문 토큰은 저장하지 않음

    async def _flow(self, client):
        tokens = await self._authorize(client)
        access = tokens["access_token"]

        init = await self._initialize(client, access)
        self.assertEqual(init.status_code, 200, init.text)
        self.assertEqual(init.json()["result"]["serverInfo"]["name"], "naver-calendar")

        tools = await self._rpc(client, access, "tools/list", id_=2)
        names = {t["name"] for t in tools.json()["result"]["tools"]}
        self.assertEqual(
            names,
            {"list_calendars", "list_events", "search_events", "get_event", "create_event", "update_event", "delete_event"},
        )

        call = await self._rpc(
            client, access, "tools/call", {"name": "list_calendars", "arguments": {}}, id_=3
        )
        result = call.json()["result"]
        self.assertFalse(result.get("isError"))
        self.assertEqual(result["structuredContent"]["calendars"][0]["name"], "내 캘린더")

        bad = await self._rpc(
            client,
            access,
            "tools/call",
            {"name": "create_event", "arguments": {"summary": "x", "start": "내일"}},
            id_=4,
        )
        bad_result = bad.json()["result"]
        self.assertTrue(bad_result["isError"])
        self.assertIn("형식", bad_result["content"][0]["text"])

        # 리프레시: 새 토큰 발급, 이전 리프레시 토큰은 유예 시간 동안만 허용
        refreshed = await client.post(
            "/token",
            data={
                "grant_type": "refresh_token",
                "refresh_token": tokens["refresh_token"],
                "client_id": tokens["client_id"],
            },
        )
        self.assertEqual(refreshed.status_code, 200, refreshed.text)
        new = refreshed.json()
        self.assertNotEqual(new["refresh_token"], tokens["refresh_token"])
        ok = await self._rpc(client, new["access_token"], "tools/list", id_=5)
        self.assertEqual(ok.status_code, 200)

        return new, tokens

    async def test_wrong_host_rejected(self):
        async with self._app() as client:
            tokens = await self._authorize(client)
        async with self._app(base_url="https://evil.example.com") as other:
            res = await self._initialize(other, tokens["access_token"])
            self.assertEqual(res.status_code, 421)


    async def test_redirect_allowlist_and_resource_check(self):
        async with self._app() as client:
            evil = await client.post(
                "/register", json={"redirect_uris": ["https://claude.ai.evil.com/cb"], "client_name": "Claude"}
            )
            self.assertEqual(evil.status_code, 400)
            self.assertEqual(evil.json()["error"], "invalid_redirect_uri")

            reg = await client.post(
                "/register",
                json={"redirect_uris": [REDIRECT], "client_name": "C", "token_endpoint_auth_method": "none"},
            )
            _, challenge = _pkce()
            res = await client.get(
                "/authorize",
                params={
                    "response_type": "code",
                    "client_id": reg.json()["client_id"],
                    "redirect_uri": REDIRECT,
                    "code_challenge": challenge,
                    "code_challenge_method": "S256",
                    "resource": "https://other.example.com/mcp",
                },
            )
            self.assertEqual(res.status_code, 302)
            self.assertIn("error=invalid_target", res.headers["location"])

    async def test_revoke_and_refresh_reuse_detection(self):
        import json
        import time as _time

        async with self._app() as client:
            tokens = await self._authorize(client)
            cid = tokens["client_id"]

            async def refresh(rt):
                return await client.post(
                    "/token", data={"grant_type": "refresh_token", "refresh_token": rt, "client_id": cid}
                )

            first = await refresh(tokens["refresh_token"])
            self.assertEqual(first.status_code, 200)
            # 응답 유실 재시도(유예 시간 내) → 허용, 계열은 늘지 않음
            retry = await refresh(tokens["refresh_token"])
            self.assertEqual(retry.status_code, 200)
            # 직전 재시도로 받은 토큰은 계속 동작
            ok = await self._rpc(client, retry.json()["access_token"], "tools/list")
            self.assertEqual(ok.status_code, 200)

        # 유예 시간이 지난 뒤 이전 토큰 재사용 → 계열 전체 폐기
        state_path = Path(self.tmp.name) / "oauth.json"
        state = json.loads(state_path.read_text())
        for rec in state["refresh"].values():
            if rec.get("rotated_at"):
                rec["rotated_at"] = _time.time() - 3600
        state_path.write_text(json.dumps(state))
        async with self._app() as client:
            reuse = await client.post(
                "/token",
                data={"grant_type": "refresh_token", "refresh_token": tokens["refresh_token"], "client_id": cid},
            )
            self.assertEqual(reuse.status_code, 400)
            dead = await self._rpc(client, retry.json()["access_token"], "tools/list")
            self.assertEqual(dead.status_code, 401)

    async def test_revoking_refresh_also_kills_access(self):
        async with self._app() as client:
            tokens = await self._authorize(client, confidential=True)
            rv = await client.post(
                "/revoke",
                data={
                    "token": tokens["refresh_token"],
                    "client_id": tokens["client_id"],
                    "client_secret": tokens["client_secret"],
                },
            )
            self.assertEqual(rv.status_code, 200, rv.text)
            res = await self._rpc(client, tokens["access_token"], "tools/list")
            self.assertEqual(res.status_code, 401)


class ReadOnlyModeTests(unittest.IsolatedAsyncioTestCase):
    async def test_read_only_hides_write_tools(self):
        from naver_calendar_mcp.server import build_server

        config = ServerConfig(caldav=CalDAVConfig(username="u", password="p"), read_only=True)
        server, _ = build_server(config)
        names = {t.name for t in await server.list_tools()}
        self.assertEqual(names, {"list_calendars", "list_events", "search_events", "get_event"})

        config = ServerConfig(caldav=CalDAVConfig(username="u", password="p"), allow_delete=False)
        server, _ = build_server(config)
        names = {t.name for t in await server.list_tools()}
        self.assertNotIn("delete_event", names)
        self.assertIn("update_event", names)


if __name__ == "__main__":
    unittest.main()
