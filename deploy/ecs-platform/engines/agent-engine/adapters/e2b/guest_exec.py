"""Binary-safe argv execution inside the sandbox; stdout is a framed control stream."""
import base64
import json
import os
import selectors
import subprocess
import sys
import threading
import time


def main():
    spec = json.loads(base64.b64decode(sys.argv[1], validate=True))
    # stdin is inherited from envd, including an explicit EOF from close_stdin.
    started = time.monotonic_ns()
    child = subprocess.Popen(spec["argv"], cwd=spec.get("cwd") or None,
                             env={**os.environ, **spec.get("env", {})},
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    # Reap the direct child exactly once, independently of pipe draining.  A
    # descendant may retain either pipe after the direct child exits; observing
    # that exit separately keeps the two boundaries explicit without changing
    # argv, signals, stdio or the command's exit status.
    child_exit = {"code": None, "observed_ns": None}
    child_waited = threading.Event()

    def reap_child():
        child_exit["code"] = child.wait()
        child_exit["observed_ns"] = time.monotonic_ns() - started
        child_waited.set()

    threading.Thread(target=reap_child, name="aries-guest-reaper", daemon=False).start()
    popen_return_ns = time.monotonic_ns() - started
    first_output_ns = None
    selector = selectors.DefaultSelector()
    selector.register(child.stdout, selectors.EVENT_READ, "stdout")
    selector.register(child.stderr, selectors.EVENT_READ, "stderr")
    while selector.get_map():
        for key, _ in selector.select():
            chunk = os.read(key.fileobj.fileno(), 16384)
            if not chunk:
                selector.unregister(key.fileobj)
                key.fileobj.close()
                continue
            if first_output_ns is None:
                first_output_ns = time.monotonic_ns() - started
            print(json.dumps({"stream": key.data, "data_base64": base64.b64encode(chunk).decode()}), flush=True)
    pipe_eof_ns = time.monotonic_ns() - started
    child_waited.wait()
    exit_code = child_exit["code"]
    # Wall time includes pipe draining, including descendants retaining a pipe.
    duration = time.monotonic_ns() - started
    print(json.dumps({"exit_code": exit_code, "guest_duration_ns": duration,
                      "popen_return_ns": popen_return_ns,
                      "first_output_ns": first_output_ns,
                      "child_exit_observed_ns": child_exit["observed_ns"],
                      "pipe_eof_ns": pipe_eof_ns}), flush=True)


if __name__ == "__main__":
    main()
