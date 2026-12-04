"""ECS-only skill overlay: keep the pinned engine, replace its builtin skills.

Input is a reviewed extraction, not the entire relay-claw application. The source
archive is retained, and each included file must match its archive member exactly.
"""
import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import zipfile

BASE = "swr.cn-southwest-2.myhuaweicloud.com/benchmark-zhoutao/aries-jiuwenswarm:0.2.3-e2c9d519-image8-presentation1@sha256:c6eca9c7caeb67f544148df444b5bfb0e1f2be2250090e530d0e619ec83a33dd"
ARCHIVE_SHA = "ed6913c64835b8e93ba883458a8cc5433be65dbc95ce6017bb0918759cde93a6"
PREFIX = "relay-claw-main/office-claw-skills/"
DESTINATION = "/opt/jiuwenswarm/jiuwenswarm/resources/agent/workspace/skills"


def sha(path):
    with Path(path).open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def member_name(entry):
    if not entry.flag_bits & 0x800:
        try:
            return entry.filename.encode("cp437").decode("utf-8")
        except (UnicodeEncodeError, UnicodeDecodeError):
            pass
    return entry.filename


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--archive", type=Path, default=Path("/tmp/relay-claw-main.zip"))
    parser.add_argument("--skills", type=Path, required=True)
    parser.add_argument("--metadata-prefixes", type=Path, required=True)
    parser.add_argument("--office-patches", type=Path, required=True)
    parser.add_argument("--office-installer", type=Path, required=True)
    parser.add_argument("--office-verifier", type=Path, required=True)
    parser.add_argument("--office-start", type=Path, required=True)
    parser.add_argument("--docx-dependencies", type=Path, required=True)
    parser.add_argument("--docx-receipt", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--tag", default="aries-jiuwenswarm:0.2.3-e2c9d519-image9-relayskills1")
    args = parser.parse_args()
    assert sys.platform.startswith("linux") and os.geteuid() == 0, "authorized Linux ECS required"
    assert sha(args.archive) == ARCHIVE_SHA, "source archive differs"
    os.umask(0o077)
    args.output.mkdir(parents=True, exist_ok=False)
    record = {"status": "RUNNING", "started_at": datetime.now(timezone.utc).isoformat(),
              "base_image": BASE, "archive_sha256": ARCHIVE_SHA,
              "skill_destination": DESTINATION, "model_calls": 0,
              "cloud_templates_created": 0, "upstream_engine_revision_changed": False,
              "scope": "relay skills and remote Office reader corrections; model execution and cloud acceptance separate"}

    def save():
        (args.output / "build.json").write_text(json.dumps(record, indent=2, ensure_ascii=False) + "\n")

    def run(argv, name, timeout=300):
        with (args.output / (name + ".log")).open("wb") as stream:
            subprocess.run(argv, check=True, stdout=stream, stderr=subprocess.STDOUT, timeout=timeout)

    try:
        exists = subprocess.run(["docker", "image", "inspect", args.tag], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        assert exists.returncode != 0, "candidate tag already exists"
        context = args.output / "context"
        context.mkdir()
        skills = context / "skills"
        skills.mkdir()
        files, source_files = {}, {}
        additions = json.loads(args.metadata_prefixes.read_text())
        with zipfile.ZipFile(args.archive) as archive:
            entries = [entry for entry in archive.infolist()
                       if member_name(entry).startswith(PREFIX) and not entry.is_dir()]
            available = {member_name(entry)[len(PREFIX):]: entry for entry in entries}
            assert len(available) == len(entries), "normalized archive paths collide"
            for source in sorted(args.skills.rglob("*")):
                assert not source.is_symlink(), "skill symlink not supported"
                if source.is_dir():
                    continue
                relative = source.relative_to(args.skills).as_posix()
                assert source.is_file() and relative in available
                digest = sha(source)
                assert digest == hashlib.sha256(archive.read(available[relative])).hexdigest(), "skill changed after extraction"
                source_files[relative] = digest
                target = skills / relative
                target.parent.mkdir(parents=True, exist_ok=True)
                if relative in additions:
                    addition = additions[relative]
                    assert relative.endswith("/SKILL.md") and addition["source_sha256"] == digest
                    prefix = addition["prefix_utf8"].encode("utf-8")
                    assert prefix.startswith(b"---\n") and prefix.endswith(b"---\n\n")
                    target.write_bytes(prefix + source.read_bytes())
                else:
                    shutil.copyfile(source, target)
                files[relative] = sha(target)
                target.chmod(0o755 if source.stat().st_mode & 0o111 else 0o644)
            excluded = sorted(set(available) - set(files))
        assert set(additions) <= set(files), "unknown skill metadata addition"
        top = sorted(path.parent.name for path in skills.glob("*/SKILL.md"))
        assert len(top) == 269, "expected all 269 top-level skills"
        manifest = {"schema_version": 1, "source_archive_sha256": ARCHIVE_SHA,
                    "source_prefix": PREFIX, "top_level_skills": top,
                    "files": files, "source_files": source_files, "metadata_additions": additions,
                    "excluded_files": excluded,
                    "scope": "registration does not imply every external service or credential is available"}
        manifest_path = context / "relay-skills-manifest.json"
        manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n")
        patches = context / "office-patches"
        patches.mkdir()
        patch_files = {}
        for name in ("agent-core-remote-office-read", "jiuwenswarm-remote-office-read"):
            for suffix in (".json", ".patch"):
                origin = args.office_patches / (name + suffix)
                shutil.copyfile(origin, patches / origin.name)
                patch_files[origin.name] = sha(origin)
        for origin, name in ((args.office_installer, "apply_office.py"),
                             (args.office_verifier, "verify_office.py"),
                             (args.office_start, "start-office.sh")):
            shutil.copyfile(origin, context / name)
            patch_files[name] = sha(origin)
        # Dependencies are derived build artifacts, separate from the original skills.
        dependency_receipt = json.loads(args.docx_receipt.read_text())
        assert dependency_receipt["status"] == "PASS_DOCX_DEPENDENCY_LAYER"
        assert dependency_receipt["fixture"]["status"] == "PASS_NETWORK_NONE_DOCX_REPORT"
        assert dependency_receipt["source_package_lock_sha256"] == source_files["docx-craft/package-lock.json"]
        dependency_manifest = Path(dependency_receipt["node_modules_manifest_path"])
        assert sha(dependency_manifest) == dependency_receipt["node_modules_manifest_sha256"]
        assert args.docx_dependencies.is_dir()
        dependencies = context / "docx-node_modules"
        shutil.copytree(args.docx_dependencies, dependencies, symlinks=True)
        expected_dependencies = json.loads(dependency_manifest.read_text())["files"]
        actual_dependencies = {p.relative_to(dependencies).as_posix() for p in dependencies.rglob("*")
                               if p.is_symlink() or p.is_file()}
        assert actual_dependencies == {item["path"] for item in expected_dependencies}
        for item in expected_dependencies:
            target = dependencies / item["path"]
            if item["type"] == "symlink":
                assert target.is_symlink() and str(target.readlink()) == item["target"]
                assert target.resolve(strict=True).is_relative_to(dependencies)
            else:
                assert not target.is_symlink() and sha(target) == item["sha256"]
        shutil.copyfile(args.docx_receipt, context / "docx-dependencies.json")
        shutil.copyfile(dependency_manifest, context / "docx-node_modules-manifest.json")
        manifest["dependency_links"] = {
            "docx-craft/node_modules": "/opt/aries-skills/node/docx/node_modules"}
        manifest["dependency_receipt_sha256"] = sha(args.docx_receipt)
        manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n")
        (context / "Dockerfile").write_text(
            "FROM " + BASE + "\nUSER root\n"
            "RUN rm -rf " + DESTINATION + " && mkdir -p " + DESTINATION + " /opt/aries-skills\n"
            "COPY --chown=0:0 skills/ " + DESTINATION + "/\n"
            "COPY --chown=0:0 relay-skills-manifest.json /opt/aries-skills/relay-skills-manifest.json\n"
            "COPY --chown=0:0 office-patches/ /opt/aries-template/native-patches/\n"
            "COPY --chown=0:0 apply_office.py /opt/aries-template/apply_office.py\n"
            "COPY --chown=0:0 verify_office.py /opt/aries-template/verify-office.py\n"
            "COPY --chown=0:0 start-office.sh /opt/aries-template/start.sh\n"
            "COPY --chown=0:0 docx-node_modules/ /opt/aries-skills/node/docx/node_modules/\n"
            "COPY --chown=0:0 docx-dependencies.json /opt/aries-skills/docx-dependencies.json\n"
            "COPY --chown=0:0 docx-node_modules-manifest.json /opt/aries-skills/docx-node_modules-manifest.json\n"
            "RUN ln -s /opt/aries-skills/node/docx/node_modules " + DESTINATION + "/docx-craft/node_modules\n"
            "RUN chmod -R a+rX,go-w " + DESTINATION + " /opt/aries-skills /opt/aries-template\n"
            "RUN chmod 0555 /opt/aries-template/start.sh\n"
            "RUN /usr/local/bin/python3 -I /opt/aries-template/apply_office.py --base-image " + BASE + "\n"
            "RUN /usr/local/bin/python3 -I /opt/aries-template/verify-office.py > /opt/aries-skills/native-office-validation.json\n")
        record.update(included_files=len(files), excluded_files=excluded, skill_count=len(top),
                      skills_manifest_sha256=sha(manifest_path), recipe_sha256=sha(context / "Dockerfile"),
                      office_patch_recipe_sha256=patch_files,
                      docx_dependency_receipt_sha256=sha(args.docx_receipt))
        save()
        run(["docker", "buildx", "build", "--load", "--pull=false", "--network=none", "--progress=plain", "-t", args.tag, str(context)], "build", timeout=900)
        image = json.loads(subprocess.check_output(["docker", "image", "inspect", args.tag]))[0]
        record.update(status="PASS_SKILL_IMAGE_BUILD_ONLY", image_tag=args.tag, image_id=image["Id"],
                      image_size_bytes=image["Size"], native_loader_validation="UNRUN")
    except BaseException as exc:
        record.update(status="FAIL", error_class=type(exc).__name__)
        raise
    finally:
        record["finished_at"] = datetime.now(timezone.utc).isoformat()
        save()
    print(json.dumps({key: record[key] for key in ("status", "image_id", "skill_count", "included_files")}))


if __name__ == "__main__":
    main()
