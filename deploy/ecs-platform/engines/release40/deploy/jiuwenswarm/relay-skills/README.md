# Relay skills image9

This overlay replaces the earlier built-in skill directory with the user's
`relay-claw-main.zip` → `office-claw-skills/` bundle. It keeps the pinned Jiuwen
engine and dependency lock, adds the remote Office read fixes, and installs the
DOCX skill's locked Node dependencies. It does not change release38 Go sources.

## Source and adaptation

- Source archive SHA256:
  `ed6913c64835b8e93ba883458a8cc5433be65dbc95ce6017bb0918759cde93a6`.
- The reviewed bundle contains 269 top-level skills and 5,169 accepted files.
  Every accepted file is checked against its original archive member.
- Fifteen `SKILL.md` files need a YAML catalog prefix. The reviewed prefix is
  prepended; each original file remains an exact byte suffix. Existing names,
  descriptions and instruction bodies are preserved. The manifest records both
  source and installed hashes; the prefix JSON SHA is
  `017d850fc4f281298890c9225f099e8f75a77abdfe7dc54043e552389e1e402b`.
- `build.py` removes the previous built-in skill directory before copying the
  reviewed bundle. `verify.py` requires the native catalog's directory set to
  equal the new manifest exactly, checks all 269 instruction reads against their
  installed `SKILL.md`, and rejects missing, extra or substituted registrations.

The ECS build inputs are under
`/opt/aries-artifacts/workspace-cases-20261029/`: accepted sources and prefixes in
`relay-skills-review-1/`, DOCX dependencies in `deps-docx-1/`, build receipt and
Dockerfile in `image9-build-1/`. `build.py --help` lists the explicit source,
Office installer/checker/startup and DOCX dependency inputs. Use a fresh output
directory and tag for another build; existing candidate tags are not replaced.

## DOCX dependencies and native Office reads

DOCX dependencies were prepared with `npm ci --omit=dev --no-audit --no-fund`
using the original `docx-craft/package-lock.json`, SHA
`4f6e931825008c4562a8f8a797da90f2be1588363129b26ea11957ada20f0e33`.
The derived `node_modules` tree has its own 2,179-entry file/symlink manifest,
SHA `f1919508c2d0c599c0227868be8c09ff6258f709374f22b166ca301e097a682b`.
It is installed at `/opt/aries-skills/node/docx/node_modules`, with a declared
`docx-craft/node_modules` symlink. Original skill files remain separate from
these dependencies; the existing presentation `NODE_PATH` is retained.

The final image passed the same public report fixture without network access:
the installed skill generated a DOCX whose Chinese paragraphs and table were
read back exactly. The fixture also checks the complete installed dependency
manifest and resolves `docx`, `fast-diff`, `jszip`, `mammoth`, `node-html-parser`
and `sharp` from that tree.

[OFFICE_READ.md](OFFICE_READ.md) describes the two pinned native patches.
`read_file` now reads Sandbox DOCX/XLSX/PPTX bytes through the existing filesystem
API before parsing them. LOCAL output, PDF's existing byte route, image hints,
token limits and the native 10 MiB Office limit remain. Corrupt files retain the
native failure wrapper and the parser's actual diagnostic for byte input.

Office `write_file` and `edit_file` are **not covered by this fix**: their native
branches still call `_write_office_document_async(path, ...)` and
`_read_office_plain_text_async(path)` with Agent-local paths. They must not be
described as working on Sandbox Office files because remote reads now work.

The new image installs `start-office.sh` at `/opt/aries-template/start.sh` and
uses `/usr/local/bin/python3 -I /opt/aries-template/verify-office.py`. This selects
the task Python that contains the checker's existing `pytest` dependency. The
old SHA-pinned `/opt/aries-template/verify.py` remains unchanged.

## Validated image and evidence

Local ECS tag: `aries-jiuwenswarm:0.2.3-e2c9d519-image9-relayskills1`.

| Artifact | SHA256 |
| --- | --- |
| Image ID | `d69bf647d8123579bbe79d7cead2ce2c58c969ef8d12620e6b89921242f1776d` |
| Installed skills manifest | `4ddf57caffba989275456966ee93baa198ca30a65a829e00811154049d9e4557` |
| Installed native patch manifest | `3cda5b8ffb06bd9e70c3cbcdc21bd157d0ab13c76f889d869018dcb29cd15c67` |
| Installed startup script | `f8bf7f734210f3c785fcc9338525a7068cee1106511097b7c51dad1ce44eb2cc` |
| Installed Office checker | `228a774edf3a881dfcb69aaf717f9ede26dfbf9803526c5a2aae4383a6c6b05d` |
| Final validation receipt | `f8116904269f1cf62e19b2418bd7c6e29a75587d92b5b6d3bbd72a85f262f5df` |

The final receipt is
`/opt/aries-artifacts/workspace-cases-20261029/image9-validation-2/evidence.json`,
status `PASS_IMAGE9_NATIVE_SKILLS269_AND_INSTALLED_DOCX`. Native registration,
instruction reads and the DOCX fixture ran as UID 60000 with `--network=none`
and a read-only image. Evidence output was outside the temporary Agent workspace.
The Office integrity checker ran as root. All owned fixture containers were
removed. `image9-validation-1/` retains the first fixture failure: it expected
`content` instead of the native tool's `skill_content`; the image was unchanged.

These receipts prove image readiness for the checks above. They contain no
model calls, cloud template acceptance or real task completion. Registration
does not prove that every skill's external services, credentials or optional
dependencies are available. Image publication, cloud probes, real Tape recording
and independent private grading each require their separate evidence.

[OFFICECLI.md](OFFICECLI.md) records the separate image10 binary-only overlay and
its actual XLSX dependency validation. Image9 pins and evidence above remain unchanged.

## Huawei cloud acceptance

Image9 was published to
`swr.cn-southwest-2.myhuaweicloud.com/benchmark-zhoutao/aries-jiuwenswarm:0.2.3-e2c9d519-image9-relayskills1@sha256:d69bf647d8123579bbe79d7cead2ce2c58c969ef8d12620e6b89921242f1776d`.
The registry manifest was checked against the validated local image and the
temporary registry authentication was removed. The new Huawei template is
`a6010150-67ad-4892-a32d-36894b5ceb8c:2e84c726-6fbd-4919-8168-62a454259db8`;
its build and template readbacks both confirmed 4 CPU / 8192 MiB.

Under `/opt/aries-artifacts/workspace-cases-20261029/`, the final receipts are:

| Evidence | Result | SHA256 |
| --- | --- | --- |
| `image9-publication-1/evidence.json` | Registry publication PASS | `0427df28cccd66f782cca8b7ac7a9bfe1a327ce485ea70e7e28e5b0ca471d348` |
| `image9-huawei-probe-3/evidence.json` | Template and guest capabilities PASS | `6622153b4cea9516da38904e2ed9a9b26da398c882a5c9ea96dfcb3fcf84e703` |
| `image9-profiles-1/ready.json` | Four real profiles and driver plans ready | `88e89ce9ab9460509a8cd9a95812e75f03dee390e547371ec70d061f34e86a9d` |

The final short guest probe verified the unchanged native source outside the
replaced skills subtree, the exact native patch hashes, all 5,169 installed skill
files and 269 skill directories, the installed DOCX module, and the Office image
checker as UID 60000. The shared process-control probe placed a real detached
child in its cgroup, confirmed `populated=0` after Stop, and rejected a subsequent
execution after revocation. Its dedicated workspace and control directories were
removed. The Sandbox had a 300-second kill TTL, was explicitly deleted, and an
independent GET returned 404. The template remains available. Provider egress
enforcement is still unverified.

Two earlier probe failures are retained, not counted as Agent task failures.
`image9-huawei-template-1/` built the template successfully but its probe used an
absolute Node package-directory `require`, selecting an incompatible ESM entry;
the corrected probe uses the skill's package exports. `image9-huawei-probe-2/`
then exposed a missing dedicated probe workspace directory. The third probe
creates that directory before the unchanged shared control call. Both failed
attempts also completed explicit deletion and independent 404 checks. The image,
template, runtime and scoring rules were not rebuilt or weakened for these fixes.

`image9-profiles-1/profiles/{054,085,045,013}.json` bind that actual template and
image to dataset revision `708603d6508dc08425dc05bf701ffb1f009e1eb7` and release38.
They preserve the task TOML environments and budgets, record the 4u8g adaptation,
and inject private tests only after confirmed Agent stop/revoke. These preparation
receipts do not claim a real Agent task, independent score, or recorded Tape has
passed; those results belong to each separate recording run.

Image10 is now published with digest
`sha256:007230fdb1008aa7d8f0bf01c0c841789d820ab0be4313af56e6cfd8ece8f7a2`.
Its separate 4 CPU / 8192 MiB template is
`a5239b27-2851-4957-9e4b-4e18dab7ff4f:6ff48762-ed7d-4408-ac19-630d28b9a33d`.
`image10-huawei-probe-2/evidence.json` passed with SHA256
`5e119b5c3da012b98da9c452cff1f9ff2cb5cd717d899f622b7aa7c039911fd2`;
the owned Sandbox was deleted and independently returned 404. The probe verified
OfficeCLI 1.0.142 and its dependencies as UID 60000. OfficeCLI left a detached
process, which remained in the owned cgroup and was stopped with `populated=0`.
The first image10 probe had run this check before group preparation, triggering
the active-identity guard; that failed receipt is retained. Only probe ordering
changed, and the second probe reused the same image and template.

Only `image10-profiles-1/profiles/045.json` was generated for this overlay
(SHA256 `3839f4818810c7accddbabe0a208f12ec358d6ab2a6584227dcd8912910353d0`).
Its recording-driver plan passed. The image9 profiles for 054/085 remain unchanged;
image10 preparation still does not claim a real 045 Agent result or score.
