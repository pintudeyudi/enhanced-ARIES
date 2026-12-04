# ECS engine source baselines

`agent-engine` and `release40` are separate deployed Go source revisions captured from jump1, including the recovered pkg/config directories missing from jump5. They deliberately remain distinct nested Go modules so we do not accidentally blend incompatible old engine implementations.

The sibling `engine-variants/` contains exact source overlays: apply concurrency-20261111-r1 over release40, then either R3 or R4 over R1. The R3/R4 overlays were read from the deployed source archives, not reconstructed from names. See `source-map.json` for hashes and variant bases.

The captured files are not guaranteed to reconstruct the live binaries byte-for-byte: ignored fixtures, dependency caches, historical output, private config, and external image/input assets are not included. Existing CCE source remains intact at the repository root. The planned next step is semantic integration onto upstream 7fa31ba, rather than refactoring the archived modules here.
