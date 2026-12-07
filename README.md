# VFX AI Agent Harness

A harness that runs one specialist AI agent per DCC (Houdini, Blender, Nuke, OpenUSD, ComfyUI).
Each agent drives its own persistent sidecar worker over JSON-RPC 2.0, and the agents coordinate
through a NATS JetStream event bus with human approval gates.

The design, the build plan and every locked decision live in
[docs/ARCHITECTURE_SPEC.md](docs/ARCHITECTURE_SPEC.md). It is the single source of truth: read it
before changing anything.
