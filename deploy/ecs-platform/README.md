# ECS consolidation baseline (2026-12-04)

This is an internal source preservation branch, not the future upstream integration baseline. The original Mac CCE code is retained at the repository root. `services/`, `template-sync/`, `engines/` and `engine-variants/` preserve deployed modules and their source identities without attempting a premature architecture merge.

Target for later feature integration: upstream `7fa31ba85341093c30e9098ad532b5d6ecdf5fb1` (aries-workspace-20261204). Preserve deployed behavior and historical Tape compatibility. Keep credentials, runtime state, raw experiment outputs, images and private input assets external to Git. Full clean-environment build and E2E verification remain open.
