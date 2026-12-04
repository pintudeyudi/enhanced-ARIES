import base64
from dataclasses import dataclass
import io
import http.client
import json
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request

from server import Adapter, Failure, GUEST_EXEC, Job, make_server


class Missing(Exception):
    pass


class FileMissing(Exception):
    pass


class Stream:
    def __init__(self, data): self.data = data
    def __enter__(self): return self
    def __exit__(self, *_): pass
    def __iter__(self): yield self.data


class Files:
    def __init__(self): self.data = {}
    def write(self, path, data, **options):
        assert options.get("user") == "root"
        self.data[path] = data
    def read(self, path, **options):
        assert options.get("user") == "root"
        if path not in self.data: raise FileMissing()
        return Stream(self.data[path])


class Native:
    pid = 17
    def __init__(self, frames): self.frames = frames; self.input = b""; self.closed = False
    def __iter__(self):
        data = "".join(json.dumps(f) + "\n" for f in self.frames)
        # SDK callbacks may split frames in the middle of a JSON token.
        for part in (data[:7], data[7:]): yield part, None, None
    def wait(self):
        class Result: exit_code = 0
        return Result()
    def send_stdin(self, data, **_): self.input += data
    def close_stdin(self, **_): self.closed = True
    def kill(self): return True


class Commands:
    def __init__(self): self.native = Native([{"stream": "stdout", "data_base64": "AP8="}, {"exit_code": 7, "guest_duration_ns": 123456}]); self.present = True
    def run(self, cmd, **kwargs): self.command, self.options = cmd, kwargs; return self.native
    def list(self, **_): return [self.native] if self.present else []
    def kill(self, pid, **_): self.present = False; return True


class FakeSandbox:
    sandbox_id = "cloud-private-id"
    traffic_access_token = "private-traffic-token"
    def __init__(self): self.files = Files(); self.commands = Commands()
    def get_host(self, port): return str(port) + "-example.e2b.app"
    def get_metrics(self, **_): return []


class SDK:
    def __init__(self): self.live = None; self.fail_create = False; self.fail_kill = False
    def create(self, **kwargs):
        self.options = kwargs
        if self.fail_create: raise TimeoutError("secret-value")
        self.live = FakeSandbox(); return self.live
    def kill(self, identity, **_):
        if self.fail_kill: raise TimeoutError("secret-value")
        self.live = None; return True
    def get_info(self, identity, **_):
        if self.live is None: raise Missing()
        return object()


class MultiSandboxSDK(SDK):
    def __init__(self):
        super().__init__()
        self.identities = set()
        self.lock = threading.Lock()

    def create(self, **kwargs):
        with self.lock:
            sandbox = super().create(**kwargs)
            sandbox.sandbox_id = kwargs["metadata"]["aries_adapter_handle"]
            self.identities.add(sandbox.sandbox_id)
            return sandbox

    def kill(self, identity, **_):
        with self.lock:
            if self.fail_kill: raise TimeoutError("secret-value")
            self.identities.discard(identity)

    def get_info(self, identity, **_):
        with self.lock:
            if identity not in self.identities: raise Missing()
            return object()


class Tests(unittest.TestCase):
    def setUp(self):
        self.sdk = SDK()
        self.adapter = Adapter(self.sdk, Missing, FileMissing, templates=["pinned"], max_sandboxes=1)
        self.body = {"sandbox": "attempt_0123456789", "template": "pinned"}

    def create(self): return self.adapter.create(self.body)

    def test_create_policy_live_quota_and_no_retry(self):
        self.create()
        self.assertEqual(self.sdk.options["network"], {"allow_public_traffic": False})
        self.assertEqual(self.sdk.options["lifecycle"]["on_timeout"], "kill")
        self.assertFalse(self.sdk.options["lifecycle"]["auto_resume"])
        self.assertFalse(self.sdk.options["allow_internet_access"])
        with self.assertRaisesRegex(Failure, "duplicate_create"): self.create()
        with self.assertRaisesRegex(Failure, "local_quota"): self.adapter.create({**self.body, "sandbox": "another_attempt"})
        self.assertTrue(self.adapter.kill(self.body)["absence_confirmed"])
        self.assertTrue(self.adapter.kill(self.body)["absence_confirmed"])

    def test_sequential_creates_have_no_cumulative_limit_and_survive_restart(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "adapter.state.json"
            retained = {}
            for first, last in ((0, 6), (6, 12)):
                adapter = Adapter(self.sdk, Missing, FileMissing, templates=["pinned"],
                                  max_sandboxes=1, state_file=path)
                try:
                    self.assertEqual(adapter.creates, first)
                    self.assertEqual(adapter.records, retained)
                    for index in range(first, last):
                        body = {**self.body, "sandbox": "sequential_attempt_" + str(index)}
                        self.assertEqual(adapter.create(body)["state"], "active")
                        self.assertEqual(adapter.creates, index + 1)
                        self.assertTrue(adapter.kill(body)["absence_confirmed"])
                        self.assertIsNone(self.sdk.live)
                    saved = json.loads(path.read_text())
                    self.assertEqual(saved["creates"], last)
                    self.assertEqual(len(saved["records"]), last)
                    self.assertTrue(all(row["state"] == "absent" for row in saved["records"].values()))
                    retained = saved["records"]
                    self.assertEqual(adapter.close(), [])
                finally:
                    adapter.close()
                    adapter.state_lock.close()

    def test_failed_create_stays_owned_and_unknown(self):
        self.sdk.fail_create = True
        with self.assertRaisesRegex(Failure, "allocation_unconfirmed"): self.create()
        with self.assertRaisesRegex(Failure, "allocation_unconfirmed"): self.adapter.kill(self.body)
        self.assertEqual(len(self.adapter.close()), 1)

    def test_kill_requires_control_plane_absence(self):
        self.create(); self.sdk.fail_kill = True
        with self.assertRaisesRegex(Failure, "absence_unconfirmed"): self.adapter.kill(self.body)
        self.assertIn(self.body["sandbox"], self.adapter.live)
        self.sdk.fail_kill = False
        self.assertTrue(self.adapter.kill(self.body)["absence_confirmed"])

    def test_unconfirmed_allocation_or_cleanup_blocks_new_spending(self):
        for failed_create in (True, False):
            with self.subTest(failed_create=failed_create):
                sdk = SDK()
                adapter = Adapter(sdk, Missing, FileMissing, templates=["pinned"], max_sandboxes=2)
                sdk.fail_create = failed_create
                if failed_create:
                    with self.assertRaisesRegex(Failure, "allocation_unconfirmed"):
                        adapter.create(self.body)
                else:
                    adapter.create(self.body)
                    sdk.fail_kill = True
                    with self.assertRaisesRegex(Failure, "absence_unconfirmed"):
                        adapter.kill(self.body)
                next_body = {**self.body, "sandbox": "next_attempt"}
                with self.assertRaisesRegex(Failure, "cleanup_required_before_create") as blocked:
                    adapter.create(next_body)
                self.assertEqual(blocked.exception.status, 409)
                self.assertEqual(adapter.creates, 1)
                self.assertNotIn(next_body["sandbox"], adapter.records)
                self.assertEqual(sdk.options["metadata"]["aries_adapter_handle"], self.body["sandbox"])
                if not failed_create:
                    sdk.fail_kill = False
                    adapter.kill(self.body)
                    self.assertEqual(adapter.create(next_body)["state"], "active")
                    self.assertEqual(adapter.creates, 2)

    def test_active_and_inflight_allocations_allow_configured_concurrency(self):
        entered, release = threading.Event(), threading.Event()
        sdk = SDK()
        create = sdk.create
        inflight = {**self.body, "sandbox": "inflight_attempt"}

        def delayed_create(**options):
            if options["metadata"]["aries_adapter_handle"] == inflight["sandbox"]:
                entered.set()
                if not release.wait(2):
                    raise TimeoutError("test did not release create")
            return create(**options)

        sdk.create = delayed_create
        adapter = Adapter(sdk, Missing, FileMissing, templates=["pinned"], max_sandboxes=3)
        self.assertEqual(adapter.create(self.body)["state"], "active")
        outcomes = []

        def allocate():
            try:
                outcomes.append(adapter.create(inflight)["state"])
            except Failure as error:
                outcomes.append(error.code)

        worker = threading.Thread(target=allocate)
        worker.start()
        try:
            self.assertTrue(entered.wait(2))
            self.assertEqual(adapter.create({**self.body, "sandbox": "third_attempt"})["state"], "active")
        finally:
            release.set()
            worker.join(2)
        self.assertFalse(worker.is_alive())
        self.assertEqual(outcomes, ["active"])
        self.assertEqual(adapter.creates, 3)

    def test_inflight_deletion_allows_spare_capacity_but_still_counts_toward_quota(self):
        for capacity in (1, 2):
            with self.subTest(capacity=capacity):
                sdk = MultiSandboxSDK()
                adapter = Adapter(sdk, Missing, FileMissing, templates=["pinned"], max_sandboxes=capacity)
                adapter.create(self.body)
                entered, release = threading.Event(), threading.Event()
                kill, outcomes = sdk.kill, []

                def delayed_kill(identity, **options):
                    entered.set()
                    if not release.wait(2): raise TimeoutError("test did not release deletion")
                    return kill(identity, **options)

                def remove():
                    try: outcomes.append(adapter.kill(self.body))
                    except Exception as error: outcomes.append(error)

                sdk.kill = delayed_kill
                worker = threading.Thread(target=remove)
                worker.start()
                try:
                    self.assertTrue(entered.wait(2))
                    self.assertEqual(adapter.records[self.body["sandbox"]]["state"], "stopping")
                    next_body = {**self.body, "sandbox": "parallel_attempt"}
                    if capacity == 1:
                        with self.assertRaisesRegex(Failure, "local_quota_exceeded"):
                            adapter.create(next_body)
                        self.assertEqual(adapter.creates, 1)
                    else:
                        self.assertEqual(adapter.create(next_body)["state"], "active")
                        self.assertEqual(adapter.creates, 2)
                finally:
                    release.set(); worker.join(2)
                self.assertFalse(worker.is_alive())
                self.assertEqual(outcomes, [{"absence_confirmed": True}])
                self.assertEqual(adapter.records[self.body["sandbox"]]["state"], "absent")
                self.assertEqual(adapter.create({**self.body, "sandbox": "later_attempt"})["state"], "active")

    def test_duplicate_deletion_failure_blocks_creates_through_retry(self):
        sdk = MultiSandboxSDK()
        adapter = Adapter(sdk, Missing, FileMissing, templates=["pinned"], max_sandboxes=3)
        adapter.create(self.body)
        entered = [threading.Event(), threading.Event()]
        release = [threading.Event(), threading.Event()]
        outcomes = [None, None]
        kill = sdk.kill

        def remove(index):
            threading.current_thread().deletion_index = index
            try: outcomes[index] = adapter.kill(self.body)
            except Exception as error: outcomes[index] = error

        def failed_kill(identity, **options):
            index = threading.current_thread().deletion_index
            entered[index].set()
            if not release[index].wait(2): raise TimeoutError("test did not release deletion")
            raise TimeoutError("delete remains unconfirmed")

        sdk.kill = failed_kill
        workers = [threading.Thread(target=remove, args=(index,)) for index in range(2)]
        for worker in workers: worker.start()
        try:
            self.assertTrue(all(event.wait(2) for event in entered))
            self.assertEqual(adapter.create({**self.body, "sandbox": "parallel_attempt"})["state"], "active")
            release[0].set(); workers[0].join(2)
            self.assertFalse(workers[0].is_alive())
            self.assertIsInstance(outcomes[0], Failure)
            self.assertEqual(outcomes[0].code, "absence_unconfirmed")
            with self.assertRaisesRegex(Failure, "cleanup_required_before_create"):
                adapter.create({**self.body, "sandbox": "later_attempt"})
        finally:
            for event in release: event.set()
            for worker in workers: worker.join(2)
        self.assertTrue(all(not worker.is_alive() for worker in workers))
        self.assertTrue(all(isinstance(error, Failure) and error.code == "absence_unconfirmed" for error in outcomes))
        with self.assertRaisesRegex(Failure, "cleanup_required_before_create"):
            adapter.create({**self.body, "sandbox": "later_attempt"})
        self.assertEqual(adapter.creates, 2)
        retry_entered, retry_release = threading.Event(), threading.Event()
        retry_outcomes = []

        def delayed_retry(identity, **options):
            retry_entered.set()
            if not retry_release.wait(2): raise TimeoutError("test did not release retry")
            return kill(identity, **options)

        def retry():
            try: retry_outcomes.append(adapter.kill(self.body))
            except Exception as error: retry_outcomes.append(error)

        sdk.kill = delayed_retry
        worker = threading.Thread(target=retry)
        worker.start()
        try:
            self.assertTrue(retry_entered.wait(2))
            with self.assertRaisesRegex(Failure, "cleanup_required_before_create"):
                adapter.create({**self.body, "sandbox": "later_attempt"})
        finally:
            retry_release.set(); worker.join(2)
        self.assertFalse(worker.is_alive())
        self.assertEqual(retry_outcomes, [{"absence_confirmed": True}])
        self.assertEqual(adapter.create({**self.body, "sandbox": "later_attempt"})["state"], "active")

    def test_deletion_permission_unwinds_on_persist_or_lookup_error(self):
        for phase in ("starting_persist", "absent_persist", "get_info"):
            with self.subTest(phase=phase):
                sdk = MultiSandboxSDK()
                adapter = Adapter(sdk, Missing, FileMissing, templates=["pinned"], max_sandboxes=2)
                adapter.create(self.body)

                def failed_persist():
                    state = adapter.records[self.body["sandbox"]]["state"]
                    if phase == "starting_persist" or state == "absent":
                        raise OSError("state storage unavailable")

                def failed_lookup(identity, **options):
                    raise TimeoutError("control plane unavailable")

                if phase == "get_info": sdk.get_info = failed_lookup
                else: adapter.persist = failed_persist
                with self.assertRaises((OSError, TimeoutError)): adapter.kill(self.body)
                self.assertEqual(adapter.records[self.body["sandbox"]]["state"], "stopping")
                with self.assertRaisesRegex(Failure, "cleanup_required_before_create"):
                    adapter.create({**self.body, "sandbox": "later_attempt"})
                self.assertEqual(adapter.creates, 1)

    def test_restart_does_not_restore_inflight_deletion_permission(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "adapter.state.json"
            sdk = MultiSandboxSDK()
            sdk.identities.add("known-cloud-id"); sdk.fail_kill = True
            path.write_text(json.dumps({"schema": 1, "creates": 1, "records": {
                self.body["sandbox"]: {"state": "stopping", "cloud_id": "known-cloud-id"}}}))
            with self.assertRaisesRegex(Failure, "recovery_absence_unconfirmed"):
                Adapter(sdk, Missing, FileMissing, templates=["pinned"], state_file=path)
            saved = json.loads(path.read_text())
            self.assertEqual(saved["records"][self.body["sandbox"]]["state"], "stopping")
            self.assertEqual(set(saved), {"schema", "creates", "records"})
            sdk.fail_kill = False
            adapter = Adapter(sdk, Missing, FileMissing, templates=["pinned"], state_file=path)
            try:
                self.assertEqual(adapter.records[self.body["sandbox"]]["state"], "absent")
                self.assertEqual(adapter.creates, 1)
                self.assertEqual(adapter.create({**self.body, "sandbox": "later_attempt"})["state"], "active")
            finally:
                adapter.close(); adapter.state_lock.close()

    def test_binary_frames_exit_and_managed_process_not_descendants(self):
        self.create()
        process = {**self.body, "process": "process1", "argv": ["printf", "a ' $HOME"], "cwd": "/tmp", "env": {"X": "x"}}
        self.adapter.start(process)
        response = self.adapter.dispatch("events", process)
        while not response["done"]: response = self.adapter.dispatch("events", process)
        self.assertEqual(base64.b64decode(response["events"][0]["data_base64"]), b"\0\xff")
        self.assertEqual(response["events"][-1]["exit_code"], 7)
        self.assertEqual(response["events"][-1]["guest_duration_ns"], 123456)
        self.assertTrue(self.sdk.live.commands.options["stdin"])
        killed = self.adapter.dispatch("kill_process", process)
        self.assertTrue(killed["managed_process_absent"])
        self.assertIsNone(killed["descendants_absent"])

    def test_wrapper_starts_without_default_home_and_preserves_task_cwd(self):
        self.create()
        self.addCleanup(self.adapter.close)
        commands = self.sdk.live.commands
        run = commands.run

        def missing_default_home(command, **options):
            if options.get("cwd") is None:
                raise FileNotFoundError("default /home/user does not exist")
            return run(command, **options)

        commands.run = missing_default_home
        spec = {"argv": ["printf", "literal ' $HOME"],
                "cwd": "/workspace/task with spaces", "env": {"X": "literal"}}
        process = {**self.body, "process": "no_default_home", **spec}
        self.adapter.start(process)
        job = self.adapter.jobs[self.body["sandbox"]][process["process"]]
        with job.condition:
            self.assertTrue(job.condition.wait_for(lambda: job.done, timeout=2))
        self.assertEqual(commands.options["cwd"], "/")
        wrapper = shlex.split(commands.command)
        self.assertEqual(wrapper[:-1], ["python3", "-u", "-c", GUEST_EXEC])
        self.assertEqual(json.loads(base64.b64decode(wrapper[-1])), spec)
        self.assertEqual(job.events[-1]["exit_code"], 7)

    def test_output_limit_terminal_is_failure(self):
        self.create()
        process = {**self.body, "process": "process1", "argv": ["true"], "cwd": "/tmp", "output_limit_bytes": 1}
        self.adapter.start(process)
        job = self.adapter.jobs[self.body["sandbox"]]["process1"]
        with job.condition: job.condition.wait_for(lambda: job.done, timeout=2)
        self.assertEqual(job.events[-1]["error_code"], "output_limit_exceeded")
        self.assertFalse(job.events[-1]["termination_confirmed"])

    def test_guest_duration_is_required_nonnegative_integer_and_not_output(self):
        for duration in (None, -1, True, 1.5, 1 << 63):
            frame = {"exit_code": 0, "guest_duration_ns": duration}
            with self.subTest(duration=duration):
                job = Job(Native([frame]), 1024)
                self.adapter.drain(job)
                self.assertTrue(job.done)
                self.assertEqual(job.events[-1]["error_code"], "invalid_guest_frame")
                self.assertNotIn("guest_duration_ns", job.events[-1])
        for frames in ([{"exit_code": 0}],
                       [{"exit_code": 0, "guest_duration_ns": 0, "command": "secret"}],
                       [{"exit_code": 0, "guest_duration_ns": 0}, {"exit_code": 0, "guest_duration_ns": 0}]):
            job = Job(Native(frames), 1024)
            self.adapter.drain(job)
            self.assertIn("error_code", job.events[-1])

    def test_guest_boundary_values_are_strict_and_nonnegative(self):
        for value in (-1, True, 1.5, 1 << 63):
            with self.subTest(value=value):
                job = Job(Native([{"exit_code": 0, "guest_duration_ns": 1, "pipe_eof_ns": value}]), 1024)
                self.adapter.drain(job)
                self.assertEqual(job.events[-1]["error_code"], "invalid_guest_frame")

    def test_sdk_measurement_reports_real_boundary_without_payload(self):
        self.adapter.sdk_version = "installed-test-version"
        self.adapter.measurements.calls = []
        created = self.create()
        self.assertEqual(created["sdk_version"], "installed-test-version")
        self.assertIsNone(created["region"])
        self.assertIsNone(created["resources"])
        self.assertEqual(created["cold_warm"], "unknown")
        self.adapter.dispatch("upload", {**self.body, "path": "/secret-path", "data_base64": "AP8="})
        downloaded = self.adapter.dispatch("download", {**self.body, "path": "/secret-path"})
        self.assertEqual(downloaded["bytes"], 2)
        with self.assertRaisesRegex(Failure, "file_not_found"):
            self.adapter.dispatch("download", {**self.body, "path": "/missing"})
        calls = self.adapter.measurements.calls
        self.assertEqual([c["operation"] for c in calls], ["sandbox.create", "files.write", "files.read", "files.read"])
        self.assertEqual(calls[-1]["status"], "failed")
        self.assertTrue(all(type(c["duration_ns"]) is int and c["duration_ns"] >= 0 for c in calls))
        self.assertNotIn("secret", json.dumps(calls))
        self.assertNotIn("cloud-private-id", json.dumps(calls))

    def test_files_enforce_bound_and_missing(self):
        self.create()
        self.adapter.dispatch("upload", {**self.body, "path": "/tmp/x", "data_base64": "AP8="})
        result = self.adapter.dispatch("download", {**self.body, "path": "/tmp/x"})
        self.assertEqual(result["data_base64"], "AP8=")
        with self.assertRaisesRegex(Failure, "file_too_large"): self.adapter.dispatch("download", {**self.body, "path": "/tmp/x", "max_bytes": 1})
        with self.assertRaisesRegex(Failure, "file_not_found"): self.adapter.dispatch("download", {**self.body, "path": "/tmp/missing"})

    def test_guest_is_private_and_metrics_missing_not_zero(self):
        self.create()
        self.assertIn("e2b-traffic-access-token", self.adapter.dispatch("guest", {**self.body, "port": 18789})["headers"])
        metrics = self.adapter.dispatch("metrics", self.body)
        self.assertEqual(metrics["metrics"], [])
        self.assertIn("network_io", metrics["unsupported"])

    def test_durable_recovery_and_unknown_block(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "adapter.state.json"
            self.adapter.state_file = path
            self.create()
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            fresh = Adapter(self.sdk, Missing, FileMissing, templates=["pinned"], state_file=path)
            self.assertEqual(fresh.records[self.body["sandbox"]]["state"], "absent")
            fresh.state_lock.close()
            saved = json.loads(path.read_text()); saved["records"]["pending"] = {"state": "allocating"}; path.write_text(json.dumps(saved))
            with self.assertRaisesRegex(Failure, "manual_reconciliation"): Adapter(self.sdk, Missing, FileMissing, templates=["pinned"], state_file=path)

    def test_recovery_cleans_later_ids_even_when_an_earlier_record_is_unresolved(self):
        for unknown in (True, False):
            with self.subTest(unknown=unknown), tempfile.TemporaryDirectory() as directory:
                remaining = {"blocked", "removable"}
                deleted = []

                class RecoverySDK:
                    def kill(self, identity, **_):
                        deleted.append(identity)
                        if identity == "blocked":
                            raise TimeoutError("private failure")
                        remaining.discard(identity)

                    def get_info(self, identity, **_):
                        if identity not in remaining:
                            raise Missing()
                        return object()

                path = Path(directory) / "adapter.state.json"
                first = {"state": "allocation_unconfirmed"} if unknown else {"state": "active", "cloud_id": "blocked"}
                path.write_text(json.dumps({"schema": 1, "creates": 2, "records": {
                    "first": first, "later": {"state": "active", "cloud_id": "removable"}}}))
                code = "manual_reconciliation" if unknown else "recovery_absence_unconfirmed"
                with self.assertRaisesRegex(Failure, code):
                    Adapter(RecoverySDK(), Missing, FileMissing, templates=["pinned"], state_file=path)
                saved = json.loads(path.read_text())
                self.assertEqual(saved["creates"], 2)
                self.assertEqual(saved["records"]["later"]["state"], "absent")
                self.assertNotEqual(saved["records"]["first"]["state"], "absent")
                self.assertIn("removable", deleted)

    def test_create_finishing_after_close_is_deleted_or_stays_owned(self):
        for fail_kill in (False, True):
            with self.subTest(fail_kill=fail_kill):
                entered, release = threading.Event(), threading.Event()
                sdk = SDK()
                sdk.fail_kill = fail_kill
                create = sdk.create

                def delayed_create(**options):
                    entered.set()
                    if not release.wait(2):
                        raise TimeoutError("test did not release create")
                    return create(**options)

                sdk.create = delayed_create
                adapter = Adapter(sdk, Missing, FileMissing, templates=["pinned"])
                failures = []

                def allocate():
                    try:
                        adapter.create(self.body)
                    except Failure as error:
                        failures.append(error.code)

                worker = threading.Thread(target=allocate)
                worker.start()
                try:
                    self.assertTrue(entered.wait(2))
                    self.assertEqual(adapter.close(), [self.body["sandbox"]])
                finally:
                    release.set()
                    worker.join(2)
                self.assertFalse(worker.is_alive())
                self.assertEqual(adapter.creates, 1)
                state = adapter.records[self.body["sandbox"]]["state"]
                if fail_kill:
                    self.assertEqual(failures, ["absence_unconfirmed"])
                    self.assertEqual(state, "stopping")
                    self.assertIsNotNone(sdk.live)
                    sdk.fail_kill = False
                    self.assertEqual(adapter.close(), [])
                else:
                    self.assertEqual(failures, ["adapter_stopping"])
                    self.assertEqual(state, "absent")
                    self.assertIsNone(sdk.live)

    def test_http_auth_and_redacted_failure(self):
        server = make_server(self.adapter, "t" * 32, ("127.0.0.1", 0))
        worker = threading.Thread(target=server.serve_forever); worker.start()
        try:
            connection = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=2)
            connection.request("POST", "/v1/create", json.dumps(self.body))
            response = connection.getresponse()
            self.assertEqual(response.status, 401)
            response.read(); connection.close()
            self.sdk.fail_create = True
            connection = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=2)
            connection.request("POST", "/v1/create", json.dumps(self.body), {"Authorization": "Bearer " + "t" * 32})
            response = connection.getresponse()
            self.assertEqual(response.status, 502)
            content = response.read()
            self.assertNotIn(b"secret-value", content)
            measured = json.loads(content)["sdk_calls"]
            self.assertEqual(measured[0]["operation"], "sandbox.create")
            self.assertEqual(measured[0]["status"], "failed")
            connection.close()
        finally:
            server.shutdown(); worker.join(); server.server_close()

    def test_real_local_guest_wrapper_binary_argv_stdin_and_exit(self):
        argv = [sys.executable, "-c", "import sys;sys.stdout.buffer.write(sys.stdin.buffer.read()+sys.argv[1].encode());sys.stderr.buffer.write(b'\\x00\\xff');sys.exit(9)", "' $HOME `id`"]
        spec = base64.b64encode(json.dumps({"argv": argv, "cwd": "/tmp", "env": {}}).encode()).decode()
        run = subprocess.run([sys.executable, "-c", GUEST_EXEC, spec], input=bytes(range(256)), capture_output=True, timeout=5)
        self.assertEqual(run.returncode, 0, run.stderr)
        frames = [json.loads(line) for line in run.stdout.splitlines()]
        output = b"".join(base64.b64decode(f["data_base64"]) for f in frames if f.get("stream") == "stdout")
        self.assertEqual(output, bytes(range(256)) + argv[-1].encode())
        self.assertEqual(frames[-1]["exit_code"], 9)
        self.assertGreaterEqual(frames[-1]["guest_duration_ns"], 0)
        self.assertGreaterEqual(frames[-1]["popen_return_ns"], 0)
        self.assertGreaterEqual(frames[-1]["first_output_ns"], frames[-1]["popen_return_ns"])
        self.assertGreaterEqual(frames[-1]["child_exit_observed_ns"], 0)
        self.assertGreaterEqual(frames[-1]["pipe_eof_ns"], frames[-1]["first_output_ns"])

    def test_guest_wall_time_includes_descendant_pipe_drain(self):
        # The direct child exits immediately; its descendant retains stdout.
        program = "import os,time; pid=os.fork(); time.sleep(.1) if pid == 0 else None; os._exit(0)"
        spec = base64.b64encode(json.dumps({"argv": [sys.executable, "-c", program], "cwd": "/tmp", "env": {}}).encode()).decode()
        run = subprocess.run([sys.executable, "-c", GUEST_EXEC, spec], capture_output=True, timeout=5)
        self.assertEqual(run.returncode, 0, run.stderr)
        terminal = json.loads(run.stdout.splitlines()[-1])
        self.assertEqual(terminal["exit_code"], 0)
        self.assertGreaterEqual(terminal["guest_duration_ns"], 80_000_000)
        self.assertLess(terminal["child_exit_observed_ns"], terminal["pipe_eof_ns"])
        self.assertLessEqual(terminal["pipe_eof_ns"], terminal["guest_duration_ns"])

    def test_guest_boundaries_mark_no_output_without_inventing_first_byte(self):
        spec = base64.b64encode(json.dumps({"argv": ["true"], "cwd": "/tmp", "env": {}}).encode()).decode()
        run = subprocess.run([sys.executable, "-c", GUEST_EXEC, spec], capture_output=True, timeout=5)
        self.assertEqual(run.returncode, 0, run.stderr)
        terminal = json.loads(run.stdout.splitlines()[-1])
        self.assertIsNone(terminal["first_output_ns"])
        self.assertGreaterEqual(terminal["child_exit_observed_ns"], terminal["popen_return_ns"])

    def test_guest_signal_exit_is_reported_without_rewriting_status(self):
        program = "import os,signal; os.kill(os.getpid(), signal.SIGTERM)"
        spec = base64.b64encode(json.dumps({"argv": [sys.executable, "-c", program], "cwd": "/tmp", "env": {}}).encode()).decode()
        run = subprocess.run([sys.executable, "-c", GUEST_EXEC, spec], capture_output=True, timeout=5)
        self.assertEqual(run.returncode, 0, run.stderr)
        terminal = json.loads(run.stdout.splitlines()[-1])
        self.assertEqual(terminal["exit_code"], -15)
        self.assertGreaterEqual(terminal["guest_duration_ns"], terminal["child_exit_observed_ns"])


if __name__ == "__main__": unittest.main()
