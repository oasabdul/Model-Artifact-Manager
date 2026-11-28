# GPU tests

No GPU tests exist in `0.1.0`. This repository performs CPU, disk, SQLite, and network-client file
management only; it does not run inference or query NVIDIA hardware.

Hardware-dependent integration belongs to the runtime manager, benchmark, diagnostics, and
deployment repositories. Keep this marker directory for the collection layout and add tests here
only if a future adapter genuinely requires GPU hardware.
