# ECS business services — current deployed source snapshot

This tree captures the selected live ECS implementation, before integrating the upstream workspace branch. It preserves the deployed module boundaries and source bytes; it is not a refactor or a stand-alone installation. `source-map.json` identifies the exact files, basic syntax checks and external dependencies.

- `gray-console/app`: main console, fixed benchmark probes, native jobs, replay, borrowed/resident sandboxes and resource management.
- `shanghai-console/app`: Shanghai console.
- `case-center/app`: business cases, executor and catalog. Historical result pages remain outside Git.
- `customer-mt/app`: MT npm workload and six vendored provider source files.
- `optimization-table/app`, `tencent-terminal/app`, `volc-terminal/app`: independent deployed services.
- `native-backend/app`: concurrent-scripts-20261119-r1, with its slot allocation and barrier implementation.

Do not deploy this archived tree directly. Use the real service configuration, dependency versions, binaries and state mappings. No production services were restarted or modified during consolidation.
