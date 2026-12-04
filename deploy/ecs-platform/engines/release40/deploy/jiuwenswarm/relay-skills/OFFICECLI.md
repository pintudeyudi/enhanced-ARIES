# OfficeCLI image10 overlay

Image10 adds the user's bundled OfficeCLI executable to the validated image9.
The only Dockerfile operation after `FROM` is a root-owned copy to
`/usr/local/bin/officecli`, mode `0555`. Skill text, native code, model settings,
entrypoint, working directory and environment are unchanged. No packages are
downloaded. The accepted source bundle is not modified.

| Pin | Value |
| --- | --- |
| Base image9 ID | `sha256:d69bf647d8123579bbe79d7cead2ce2c58c969ef8d12620e6b89921242f1776d` |
| Source | `accepted-skills/common_binary/linux/officecli-x64` |
| Binary SHA256 | `f78563abc13cf70dcd420644019d2f11dc36ea2957ac738613a6911d652b5541` |
| Actual `officecli --version` | `1.0.142` |
| Local image10 tag | `aries-jiuwenswarm:0.2.3-e2c9d519-image10-officecli1` |
| Image10 ID | `sha256:007230fdb1008aa7d8f0bf01c0c841789d820ab0be4313af56e6cfd8ece8f7a2` |
| Build receipt SHA256 | `29986c16425b1818fa04021fd055b386cd54c4f97f8dc1f88651821c338b3475` |
| Validation receipt SHA256 | `301756d7019c268393e531cbd1d4d0e83262999307ea64182cfc6b0d92183e06` |

`build_officecli.py` builds only on Linux ECS, requires the frozen image9 receipt
and binary hashes, refuses an existing output/tag, and checks that the result has
exactly the complete image9 layer prefix plus one new layer and an identical
runtime configuration. Use a fresh output and tag for another build.

The actual build is under
`/opt/aries-artifacts/workspace-cases-20261029/image10-build-1/`:
`build.json`, `validation.json`, `publication-ready.json`, the two-line
`context/Dockerfile`, build log and the small fixture outputs. Its recipe inputs
are `image9-build-1/build.json`, `image9-validation-2/evidence.json`, the accepted
binary above, and the public workbook from `officecli-validation-2/output/`.
`build_officecli.py --help` lists these explicit paths.

`verify_officecli.py` ran as UID 60000 with no network and a read-only image. It
verified the executable's hash, owner, mode and PATH resolution; ran `--version`,
`help xlsx`, and the original `xlsx-craft` environment check without installation;
then invoked the skill's workbook/range exports and typed-record converter.
Nine cells, two Chinese records, and numeric values were checked exactly. The
mounted source workbook remained unchanged. Python 3.12.15 and openpyxl 3.1.5
were already present in image9. The owned container was removed.

The original skills manifest, native patch manifest, startup/checker and DOCX
dependency receipt were also checked against image9. The 269-skill native
registration/read validation is inherited from that immutable base, not rerun.
The earlier `officecli-validation-1/` failure remains available: its fixture used
a `noexec` temporary mount for the original user-local installer. Correcting that
fixture mount produced the image9 dependency validation; the bundle was unchanged.

This evidence proves the installed dependency and public XLSX read path. It does
not claim case045 completion, cloud template acceptance, or a private score.
Publication and any future template/profile selection have separate gates.
The current 054/085 profiles and active recordings were not changed.
