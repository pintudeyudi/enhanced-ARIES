# ECS template synchronization source baseline

This source-only snapshot preserves the current deployed Tencent and Volcengine synchronization workers before upstream integration. It is intentionally separate from `deploy/cce` and the upstream `deploy/template-sync` layout.

- `tencent/app`: worker, runtime layer helpers, and existing tests.
- `volcengine/app`: worker, target adapter, dependency list, and existing tests.
- `source-map.json`: original source paths and exact SHA-256 identities.

Source bytes are preserved without rewriting production behavior. The source map and static Python parsing were verified on the consolidation workstation; runtime tests, dependency resolution, service configuration, image/registry credentials, ownership ledgers, historical results, and live cloud validation are not part of this commit. Do not deploy this snapshot directly. Production credentials and state must remain external to Git.
