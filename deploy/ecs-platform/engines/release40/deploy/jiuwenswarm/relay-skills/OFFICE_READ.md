The Office fix uses the existing Sandbox filesystem API to fetch `.docx`, `.xlsx`
and `.pptx` bytes before parsing them in the external Agent. It also prevents the
Flash multi-file reader from using an Agent-local file's size for the Sandbox
document. LOCAL parsing, PDF's existing byte path, renderers, tool parameters,
legacy-format errors, token limits and the native 10 MiB Office limit remain.

Apply both pinned patch/JSON pairs with `apply_office.py --base-image PINNED_IMAGE`.
The installer checks the original revisions, all earlier patch SHA values, each
new before/after SHA and disjoint targets. It preserves the prior manifest at
`native-patches/image8-before-office-aries-patches.json` and appends the two new
entries. It does not change the upstream build receipt or dependency lock.

For an Office-enabled image, install and run `verify_office.py` as
`/opt/aries-template/verify-office.py`. Keep the historical
`/opt/aries-template/verify.py` unchanged: the process-observation receipt pins
that file's SHA. Runtime staging still checks every installed patch target.
The new checker also accepts the earlier patch lists for comparison.
Install `start-office.sh` as `/opt/aries-template/start.sh` only in the new image;
the existing E2B startup command then produces readiness through the new checker.
The historical startup script and checker remain unchanged in earlier images.
Run the checker with `/usr/local/bin/python3`: the presentation image's default
`python3` points to the native virtual environment, whereas the checker uses the
task Python's existing `pytest` installation.

`tests/test_remote_office_read.py` uses the existing real provider/worker fixture
in separate ECS Docker containers. It compares LOCAL and SANDBOX output, uses
conflicting Agent-local files, and checks the private read-state snapshot,
embedded-image hints, Flash multi-file reads, PDF, missing/corrupt/legacy files,
the 10 MiB rejection and token limits. These checks make no model or cloud calls;
new tasks still need their own real execution and private grading.
