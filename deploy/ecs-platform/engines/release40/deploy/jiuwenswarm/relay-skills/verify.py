"""Validate the actual native skill catalog and reads; do not execute skill scripts."""
import argparse
import asyncio
import hashlib
import json
import os
from pathlib import Path


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    assert os.getuid() == 60000
    args.output.mkdir(parents=True, exist_ok=True)
    workspace = Path('/tmp/relay-skills-native')
    workspace.mkdir()
    home = workspace / "home"
    home.mkdir()
    manifest_path = Path("/opt/aries-skills/relay-skills-manifest.json")
    manifest = json.loads(manifest_path.read_text())
    skills = Path("/opt/jiuwenswarm/jiuwenswarm/resources/agent/workspace/skills")
    record = {"status": "FAIL", "model_calls": 0, "skill_script_executions": 0,
              "source_archive_sha256": manifest["source_archive_sha256"],
              "manifest_sha256": hashlib.sha256(manifest_path.read_bytes()).hexdigest(),
              "scope": "all native registrations and instruction reads; dependency readiness is separate"}
    try:
        actual = {p.relative_to(skills).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
                  for p in skills.rglob("*") if p.is_file()}
        assert actual == manifest["files"], "installed skills differ from reviewed bundle"
        for item in [skills, *skills.rglob("*")]:
            info = item.lstat()
            assert info.st_uid == info.st_gid == 0
            if item.is_symlink():
                relative = item.relative_to(skills).as_posix()
                assert str(item.readlink()) == manifest["dependency_links"][relative]
                target = item.resolve(strict=True).stat()
                assert target.st_uid == target.st_gid == 0 and not target.st_mode & 0o022
            else:
                assert not info.st_mode & 0o022
        receipt = Path("/opt/aries-skills/docx-dependencies.json")
        assert hashlib.sha256(receipt.read_bytes()).hexdigest() == manifest["dependency_receipt_sha256"]
        os.environ.update(HOME=str(home), JIUWENSWARM_DATA_DIR=str(home / "data"),
                          JIUWENSWARM_CONFIG_DIR=str(home / "data/config"),
                          JIUWENSWARM_SHARED_SKILLS_DIRS=str(skills))
        os.chdir(workspace)
        from jiuwenswarm.common.utils import prepare_workspace, get_agent_workspace_dir
        from jiuwenswarm.common.config import get_config
        from jiuwenswarm.server.runtime.agent_adapter.interface_flash import JiuwenSwarmFlashAdapter
        from jiuwenswarm.server.runtime.skill.skill_manager import SkillManager
        from openjiuwen.core.foundation.llm.model import init_model
        from openjiuwen.core.single_agent.schema.agent_card import AgentCard
        from openjiuwen.core.sys_operation import LocalWorkConfig, OperationMode, SysOperationCard
        from openjiuwen.core.runner.runner import Runner
        from openjiuwen.harness.factory import create_deep_agent
        prepare_workspace(overwrite=False)

        async def verify():
            adapter = JiuwenSwarmFlashAdapter()
            adapter._skill_manager = SkillManager()
            rail = adapter._build_skill_rail(get_config().get("react", {}), include_tools=False)
            assert rail is not None
            await rail.reload_skills()
            catalog = {skill.name: str(skill.directory) for skill in rail.skills_meta}
            record["catalog"] = catalog
            expected = {str(skills / name) for name in manifest["top_level_skills"]}
            record["missing_directories"] = sorted(expected - set(catalog.values()))
            record["extra_directories"] = sorted(set(catalog.values()) - expected)
            assert len(catalog) == len(rail.skills_meta) == 269
            assert set(catalog.values()) == expected, "native loader omitted or substituted skills"
            card = SysOperationCard(id="relay_skills_fixture", mode=OperationMode.LOCAL,
                                    work_config=LocalWorkConfig(work_dir=str(workspace)))
            Runner.resource_mgr.add_sys_operation(card)
            model = init_model(provider="OpenAI", model_name="never-called", api_key="not-a-key", api_base="http://127.0.0.1:1/v1")
            agent = create_deep_agent(model=model, card=AgentCard(name="relay_skills_fixture"),
                workspace=get_agent_workspace_dir(), sys_operation=Runner.resource_mgr.get_sys_operation(card.id),
                enable_task_loop=False, enable_security_rail=False, enable_llm_retry_rail=False)
            await agent.register_rail(rail)
            try:
                tool_card = next(c for c in agent.ability_manager.list() if c.name == "skill_tool")
                tool = Runner.resource_mgr.get_tool(tool_card.id)
                reads = []
                for name in sorted(catalog):
                    result = await tool.invoke({"skill_name": name})
                    assert result.success and result.data.get("skill_content"), "skill instruction read failed: " + name
                    assert result.data['skill_directory'] == catalog[name]
                    content = result.data['skill_content']
                    assert content == (Path(catalog[name]) / 'SKILL.md').read_text(encoding='utf-8')
                    reads.append({"name": name, "content_sha256": hashlib.sha256(content.encode()).hexdigest()})
                record["instruction_reads"] = reads
            finally:
                await agent.unregister_rail(rail)
        asyncio.run(verify())
        record.update(status="PASS_NATIVE_RELAY_SKILLS269_CATALOG_AND_READS", skill_count=269)
    finally:
        (args.output / "evidence.json").write_text(json.dumps(record, ensure_ascii=False, indent=2) + "\n")
    print(json.dumps({key: record[key] for key in ("status", "skill_count", "model_calls", "skill_script_executions")}))


if __name__ == "__main__":
    main()
