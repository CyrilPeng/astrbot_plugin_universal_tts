"""跨操作回归：使用真实插件、内存 Web bridge、临时样本目录与离线 HTTP transport。"""

import asyncio
import importlib
import json
import os
import subprocess
import sys
import tempfile
import time
import types
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx

from test_webui import PLUGIN_DIR, _Config, _Context, _FakeUpload, _install_stubs


def engine_config(name):
    return {
        "__template_key": "openai_compat",
        "instance_name": name,
        "api_base": f"https://{name.lower()}.invalid/v1",
        "api_key": f"fixture-key-{name}",
    }


class RegressionTests(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        cls.web = _install_stubs()
        package = types.ModuleType("tts_review_fixture")
        package.__path__ = [str(PLUGIN_DIR)]
        sys.modules[package.__name__] = package
        cls.mod = importlib.import_module(f"{package.__name__}.main")
        cls.engines = importlib.import_module(f"{package.__name__}.engines")

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(temp.name)
        self.web.request.query = {}
        self.web.request.payload = {}
        self.web.request.upload = None
        self.config = _Config(enable=True, active_engine="A", engines=[engine_config("A"), engine_config("B")])
        self.plugin = self.mod.UniversalTTSPlugin(_Context(), self.config)
        self.addAsyncCleanup(self.plugin.terminate)

    async def call(self, handler, **payload):
        self.web.request.payload = payload
        return await getattr(self.plugin, handler)()

    async def test_two_windows_never_merge_an_old_draft_with_another_engine(self):
        snapshot = self.plugin._build_engines_payload()
        draft = dict(snapshot["engines"][0], model="new-model")
        self.assertEqual(draft["api_key"], "")
        reordered = await self.call("web_reorder_engines", order=[1, 0], token=snapshot["token"])
        self.assertTrue(reordered["__ok__"])
        with patch.object(self.plugin, "_run_preview_job", new_callable=AsyncMock) as job:
            for token in ("", snapshot["token"]):
                for handler in ("web_save_engine", "web_test_engine"):
                    res = await self.call(handler, index=0, engine=draft, token=token)
                    self.assertFalse(res["__ok__"], handler)
            job.assert_not_called()
            self.assertFalse(self.plugin._preview_jobs)
        self.assertEqual(self.config["engines"], [engine_config("B"), engine_config("A")])
        # 重开 A 得到新版本和新位置；同源留空的密钥仍沿用 A 的密钥。
        calls = []
        def respond(request):
            calls.append((request.url.host, request.headers["Authorization"]))
            return httpx.Response(200, headers={"Content-Type": "audio/wav"}, content=b"RIFF-fixture")
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            with patch.object(self.engines.OpenAICompatEngine, "_get_client", return_value=client):
                started = await self.call("web_test_engine", index=1, engine=draft, token=reordered["data"]["token"])
                self.assertTrue(started["__ok__"])
                job = self.plugin._preview_jobs[started["data"]["job_id"]]
                async def wait_done():
                    while job["status"] == "pending":
                        await asyncio.sleep(0)
                await asyncio.wait_for(wait_done(), timeout=2)
                self.assertEqual(job["status"], "done")
        self.assertEqual(calls, [("a.invalid", "Bearer fixture-key-A")])

    async def test_schema_deletion_conflicts_before_lookup_or_credential_merge(self):
        snapshot = self.plugin._build_engines_payload()
        # 模拟另一个入口直接保存配置：B 补到原本属于 A 的下标。
        self.config["engines"].pop(0)
        with patch.object(self.plugin, "_normalize_engine") as merge, patch.object(self.plugin, "_run_preview_job") as job:
            for handler in ("web_test_engine", "web_save_engine"):
                res = await self.call(handler, index=0, engine=snapshot["engines"][0], token=snapshot["token"])
                self.assertEqual(res["status_code"], 409)
            merge.assert_not_called()
            job.assert_not_called()
        self.assertFalse(self.plugin._preview_jobs)
        self.assertEqual(self.config["engines"], [engine_config("B")])

    async def test_list_and_preview_agree_on_indices_in_legacy_configs(self):
        self.config["engines"].insert(0, None)
        snap = self.plugin._build_engines_payload()
        self.assertEqual([e["instance_name"] for e in snap["engines"]], ["A", "B"])
        with patch.object(self.plugin, "_run_preview_job", new_callable=AsyncMock) as job:
            started = await self.call("web_test_engine", index=1, token=snap["token"])
            await asyncio.sleep(0)
            job.assert_awaited_once_with(started["data"]["job_id"], engine_config("B"))
        for invalid in (None, "", False, 0.5):
            res = await self.call("web_reorder_engines", order=[invalid, 1], token=snap["token"])
            self.assertFalse(res["__ok__"])

    async def test_changing_provider_requires_its_own_key(self):
        snap = self.plugin._build_engines_payload()
        draft = dict(snap["engines"][0], api_base="https://new.invalid/v1")
        result = await self.call("web_test_engine", index=0, engine=draft, token=snap["token"])
        self.assertFalse(result["__ok__"])
        self.assertFalse(self.plugin._preview_jobs)
        draft["api_key"] = "replacement-fixture"
        result = await self.call("web_save_engine", index=0, engine=draft, token=snap["token"])
        self.assertTrue(result["__ok__"])
        self.assertEqual(self.config["engines"][0]["api_key"], draft["api_key"])
        snap = self.plugin._build_engines_payload()
        same_origin = dict(snap["engines"][0], api_base="https://NEW.invalid:443/another-path")
        result = await self.call("web_save_engine", index=0, engine=same_origin, token=snap["token"])
        self.assertTrue(result["__ok__"])
        self.assertEqual(self.config["engines"][0]["api_key"], draft["api_key"])

    async def test_default_export_redacts_literal_headers_but_preserves_placeholders(self):
        marker = "test-only-export-marker"
        raw = "\n".join(["Authorization: Bearer " + marker, "Cookie: session=" + marker,
                         "X-Private: " + marker + " ${API_KEY}", "Api-Key: ${API_KEY}",
                         "Content-Type: application/json"])
        self.config["engines"] = [{"__template_key": "custom_http", "api_key": marker, "headers": raw}]
        exported = (await self.plugin.web_export_config())["data"]
        self.assertNotIn(marker, json.dumps(exported))
        self.assertEqual(exported["config"]["engines"][0]["headers"],
                         "Api-Key: ${API_KEY}\nContent-Type: application/json")
        self.web.request.query = {"include_secrets": "true"}
        full = (await self.plugin.web_export_config())["data"]["config"]["engines"][0]
        self.assertEqual((full["headers"], full["api_key"]), (raw, marker))

    async def test_sample_import_and_file_operations_enforce_the_same_root(self):
        root = self.plugin._data_dir / self.mod.SAMPLE_REL_DIR
        root.mkdir(parents=True)
        valid = root / "fixture.wav"
        valid.write_bytes(b"RIFF")
        outside = Path("other-fixture.wav").resolve()
        outside.write_bytes(b"unchanged")
        ref = self.mod.SAMPLE_REL_DIR + "/fixture.wav"
        bad = [self.mod.SAMPLE_REL_DIR + "/readme.txt", "../fixture.wav", self.mod.SAMPLE_REL_DIR + "/../other.wav"]
        if os.name == "nt":
            bad.append("NUL.wav")
        for raw in bad:
            with self.subTest(path=raw), self.assertRaises(ValueError):
                self.mod.resolve_sample(raw)
        for legacy in (ref, str(valid), str(valid.resolve()), "plugin_data/" + str(valid.relative_to("data/plugin_data")),
                       valid.name):
            result = await self.call("web_import_config", config={"voice_clone_samples": [legacy]})
            self.assertTrue(result["__ok__"], legacy)
            self.assertEqual(self.config["voice_clone_samples"], [ref])
            self.assertEqual(self.plugin._engine._resolve_sample_path([legacy]), valid.resolve())
        result = await self.call("web_import_config", config={"voice_clone_samples": [str(outside)], "enable": False})
        self.assertFalse(result["__ok__"])
        self.assertTrue(self.config["enable"])
        self.assertEqual(self.config["voice_clone_samples"], [ref])
        # 旧配置也要经过相同检查，而不是把“在列表中”当成读写许可。
        self.config["voice_clone_samples"] = [str(outside)]
        self.web.request.query = {"path": str(outside)}
        self.assertEqual((await self.plugin.web_list_samples())["data"]["samples"], [])
        self.assertFalse((await self.plugin.web_download_sample())["__ok__"])
        self.assertFalse((await self.call("web_delete_sample", path=str(outside)))["__ok__"])
        self.assertFalse((await self.call("web_rename_sample", path=str(outside), new_name="other.wav"))["__ok__"])
        with self.assertRaises(ValueError):
            self.plugin._engine._resolve_sample_path([str(outside)])
        self.assertEqual(outside.read_bytes(), b"unchanged")
        self.assertEqual(valid.read_bytes(), b"RIFF")

    def test_sample_link_is_not_a_regular_sample(self):
        root = self.plugin._data_dir / self.mod.SAMPLE_REL_DIR
        root.mkdir(parents=True)
        other = Path("marker.wav").resolve()
        other.write_bytes(b"marker")
        link = root / "linked.wav"
        try:
            link.symlink_to(other)
        except OSError as exc:
            if getattr(exc, "winerror", None) != 1314:
                raise
            self.skipTest(f"当前文件系统未授予创建符号链接的权限: {exc}")
        with self.assertRaises(ValueError):
            self.mod.resolve_sample(str(link))
        self.assertEqual(other.read_bytes(), b"marker")

    async def test_linked_directory_is_rejected_by_import_download_and_voice_clone(self):
        root = self.plugin._data_dir / self.mod.SAMPLE_REL_DIR
        root.mkdir(parents=True)
        outside = Path("other-samples").resolve()
        outside.mkdir()
        (outside / "fixture.wav").write_bytes(b"unchanged")
        link = root / "linked"
        if os.name == "nt":
            # 目录联接不同于文件符号链接，常规 Windows 账户也可验证目录边界。
            subprocess.run(["cmd.exe", "/d", "/c", "mklink", "/J", str(link), str(outside)],
                           stdout=subprocess.DEVNULL, check=True, timeout=10)
        else:
            link.symlink_to(outside, target_is_directory=True)
        rel = self.mod.SAMPLE_REL_DIR + "/linked/fixture.wav"
        self.assertTrue((link / "fixture.wav").is_file())
        res = await self.call("web_import_config", config={"voice_clone_samples": [rel]})
        self.assertFalse(res["__ok__"])
        self.config["voice_clone_samples"] = [rel]
        self.web.request.query = {"path": rel}
        self.assertFalse((await self.plugin.web_download_sample())["__ok__"])
        clone = self.engines.MiMoV25CloneEngine({"api_key": "fixture"}, self.config)
        with self.assertRaises(ValueError):
            clone._get_voice_base64()
        self.assertEqual((outside / "fixture.wav").read_bytes(), b"unchanged")

    async def test_upload_rename_delete_return_the_next_usable_version(self):
        before = self.plugin._config_token()
        self.web.request.upload = _FakeUpload("voice.wav")
        uploaded = (await self.plugin.web_upload_sample())["data"]
        self.assertNotEqual(before, uploaded["token"])
        renamed = await self.call("web_rename_sample", token=uploaded["token"], path=uploaded["path"], new_name="new.wav")
        self.assertTrue(renamed["__ok__"])
        self.assertNotEqual(renamed["data"]["token"], uploaded["token"])
        deleted = await self.call("web_delete_sample", token=renamed["data"]["token"], path=renamed["data"]["path"])
        self.assertTrue(deleted["__ok__"])
        self.assertEqual(deleted["data"], {"samples": [], "token": self.plugin._config_token()})

    async def test_failed_switch_keeps_serving_audio_with_old_engine(self):
        await self.plugin.initialize()
        old = self.plugin._engine
        self.config["engines"][1]["api_key"] = ""
        result = await self.call("web_activate_engine", name="B")
        self.assertFalse(result["__ok__"])
        self.assertIs(old, self.plugin._get_engine_for_session("following"))
        self.assertEqual(self.config["active_engine"], "A")
        self.assertEqual(self.config.saved, 0)
        async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _: httpx.Response(
                200, content=b"RIFF", headers={"Content-Type": "audio/wav"}))) as client:
            with patch.object(old, "_get_client", return_value=client):
                self.assertEqual(await self.plugin._synthesize_with_stats(old, "still working"), (b"RIFF", "wav"))

    async def test_failed_save_does_not_publish_or_persist_new_selection(self):
        await self.plugin.initialize()
        old = self.plugin._engine
        with patch.object(self.config, "save_config_async", side_effect=OSError("fixture write failed")):
            result = await self.call("web_activate_engine", name="B")
        self.assertFalse(result["__ok__"])
        self.assertEqual(self.config["active_engine"], "A")
        self.assertIs(self.plugin._engine, old)

    async def test_pending_rename_keeps_old_routes_until_persistence_finishes(self):
        await self.plugin.initialize()
        old = self.plugin._engine
        self.plugin._session_bindings["bound"] = "A"
        started, release = asyncio.Event(), asyncio.Event()

        async def hold_save():
            started.set()
            await release.wait()

        snap = self.plugin._build_engines_payload()
        draft = dict(snap["engines"][0], instance_name="renamed")
        with patch.object(self.config, "save_config_async", side_effect=hold_save):
            update = asyncio.create_task(self.call("web_save_engine", index=0, engine=draft, token=snap["token"]))
            try:
                await asyncio.wait_for(started.wait(), timeout=2)
                self.assertIs(self.plugin._get_engine_for_session("following"), old)
                self.assertEqual(self.plugin._get_engine_for_session("bound").instance_name, "A")
                self.assertEqual(self.plugin._session_bindings["bound"], "A")
            finally:
                release.set()
                result = await update
        self.assertTrue(result["__ok__"])
        self.assertEqual(self.plugin._get_engine_for_session("following").instance_name, "renamed")
        self.assertEqual(self.plugin._get_engine_for_session("bound").instance_name, "renamed")

    async def test_old_requests_finish_before_the_old_engine_is_closed(self):
        await self.plugin.initialize()
        old = self.plugin._engine
        entered, release = asyncio.Event(), asyncio.Event()
        async def held(text):
            entered.set()
            await release.wait()
            return b"RIFF", "wav"
        with patch.object(old, "synthesize", side_effect=held), patch.object(old, "close", new_callable=AsyncMock) as close:
            tasks = [asyncio.create_task(self.plugin._synthesize_with_stats(old, str(n))) for n in range(2)]
            try:
                await asyncio.wait_for(entered.wait(), timeout=2)
                self.assertTrue((await self.call("web_activate_engine", name="B"))["__ok__"])
                self.assertEqual(self.plugin._get_engine_for_session("new").instance_name, "B")
                close.assert_not_awaited()
                tasks[0].cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await tasks[0]
                close.assert_not_awaited()
            finally:
                release.set()
                await asyncio.gather(*tasks, return_exceptions=True)
            self.assertEqual(tasks[1].result(), (b"RIFF", "wav"))
            close.assert_awaited_once()
        self.assertFalse(self.plugin._retired_engines)

    async def test_rename_migrates_exact_bindings_and_survives_restart(self):
        await self.plugin.initialize()
        mute = self.mod.DISABLED_ENGINE
        self.plugin._session_bindings = {"one": "B", "two": "B", "other": "A", "quiet": mute}
        draft = dict(self.plugin._build_engines_payload()["engines"][1], instance_name="C")
        res = await self.call("web_save_engine", index=1, engine=draft, token=self.plugin._config_token())
        self.assertTrue(res["__ok__"])
        restarted = self.mod.UniversalTTSPlugin(_Context(), self.config)
        self.addAsyncCleanup(restarted.terminate)
        await restarted.initialize()
        for inst in (self.plugin, restarted):
            self.assertEqual(inst._session_bindings, {"one": "C", "two": "C", "other": "A", "quiet": mute})
            for session in ("one", "two"):
                self.assertEqual(inst._get_engine_for_session(session).instance_name, "C")
            self.assertEqual(inst._get_engine_for_session("new").instance_name, "A")
            self.assertIsNone(inst._get_engine_for_session("quiet"))

    async def test_disabled_start_hot_enable_and_unload_preserve_runtime_state(self):
        self.config["enable"] = False
        active = {"quiet": {"count": 4, "last_at": time.time(), "engine": "B"}}
        self.plugin._activity_file.write_text(json.dumps(active), encoding="utf-8")
        self.plugin._bindings_file.write_text(json.dumps({"quiet": self.mod.DISABLED_ENGINE}), encoding="utf-8")
        self.plugin._runtime_state_file.write_text('{"runtime_enabled":false}', encoding="utf-8")
        await self.plugin.initialize()
        self.assertIsNone(self.plugin._engine)
        self.assertTrue((await self.call("web_save_settings", values={"enable": True}))["__ok__"])
        self.assertIsNotNone(self.plugin._engine)
        self.assertFalse(self.plugin._runtime_enabled)
        self.assertIsNone(self.plugin._get_engine_for_session("quiet"))
        await self.plugin.terminate()
        self.assertEqual(json.loads(self.plugin._activity_file.read_text(encoding="utf-8")), active)
        self.assertEqual(json.loads(self.plugin._bindings_file.read_text(encoding="utf-8")), {"quiet": self.mod.DISABLED_ENGINE})
        self.assertFalse(json.loads(self.plugin._runtime_state_file.read_text(encoding="utf-8"))["runtime_enabled"])

    async def test_only_a_matching_record_is_replaced(self):
        class Plain:
            def __init__(self, text): self.text = text
        class Record(types.SimpleNamespace): pass
        class Reply(types.SimpleNamespace): pass
        self.plugin._tts_audio_text.update({"older.wav": "older", "latest.wav": "latest"})
        unknown, expired = Record(file="other.wav"), Record(file="removed.wav")
        reply = Reply(chain=[unknown, Record(url="older.wav"), expired])
        with patch.object(self.mod, "Comp", types.SimpleNamespace(Plain=Plain, Record=Record, Reply=Reply)):
            await self.plugin.tts_reply_fix(types.SimpleNamespace(get_messages=lambda: [reply]))
        self.assertIs(reply.chain[0], unknown)
        self.assertEqual(reply.chain[1].text, "older")
        self.assertIs(reply.chain[2], expired)

    async def test_custom_encoded_audio_and_json_wrappers(self):
        cases = [
            ("binary", "text/plain; charset=utf-8", b"UklG Rg==", True),
            ("binary", "application/octet-stream", b"UklGRg==", True),
            ("binary", "application/problem+json", b"UklGRg==", False),
            ("binary", "text/plain", b"UklG!Rg==", False),
            ("binary", "text/plain", b"", False),
            ("json", "application/json", b'{"audio":{"clip":"UklGRg=="}}', True),
            ("json", "application/json", b'{"audio":{"clip":null}}', False),
        ]
        for kind, mime, body, ok in cases:
            with self.subTest(kind=kind, mime=mime, body=body):
                engine = self.engines.CustomHTTPEngine({"url": "https://custom.invalid/audio", "response_type": kind,
                    "response_audio_encoding": "base64", "response_audio_path": "audio.clip"})
                transport = httpx.MockTransport(lambda _: httpx.Response(200, content=body, headers={"Content-Type": mime}))
                async with httpx.AsyncClient(transport=transport) as client:
                    with patch.object(engine, "_get_client", return_value=client):
                        if ok:
                            self.assertEqual(await engine.synthesize("fixture"), (b"RIFF", "wav"))
                        else:
                            with self.assertRaises(RuntimeError):
                                await engine.synthesize("fixture")

    async def test_audio_redirect_does_not_contact_second_origin(self):
        visited = []

        def reply(request):
            visited.append(request.url.host)
            if request.url.host == "a.invalid":
                return httpx.Response(307, headers={"Location": "https://elsewhere.invalid/audio"})
            return httpx.Response(200, content=b"RIFF")

        make_client = httpx.AsyncClient
        transport = httpx.MockTransport(reply)
        engine = self.engines.OpenAICompatEngine(engine_config("A"))
        with patch.object(httpx, "AsyncClient", side_effect=lambda **opts: make_client(transport=transport, **opts)):
            try:
                with self.assertRaisesRegex(RuntimeError, "307"):
                    await engine.synthesize("fixture")
            finally:
                await engine.close()
        self.assertEqual(visited, ["a.invalid"])

    async def test_binary_adapters_reject_errors_and_accept_audio_and_octet_stream(self):
        E = self.engines
        configs = [(E.OpenAICompatEngine, {"api_key": "fixture"}),
                   (E.AliyunEngine, {"api_key": "fixture"}),
                   (E.AzureEngine, {"subscription_key": "fixture", "region": "fixture"}),
                   (E.ElevenLabsEngine, {"api_key": "fixture", "voice_id": "fixture"}),
                   (E.CustomHTTPEngine, {"url": "https://custom.invalid/"})]
        cases = [(204, "", b"", False), (302, "text/plain", b"moved", False),
                 (200, "application/problem+json", b"{}", False), (200, "text/html", b"<html>", False),
                 (200, "application/octet-stream", b"RIFF", True), (200, "audio/wav", b"RIFF", True)]
        for cls, cfg in configs:
            engine = cls(cfg)
            for status, mime, body, ok in cases:
                with self.subTest(engine=cls.__name__, status=status, mime=mime):
                    transport = httpx.MockTransport(lambda _: httpx.Response(status, content=body, headers={"Content-Type": mime}))
                    async with httpx.AsyncClient(transport=transport) as client:
                        with patch.object(engine, "_get_client", return_value=client):
                            if ok:
                                self.assertEqual((await engine.synthesize("fixture"))[0], body)
                            else:
                                with self.assertRaises(RuntimeError):
                                    await engine.synthesize("fixture")


if __name__ == "__main__":
    unittest.main()
