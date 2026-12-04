"""Read-only gray template discovery; no lifecycle calls and no endpoint input.

Catalog membership is never an account-wide connect allowlist. A user selection
is resolved afresh; its identity is persisted only with an owned sandbox receipt.
"""
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
import re
import threading
import time

from gray_provider import API_ARCH, GATEWAY_ID, GRAY_API, GrayError, checked_id, number, utc

MAX_TEMPLATES = 128
MAX_BUILDS_PER_TEMPLATE = 32
CACHE_SECONDS = 60
_IMAGE = re.compile(r"[A-Za-z0-9._/:-]+@sha256:[a-fA-F0-9]{64}\Z")
_PUBLIC = ("template_id", "build_id", "architecture", "role", "name", "image", "cpu_count", "memory_mb", "created_at", "verified_at", "catalog_source", "harness_compatibility")


def snapshot_valid(value):
    """Validate a private per-sandbox identity loaded from durable local state."""
    if not isinstance(value, dict) or value.get("catalog_source") != GRAY_API:
        return False
    try:
        checked_id(value.get("template_id")); checked_id(value.get("build_id"))
        number(value.get("cpu_count"), 1, 256); number(value.get("memory_mb"), 128, 1048576)
    except GrayError:
        return False
    return (value.get("architecture") in API_ARCH and value.get("role") in ("benchmark", "ppt")
            and isinstance(value.get("image"), str) and bool(_IMAGE.fullmatch(value["image"]))
            and value.get("harness_compatibility") in ("configured", "precheck_required", "unsupported_resources"))


class TemplateCatalog:
    def __init__(self, provider):
        self.provider = provider
        self._lock = threading.Lock()
        self._rows = None
        self._checked = 0.0

    def _list(self):
        status, rows = self.provider._request("GET", "/v2/templates", timeout=15)
        if status != 200 or not isinstance(rows, list):
            raise GrayError("gray_template_inventory_failed")
        if len(rows) > MAX_TEMPLATES:
            raise GrayError("gray_template_inventory_too_large")
        result = {}
        for row in rows:
            if not isinstance(row, dict):
                raise GrayError("gray_template_inventory_invalid")
            try:
                tid = checked_id(row.get("templateID"))
            except GrayError:
                raise GrayError("gray_template_inventory_invalid") from None
            result[tid] = row
        return result

    def _detail(self, tid):
        status, template = self.provider._request("GET", "/templates/" + checked_id(tid), timeout=15)
        if status != 200 or not isinstance(template, dict) or template.get("templateID") != tid:
            raise GrayError("gray_template_identity_unconfirmed")
        if template.get("gatewayID") != GATEWAY_ID or template.get("arch") not in API_ARCH.values():
            raise GrayError("gray_template_architecture_unconfirmed")
        return template

    @staticmethod
    def _build_ids(template):
        rows = template.get("builds", [])
        if not isinstance(rows, list) or len(rows) > MAX_BUILDS_PER_TEMPLATE:
            raise GrayError("gray_template_build_inventory_invalid")
        bids = []
        current = template.get("buildID")
        if current is not None:
            bids.append(checked_id(current))
        for row in rows:
            if not isinstance(row, dict):
                raise GrayError("gray_template_build_inventory_invalid")
            bid = checked_id(row.get("buildID"))
            if bid not in bids:
                bids.append(bid)
        return bids

    def _name(self, template):
        names = template.get("names") or template.get("aliases") or []
        if isinstance(names, list):
            for name in names:
                if isinstance(name, str) and name.strip():
                    return self.provider.redact(" ".join(name.split()))[:160]
        return template["templateID"]

    def _build(self, template, bid):
        tid = template["templateID"]
        status, build = self.provider._request("GET", "/templates/" + tid + "/builds/" + checked_id(bid), timeout=15)
        if status != 200 or not isinstance(build, dict) or (build.get("templateID"), build.get("buildID")) != (tid, bid):
            raise GrayError("gray_build_identity_unconfirmed")
        if build.get("status") != "ready":
            raise GrayError("gray_build_not_ready", 409)
        image = build.get("fromImage")
        if not isinstance(image, str) or not _IMAGE.fullmatch(image) or self.provider.redact(image) != image:
            raise GrayError("template_image_digest_required", 409)
        try:
            cpu = number(build.get("cpuCount"), 1, 256)
            memory = number(build.get("memoryMB"), 128, 1048576)
        except GrayError:
            raise GrayError("gray_build_resources_unconfirmed", 409) from None
        arch = next(k for k, v in API_ARCH.items() if v == template["arch"])
        default = self.provider._allow.get((tid, bid))
        # Static configured pairs are immutable even if a catalog returns changed
        # content; do not silently revise the pinned baseline's identity.
        if default and (arch, image, cpu, memory) != (default["architecture"], default["image"], default["cpu_count"], default["memory_mb"]):
            raise GrayError("gray_build_identity_unconfirmed")
        configured_native = bool(default and default["role"] == "ppt")
        return {"template_id": tid, "build_id": bid, "architecture": arch,
                "role": default["role"] if default else "benchmark", "name": self._name(template),
                "image": image, "cpu_count": cpu, "memory_mb": memory,
                "created_at": self.provider.redact(str(build.get("createdAt", "")))[:80],
                "verified_at": utc(), "catalog_source": GRAY_API,
                "harness_compatibility": "configured" if configured_native else "precheck_required" if (cpu, memory) == (4, 8192) else "unsupported_resources"}

    def _row(self, definition):
        row = {k: definition[k] for k in _PUBLIC if k in definition}
        row.update(ready=True, status="ready", arch=row["architecture"],
                   supported_profiles=["resources"] + (["harness"] if definition["harness_compatibility"] != "unsupported_resources" else []),
                   default_profiles=[])
        pair = (row["template_id"], row["build_id"])
        arch = row["architecture"]
        for profile, definitions in (("resources", self.provider.templates), ("harness", self.provider.native_templates)):
            default = definitions.get(arch, {})
            if pair == (default.get("template_id"), default.get("build_id")):
                row["default_profiles"].append(profile)
        return row

    def _template_rows(self, tid):
        try:
            template = self._detail(tid)
            bids = self._build_ids(template)
        except GrayError as exc:
            return [{"template_id": tid, "build_id": "", "name": tid, "architecture": "unknown", "arch": "unknown",
                     "ready": False, "status": exc.code, "supported_profiles": [], "default_profiles": []}]
        rows = []
        for bid in bids:
            try:
                rows.append(self._row(self._build(template, bid)))
            except GrayError as exc:
                rows.append({"template_id": tid, "build_id": bid, "name": self._name(template),
                             "architecture": next(k for k, v in API_ARCH.items() if v == template["arch"]),
                             "arch": next(k for k, v in API_ARCH.items() if v == template["arch"]),
                             "ready": False, "status": exc.code, "supported_profiles": [], "default_profiles": []})
        return rows or [{"template_id": tid, "build_id": "", "name": self._name(template), "architecture": "unknown", "arch": "unknown",
                         "ready": False, "status": "gray_template_no_builds", "supported_profiles": [], "default_profiles": []}]

    def inventory(self, refresh=False):
        with self._lock:
            if not refresh and self._rows is not None and time.monotonic() - self._checked < CACHE_SECONDS:
                return deepcopy(self._rows)
            # Failure is visible. Never quietly substitute defaults or old cache.
            self._rows = None
            templates = self._list()
            with ThreadPoolExecutor(max_workers=4) as executor:
                groups = list(executor.map(self._template_rows, templates))
            rows = [row for group in groups for row in group]
            self._rows, self._checked = rows, time.monotonic()
            return deepcopy(rows)

    def resolve(self, architecture, profile, template_id, build_id):
        tid, bid = checked_id(template_id), checked_id(build_id)
        configured = self.provider.native_templates.get(architecture, {}) if profile == "harness" else {}
        pinned = (tid, bid) == (configured.get("template_id"), configured.get("build_id"))
        # List endpoints can omit a configured build. Detail and build reads below still
        # check the authenticated gateway, identity, ready state, image and resources.
        if not pinned and tid not in self._list():
            raise GrayError("gray_template_not_listed", 409)
        template = self._detail(tid)
        if not pinned and bid not in self._build_ids(template):
            raise GrayError("gray_build_not_listed", 409)
        definition = self._build(template, bid)
        if definition["architecture"] != architecture:
            raise GrayError("sandbox_architecture_mismatch", 409)
        if profile == "harness":
            if definition["harness_compatibility"] == "unsupported_resources":
                raise GrayError("sandbox_harness_resources_required", 409)
            definition["role"] = "ppt"
        return definition
