"""Real HTTP/ASGI contract tests for memory routes using the actual router + isolated temp store."""
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import builtins
import io
import sqlite3
import unittest
from unittest.mock import Mock, patch

from fastapi import FastAPI, Request
from httpx import ASGITransport, AsyncClient

from astra_backend import dependencies as deps
from astra_backend.admin_auth import AdminAuthStore
from astra_backend.errors import register_exception_handlers
from astra_backend.routers import memory as memory_router_mod
from scripts import evolution_shield as shield

SAFE = "【合理经验】4H多头回踩均线支撑时开多"
OPERATIONS = ("add", "delete", "replace", "toggle", "reset")


class MemoryRouteTests(unittest.IsolatedAsyncioTestCase):
    def start_patch(self, patcher):
        result = patcher.start()
        self.addCleanup(patcher.stop)
        return result

    async def asyncSetUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        for name, value in {
            "WORKSPACE_DIR": self.root,
            "DATA_DIR": self.root,
            "STRUCTURED_MEMORY_FILE": self.root / "authority.json",
            "AI_MEMORY_MD_FILE": self.root / "display.md",
        }.items():
            self.start_patch(patch.object(shield, name, value))
        for target in (
            "socket.socket.connect",
            "socket.socket.connect_ex",
            "socket.create_connection",
            "urllib.request.urlopen",
        ):
            self.start_patch(patch(target, side_effect=AssertionError("network forbidden")))

        def guard(original):
            def checked(file, *args, **kwargs):
                if not isinstance(file, int):
                    path = Path(file).resolve()
                    if not path.is_relative_to(self.root):
                        raise AssertionError(f"non-fixture file IO: {path}")
                return original(file, *args, **kwargs)

            return checked

        self.start_patch(patch("builtins.open", guard(builtins.open)))
        self.start_patch(patch("io.open", guard(io.open)))
        self.start_patch(patch("sqlite3.connect", guard(sqlite3.connect)))

        def fast_hash(password, salt=None, iterations=100):
            import hashlib

            s = salt if salt is not None else b"a" * 16
            digest = hashlib.sha256(password.encode() + s).hexdigest()
            return digest, s.hex(), 100

        self.start_patch(patch("astra_backend.admin_auth._hash_password", side_effect=fast_hash))
        self.store = AdminAuthStore(self.root / "admin.db")
        self.store.create_user("tester", "SyntheticPassword123", "superadmin")
        self.token = self.store.login("tester", "SyntheticPassword123")["session_token"]
        self.store.create_user("regular", "SyntheticPassword456", "admin")
        self.admin_token = self.store.login("regular", "SyntheticPassword456")["session_token"]

        self.audit_mock = Mock()
        self.start_patch(patch.object(deps, "admin_auth", self.store))
        self.start_patch(patch.object(deps, "get_auth_store", return_value=self.store))
        self.start_patch(patch.object(deps, "settings", SimpleNamespace(admin_token="", setup_token="")))
        self.start_patch(patch.object(memory_router_mod, "refresh_settings", Mock()))
        self.start_patch(patch.object(memory_router_mod, "audit_record", self.audit_mock))

        self.app = FastAPI()
        register_exception_handlers(self.app)

        @self.app.middleware("http")
        async def _isolated_session_context(request: Request, call_next):
            raw_token = request.headers.get("X-Astra-Session", "")
            tok = deps.REQUEST_SESSION.set(raw_token)
            try:
                response = await call_next(request)
                if request.url.path.startswith("/api/v1/admin"):
                    response.headers["Cache-Control"] = "private, no-cache, no-store, must-revalidate"
                return response
            finally:
                deps.REQUEST_SESSION.reset(tok)

        self.app.include_router(memory_router_mod.router)
        self.client = AsyncClient(transport=ASGITransport(app=self.app), base_url="http://isolated.test")
        self.addAsyncCleanup(self.client.aclose)

        shield.STRUCTURED_MEMORY_FILE.write_text("[]")
        shield.admin_mutate("add", texts=[SAFE], expected_version=shield.read_memory_snapshot()["version"])
        self.lesson_id = shield.load_structured_memory()[0]["id"]

    def snapshot(self):
        p = shield.STRUCTURED_MEMORY_FILE
        return p.read_bytes(), p.stat().st_mtime_ns, p.stat().st_ino

    async def get_view(self):
        response = await self.client.get("/api/v1/admin/memory", headers={"X-Astra-Session": self.token})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertIn("no-store", response.headers["cache-control"])
        return response.json()

    async def mutate(self, operation, version=None, token=True):
        base = "/api/v1/admin/memory"
        method, url, body = {
            "add": ("POST", base, {"text": SAFE + "等待量能确认"}),
            "replace": ("PUT", base, {"items": [SAFE + "等待量能确认"]}),
            "delete": ("DELETE", base + "/0", None),
            "toggle": ("POST", base + "/toggle/" + self.lesson_id, None),
            "reset": ("POST", base + "/reset", None),
        }[operation]
        params = {"lesson_id": self.lesson_id} if operation == "delete" else {}
        if version is not None:
            if body is not None:
                body["expected_version"] = version
            else:
                params["expected_version"] = version
        return await self.client.request(
            method,
            url,
            json=body,
            params=params,
            headers={"X-Astra-Session": self.token} if token else {},
        )

    async def test_empty_get_is_pure_and_does_not_fallback(self):
        shield.STRUCTURED_MEMORY_FILE.write_text("[]")
        shield.AI_MEMORY_MD_FILE.write_text("- stale legacy")
        before = self.snapshot()

        def memory_files():
            return {p for p in self.root.iterdir() if p.name not in {"admin.db", "admin.db-wal", "admin.db-shm"}}

        files = memory_files()
        with (
            patch.object(shield, "_commit", side_effect=AssertionError("GET wrote memory")),
            patch.object(shield, "_memory_lock", side_effect=AssertionError("GET took write lock")),
        ):
            first = await self.get_view()
            second = await self.get_view()
        self.assertEqual(first, second)
        self.assertEqual(first["items"], [])
        self.assertEqual(first["structured_lessons"], [])
        self.assertEqual(first["raw"], "")
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(memory_files(), files)
        self.audit_mock.assert_not_called()

    async def test_get_rejects_anonymous_and_invalid_session(self):
        for headers in ({}, {"X-Astra-Session": "invalid"}):
            response = await self.client.get("/api/v1/admin/memory", headers=headers)
            self.assertEqual(response.status_code, 401)

    async def test_revoked_session_cannot_write(self):
        self.store.logout(self.token)
        before = self.snapshot()
        response = await self.mutate("reset", shield.read_memory_snapshot()["version"])
        self.assertEqual(response.status_code, 401)
        self.assertEqual(self.snapshot(), before)


def contract_case(operation, case):
    async def test(self):
        version = (await self.get_view())["version"]
        if case == "stale":
            shield.toggle_lesson(self.lesson_id, expected_version=version)
        before = self.snapshot()
        if case == "anonymous":
            response = await self.mutate(operation, version, token=False)
            expected = 401
        elif case == "missing":
            response = await self.mutate(operation)
            expected = 428
        else:
            response = await self.mutate(operation, version)
            expected = 409 if case == "stale" else 200
        self.assertEqual(response.status_code, expected, response.text)
        if expected != 200:
            self.assertEqual(self.snapshot(), before)
            self.audit_mock.assert_not_called()
        else:
            current = await self.get_view()
            self.assertNotEqual(current["version"], version)
            self.assertNotEqual(self.snapshot(), before)
            self.audit_mock.assert_called_once()
            after = self.snapshot()
            replay = await self.mutate(operation, version)
            self.assertEqual(replay.status_code, 409)
            self.assertEqual(self.snapshot(), after)

    return test


for operation in OPERATIONS:
    for case in ("anonymous", "missing", "stale", "success"):
        setattr(MemoryRouteTests, f"test_{operation}_{case}", contract_case(operation, case))


if __name__ == "__main__":
    unittest.main()
