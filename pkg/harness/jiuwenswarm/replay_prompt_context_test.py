"""Prompt replay clocks preserve real execution clocks; no model/server launch."""
import asyncio
from datetime import datetime, timezone
import hashlib
import importlib.util
import inspect
import json
import os
import platform
from pathlib import Path
import secrets
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

DIRECTORY = Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location("replay_context", DIRECTORY / "replay_prompt_context.py")
replay = importlib.util.module_from_spec(spec)
spec.loader.exec_module(replay)
CONTEXT = dict(schema_version=1, input_timestamp="2026-10-29 12:02:17",
               system_date="2026-10-29", timezone="Asia/Shanghai",
               runtime_dir="/run/aries-jiuwen-0123456789abcdef")


def fixture_builder(*, suffix="default"):
    return datetime.now(timezone.utc), suffix


def fixture_platform_builder():
    import platform as plat
    import math
    return datetime.now(timezone.utc), plat.system(), plat.release(), math.sqrt(4)


def async_factory(marker):
    async def callback(*, suffix="default"):
        await asyncio.sleep(0)
        return datetime.now(timezone.utc), marker, suffix
    return callback


class ReplayPromptContextTests(unittest.TestCase):
    def test_context_rejects_malformed_inputs(self):
        cases = [dict(CONTEXT, schema_version=True), dict(CONTEXT, extra=True),
                 dict(CONTEXT, input_timestamp="2026-02-30 00:00:00"),
                 dict(CONTEXT, input_timestamp="2026-1-1 01:01:01"),
                 dict(CONTEXT, system_date="2026-10-32"),
                 dict(CONTEXT, timezone="UTC"),
                 dict(CONTEXT, runtime_dir="/run/aries-jiuwen-0123456789abcdef/../other")]
        self.assertEqual(replay.validate(dict(CONTEXT)), CONTEXT)
        for value in cases:
            with self.subTest(value=value), self.assertRaises((TypeError, ValueError)):
                replay.validate(value)

    def test_two_prompt_clocks_leave_real_clocks_running(self):
        input_clock, day_clock = replay.clocks(CONTEXT)
        self.assertEqual(input_clock.now(timezone.utc).isoformat(), "2026-10-29T04:02:17+00:00")
        self.assertEqual(day_clock.now(timezone.utc).astimezone().strftime("%Y-%m-%d"), "2026-10-29")
        before_wall, before_monotonic = time.time_ns(), time.monotonic_ns()
        time.sleep(0.003)
        self.assertGreater(time.time_ns(), before_wall)
        self.assertGreater(time.monotonic_ns(), before_monotonic)
        self.assertIs(replay.datetime, datetime)
        self.assertIs(fixture_builder.__globals__["datetime"], datetime)

    def test_function_clone_keeps_body_defaults_closure_and_async_behavior(self):
        input_clock, _ = replay.clocks(CONTEXT)
        clone = replay.clone_with_clock(fixture_builder, input_clock)
        self.assertIs(clone.__code__, fixture_builder.__code__)
        self.assertIsNot(clone.__globals__, fixture_builder.__globals__)
        self.assertEqual(clone()[1], "default")
        self.assertEqual(clone(suffix="same")[0].isoformat(), "2026-10-29T04:02:17+00:00")
        original = async_factory("closure-preserved")
        clone_async = replay.clone_with_clock(original, input_clock)
        self.assertTrue(inspect.iscoroutinefunction(clone_async))
        self.assertIs(clone_async.__closure__, original.__closure__)
        value, marker, suffix = asyncio.run(clone_async(suffix="explicit"))
        self.assertEqual((marker, suffix), ("closure-preserved", "explicit"))
        self.assertEqual(value.isoformat(), "2026-10-29T04:02:17+00:00")
        self.assertIs(original.__globals__["datetime"], datetime)

    @unittest.skipUnless(sys.platform == "linux", "V2 supports Linux prompt context only")
    def test_v2_platform_binding_is_private_to_original_prompt_function(self):
        context = dict(CONTEXT, schema_version=2, kernel_release="1.2.3-recorded-fixture")
        self.assertEqual(replay.validate(context), context)
        for bad in ("", "Linux anything", "a" * 257, "1.2.3\n"):
            with self.assertRaises(ValueError):
                replay.validate(dict(context, kernel_release=bad))
        with self.assertRaises(ValueError):
            replay.validate(dict(CONTEXT, kernel_release=""))
        before_platform, before_uname = platform.release(), os.uname().release
        before_environment = dict(os.environ)
        before_tool = subprocess.check_output(["uname", "-r"])
        original_builtins = fixture_platform_builder.__globals__["__builtins__"]
        _, day = replay.clocks(context)
        clone = replay.clone_with_clock(fixture_platform_builder, day, context["kernel_release"])
        self.assertIs(clone.__code__, fixture_platform_builder.__code__)
        self.assertEqual(clone()[1:], ("Linux", "1.2.3-recorded-fixture", 2.0))
        self.assertEqual(fixture_platform_builder()[2], before_platform)
        self.assertEqual(platform.release(), before_platform)
        self.assertEqual(os.uname().release, before_uname)
        self.assertIs(fixture_platform_builder.__globals__["__builtins__"], original_builtins)
        self.assertIs(sys.modules["platform"], platform)
        self.assertEqual(dict(os.environ), before_environment)
        self.assertEqual(subprocess.check_output(["uname", "-r"]), before_tool)
        self.assertIsNot(clone.__globals__["__builtins__"], original_builtins)

    def test_install_checks_both_source_pins_before_mutating_functions(self):
        with tempfile.TemporaryDirectory() as temporary:
            files = [Path(temporary) / name for name in ("interface.py", "rail.py")]
            for path in files:
                path.write_text("# native fixture\n")
            modules = [SimpleNamespace(__file__=str(files[0]), build_user_prompt=fixture_builder),
                       SimpleNamespace(__file__=str(files[1]), RuntimePromptRail=type("Rail", (), {"before_model_call": async_factory("marker")}))]
            pins = dict(zip(replay.PINS, [hashlib.sha256(path.read_bytes()).hexdigest() for path in files]))
            original = modules[1].RuntimePromptRail.before_model_call
            files[1].write_text("# changed native source\n")
            with patch.object(replay, "PINS", pins), patch.object(replay.importlib, "import_module", side_effect=modules):
                with self.assertRaisesRegex(RuntimeError, "source pin mismatch"):
                    replay.install(CONTEXT)
            self.assertIs(modules[0].build_user_prompt, fixture_builder)
            self.assertIs(modules[1].RuntimePromptRail.before_model_call, original)
            files[1].write_text("# native fixture\n")
            with patch.object(replay, "PINS", pins), patch.object(replay.importlib, "import_module", side_effect=modules):
                evidence = replay.install(CONTEXT)
            self.assertEqual(evidence["execution_clocks"], "unchanged")
            self.assertEqual(evidence["context"], CONTEXT)
            self.assertIsNot(modules[0].build_user_prompt, fixture_builder)
            self.assertIs(modules[0].build_user_prompt.__code__, fixture_builder.__code__)

    @unittest.skipUnless(sys.platform.startswith("linux") and os.geteuid() == 0, "private /run launch fixture requires Linux root")
    def test_subprocess_launch_imports_native_setup_then_installs_before_main(self):
        runtime = Path("/run/aries-jiuwen-" + secrets.token_hex(8))
        context = dict(CONTEXT, runtime_dir=str(runtime))
        with tempfile.TemporaryDirectory(dir="/run", prefix="aries-prompt-test-") as temporary:
            root = Path(temporary)
            package = root / "jiuwenswarm/server"
            package.mkdir(parents=True)
            (root / "jiuwenswarm/__init__.py").write_text("")
            (package / "__init__.py").write_text("")
            (package / "app_agentserver.py").write_text(
                "import json, os, sys\nfrom pathlib import Path\n"
                "state=Path(os.environ['PROBE_STATE'])\n"
                "state.write_text(json.dumps(['native import']))\n"
                "def main():\n"
                " events=json.loads(state.read_text()); events.append('main'); state.write_text(json.dumps(events))\n"
                " assert sys.argv == ['jiuwenswarm-agentserver','--port','18866','--dotenv','/fixture.env']\n"
                " evidence=json.loads(Path(os.environ['PROBE_PREPARED']).read_text())\n"
                " assert evidence['replay_prompt_context']['protocol']=='fixture-installed'\n")
            runtime.mkdir(mode=0o700)
            try:
                (runtime / "home").mkdir()
                prepared = runtime / "home/prepared.json"
                prepared.write_text(json.dumps({"native": "preserved"}))
                path = runtime / "spec.json"
                path.write_text(json.dumps({"replay_prompt_context": context}))
                runner = root / "runner.py"
                runner.write_text(
                    "import importlib.util,json,os,sys\nfrom pathlib import Path\n"
                    f"spec=importlib.util.spec_from_file_location('replay',{str(DIRECTORY / 'replay_prompt_context.py')!r})\n"
                    "module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module)\n"
                    "def install(context):\n"
                    " state=Path(os.environ['PROBE_STATE']); events=json.loads(state.read_text());events.append('install');state.write_text(json.dumps(events))\n"
                    " return {'protocol':'fixture-installed'}\n"
                    "module.install=install\n"
                    "module.launch()\n")
                env = dict(os.environ, PYTHONPATH=str(root), PROBE_STATE=str(root / "state.json"), PROBE_PREPARED=str(prepared), PYTHONDONTWRITEBYTECODE="1")
                result = subprocess.run([sys.executable, str(runner), str(path), "--port", "18866", "--dotenv", "/fixture.env"], env=env, text=True, capture_output=True, timeout=20)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(json.loads((root / "state.json").read_text()), ["native import", "install", "main"])
                self.assertEqual(json.loads(prepared.read_text())["native"], "preserved")
            finally:
                import shutil
                shutil.rmtree(runtime)

    @unittest.skipUnless(os.environ.get("ARIES_NATIVE_PROMPT_PROBE") == "1", "requires cached pinned Jiuwen image")
    def test_real_pinned_native_formatter_uses_recorded_timestamp_without_server(self):
        from jiuwenswarm.server.runtime.agent_adapter import interface
        from jiuwenswarm.agents.harness.common.rails.runtime_prompt_rail import RuntimePromptRail
        native_builder = interface.build_user_prompt
        native_callback = RuntimePromptRail.before_model_call
        original_datetime = native_builder.__globals__["datetime"]
        native_context = dict(CONTEXT, schema_version=2, system_date="2001-02-03",
                              kernel_release="1.2.3-recorded-native-fixture")
        real_kernel = platform.release()
        proof = replay.install(native_context)
        generated = interface.build_user_prompt("fixture prompt", {}, "web", "zh")
        start = generated.index('{"source"')
        envelope = json.loads(generated[start:])
        self.assertEqual(envelope["timestamp"], CONTEXT["input_timestamp"])
        self.assertEqual(envelope["content"], "fixture prompt")
        self.assertEqual(envelope["source"], "web")
        self.assertEqual(proof["execution_clocks"], "unchanged")
        self.assertEqual(proof["protocol"], "jiuwen-prompt-context-v2")
        self.assertEqual(proof["execution_platform"], "unchanged")
        self.assertIs(native_builder.__globals__["datetime"], original_datetime)
        self.assertIs(interface.build_user_prompt.__code__, native_builder.__code__)
        self.assertIs(RuntimePromptRail.before_model_call.__code__, native_callback.__code__)
        self.assertTrue(inspect.iscoroutinefunction(RuntimePromptRail.before_model_call))
        self.assertEqual(RuntimePromptRail.before_model_call.__globals__["datetime"].now(timezone.utc).astimezone().strftime("%Y-%m-%d"), native_context["system_date"])

        class TimeSectionCaptured(Exception):
            pass

        class CaptureTimeSection:
            section = None
            def remove_section(self, name):
                pass
            def add_section(self, section):
                if section.name == "time":
                    self.section = section
                    # Native date text is the first produced section. Stop here
                    # before unrelated runtime files and attachment callbacks.
                    raise TimeSectionCaptured()

        class EnvironmentCaptured(Exception):
            pass

        class CaptureEnvironment:
            section = None
            def remove_section(self, name):
                pass
            def add_section(self, section):
                if section.name == "env":
                    self.section = section
                    raise EnvironmentCaptured()

        environment = CaptureEnvironment()
        env_rail = RuntimePromptRail(language="cn")
        env_rail.system_prompt_builder = environment
        env_rail._configured_model_names = lambda: []
        with tempfile.TemporaryDirectory() as temporary:
            # Only the fixture's private clone sees this nonexistent state path.
            with patch.dict(RuntimePromptRail.before_model_call.__globals__,
                            get_runtime_state_path=lambda _: str(Path(temporary) / "missing.yaml")):
                with self.assertRaises(EnvironmentCaptured):
                    asyncio.run(env_rail.before_model_call(SimpleNamespace(extra={})))
        self.assertIn("- OS 版本：Linux 1.2.3-recorded-native-fixture", environment.section.content["cn"])
        self.assertEqual(platform.release(), real_kernel)
        self.assertIs(sys.modules["platform"], platform)

        collector = CaptureTimeSection()
        rail = RuntimePromptRail(language="cn")
        rail.system_prompt_builder = collector
        with self.assertRaises(TimeSectionCaptured):
            asyncio.run(rail.before_model_call(SimpleNamespace(extra={})))
        self.assertIn("当前日期：2001-02-03（周六）", collector.section.content["cn"])
        self.assertIn("本周日期范围：2001-01-29 至 2001-02-04", collector.section.content["cn"])


if __name__ == "__main__":
    unittest.main()
