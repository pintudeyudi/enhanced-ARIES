"""Reproduce pinned Jiuwen prompt inputs without changing execution clocks.

Only two native prompt-builder functions receive a private datetime binding.
V2 also gives the rail a private import of the recorded Linux prompt release.
Their source, bytecode, tool semantics and every other module's clock stay intact.
The context is extracted from an integrity-checked original Tape by ARIES.
"""
import builtins
from datetime import datetime, timedelta, timezone
import hashlib
import importlib
import json
from pathlib import Path
import re
import types
import sys


PINS = {
    "jiuwenswarm.server.runtime.agent_adapter.interface":
        "57958ae9286d974167898c4764b80616ad7268c11f69f5bf0a60641f4c0a9b95",
    "jiuwenswarm.agents.harness.common.rails.runtime_prompt_rail":
        "60f1a1f888fcc6b18cb18ec99258628706e14f3632d28e7bbd464d79bb994930",
}


def validate(context):
    fields = {"schema_version", "input_timestamp", "system_date", "timezone", "runtime_dir"}
    if isinstance(context, dict) and context.get("schema_version") == 2:
        fields.add("kernel_release")
    if (not isinstance(context, dict) or set(context) != fields
            or type(context["schema_version"]) is not int or context["schema_version"] not in (1, 2)
            or context["timezone"] != "Asia/Shanghai"
            or not isinstance(context["runtime_dir"], str)
            or not re.fullmatch(r"/run/aries-jiuwen-[0-9a-f]{16}", context["runtime_dir"])):
        raise ValueError("unsupported Jiuwen replay prompt context")
    if context["schema_version"] == 2 and (not isinstance(context["kernel_release"], str)
            or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._+~-]{0,255}", context["kernel_release"])):
        raise ValueError("invalid recorded Linux prompt release")
    for key, fmt in (("input_timestamp", "%Y-%m-%d %H:%M:%S"), ("system_date", "%Y-%m-%d")):
        value = context[key]
        if not isinstance(value, str) or datetime.strptime(value, fmt).strftime(fmt) != value:
            raise ValueError("invalid replay prompt date")
    return context


def clone_with_clock(function, clock, kernel_release=None):
    if not isinstance(function, types.FunctionType) or function.__globals__.get("datetime") is not datetime:
        raise RuntimeError("native prompt datetime binding changed")
    namespace = dict(function.__globals__)
    namespace["datetime"] = clock
    if kernel_release is not None:
        if sys.platform != "linux":
            raise RuntimeError("Linux prompt replay requires a Linux harness")
        # The pinned callback imports platform *inside* its body. Replace only
        # this clone's import binding; never mutate platform or sys.modules.
        original_builtins = function.__globals__.get("__builtins__", builtins)
        private_builtins = dict(original_builtins if isinstance(original_builtins, dict)
                                else vars(original_builtins))
        original_import = private_builtins["__import__"]
        prompt_platform = types.SimpleNamespace(system=lambda: "Linux", release=lambda: kernel_release)

        def prompt_import(name, globals=None, locals=None, fromlist=(), level=0):
            if name == "platform" and level == 0 and not fromlist:
                return prompt_platform
            return original_import(name, globals, locals, fromlist, level)

        private_builtins["__import__"] = prompt_import
        namespace["__builtins__"] = private_builtins
    clone = types.FunctionType(function.__code__, namespace, function.__name__,
                               function.__defaults__, function.__closure__)
    clone.__kwdefaults__ = function.__kwdefaults__
    clone.__annotations__ = function.__annotations__
    clone.__qualname__ = function.__qualname__
    clone.__module__ = function.__module__
    clone.__dict__.update(function.__dict__)
    return clone


def clocks(context):
    validate(context)
    instant = datetime.strptime(context["input_timestamp"], "%Y-%m-%d %H:%M:%S").replace(
        tzinfo=timezone(timedelta(hours=8)))
    day = datetime.strptime(context["system_date"], "%Y-%m-%d")

    class InputClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return instant.astimezone(tz) if tz is not None else instant.replace(tzinfo=None)

    class PromptDay(datetime):
        @classmethod
        def now(cls, tz=None):
            # The native builder uses only calendar fields after astimezone().
            # Keep the recorded day independent of the new node's timezone.
            return cls(day.year, day.month, day.day, 12, tzinfo=timezone.utc)

        def astimezone(self, tz=None):
            return self if tz is None else super().astimezone(tz)

    return InputClock, PromptDay


def install(context):
    input_clock, day_clock = clocks(context)
    modules = {}
    for name, digest in PINS.items():
        module = importlib.import_module(name)
        if hashlib.sha256(Path(module.__file__).read_bytes()).hexdigest() != digest:
            raise RuntimeError("Jiuwen replay prompt builder source pin mismatch")
        modules[name] = module
    interface = modules["jiuwenswarm.server.runtime.agent_adapter.interface"]
    rail = modules["jiuwenswarm.agents.harness.common.rails.runtime_prompt_rail"].RuntimePromptRail
    user_builder = clone_with_clock(interface.build_user_prompt, input_clock)
    model_callback = clone_with_clock(rail.before_model_call, day_clock, context.get("kernel_release"))
    interface.build_user_prompt = user_builder
    rail.before_model_call = model_callback
    return {"protocol": "jiuwen-prompt-context-v" + str(context["schema_version"]), "context": dict(context),
            "source_sha256": dict(PINS), "execution_clocks": "unchanged",
            "execution_platform": "unchanged"}


def launch():
    spec_path = Path(sys.argv[1])
    spec = json.loads(spec_path.read_text())
    context = validate(spec["replay_prompt_context"])
    if str(spec_path.parent) != context["runtime_dir"]:
        raise RuntimeError("replay prompt context runtime mismatch")
    sys.argv = ["jiuwenswarm-agentserver"] + sys.argv[2:]
    # Import runs the pinned server's native dotenv and compatibility setup.
    # Calling its main function then preserves native server lifecycle/signals.
    from jiuwenswarm.server import app_agentserver
    proof = install(context)
    prepared = spec_path.parent / "home" / "prepared.json"
    evidence = json.loads(prepared.read_text())
    evidence["replay_prompt_context"] = proof
    prepared.write_text(json.dumps(evidence))
    app_agentserver.main()


if __name__ == "__main__":
    launch()
