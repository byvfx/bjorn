# How it compares

Where Bjorn sits next to the other ways of putting an AI agent in front of a DCC. The short
version: most of what exists is a tool server that waits for an agent to call it, and Bjorn is
the layer above that, the part that schedules, supervises, rolls back and asks a person.

This page reflects a survey made in December 2026. The field moves quickly, so read the linked
projects for their current state.

!!! note "Bjorn is early"

    Every comparison below is between Bjorn's design and other projects' shipped features. The
    control plane is built, with workers for OpenUSD, Blender, ComfyUI and Nuke (tested on Nuke
    Indie only, with one recipe run on it by a scripted model). Houdini has no worker, and no show
    has run on Bjorn (see the [roadmap](roadmap.md)). Several of the projects here drive real
    Houdini, Nuke and Blender sessions today.

## The layers

It helps to separate three layers, because most projects cover one of them.

| Layer | The question it answers | Who is working on it |
| :--- | :--- | :--- |
| Tool access | How does an agent call into a DCC at all? | MCP servers, vendor integrations |
| Agent loop | What decides the next call? | A chat client, or a harness's own agent |
| Orchestration | Who starts the work, survives a crash, stops a loop, and signs off the result? | Bjorn, a few studio-internal systems |

## MCP servers for a single DCC

Community MCP servers exist for Houdini, Nuke, Blender and Maya. Each one bridges a live
session to an MCP client such as a coding assistant: create nodes, set parameters, run Python,
grab a viewport. Vendors are shipping their own as well: SideFX in Houdini 22 for APEX Script,
Blender through Blender Lab, Boris FX in Silhouette.

They answer the tool-access question well, and for an artist steering a session by chat they
are the right tool. They leave the rest to whoever is driving. As a rule there is no schedule,
nothing running when the chat window is closed, and no approval step that the server itself
enforces, though some go further: versioned saves, receipts that stop a repeated change, a
pool of warm headless workers.

## Gateways across several DCCs

[dcc-mcp-core](https://github.com/dcc-mcp/dcc-mcp-core) is the most developed project found in
this space: a gateway that routes one MCP endpoint to many running DCC sessions, with adapters
for Maya, Blender, Houdini, Nuke and others, and workflows that can be recorded and resumed.
It is the closest to Bjorn's sidecar layer.

The difference is what sits on top. dcc-mcp-core is a control plane for tools that an outside
agent drives. Bjorn runs the agents itself, one per DCC with its own session, model tiers and
permissions, and coordinates them over a bus.

## Orchestration of generative models

Foundry's [Griptape](https://www.foundry.com/insights/pipeline-workflows/what-griptape-ai-orchestration-vfx)
orchestrates AI models and agents as node-based workflows that can be packaged into Nuke, Mari
and Katana. Its centre of gravity is running generative models inside a studio's security
boundary. Bjorn's is driving the DCCs themselves through a pipeline, with a generative step
(ComfyUI) as one worker among five.

## Agents on OpenUSD

NVIDIA's Agent Toolkit with its Omniverse libraries has a coordinating agent hand USD work to
specialist subagents, with validation as the acceptance step. The shape is similar: specialists,
a shared scene description, a gate at the end. The target is different: simulation-ready scenes
for robotics and physical AI, where Bjorn targets shot work in a VFX pipeline.

## Studio-internal systems

A 2026 ACM paper,
[Automating the Handoff](https://dl.acm.org/doi/10.1145/3819990.3820032), describes a
multi-agent system for layout-to-animation review. From its abstract: it starts from a publish
event, runs checks and a render, tiers its approvals by risk, and keeps footage on the
artist's machine. That is the nearest published design to Bjorn's, applied to one handoff.
Other studios are likely building similar systems without publishing them.

## What is different about Bjorn

The first two columns describe what is typical of each kind of project, not every one of them.

| | Single-DCC MCP server | Multi-DCC gateway | Bjorn |
| :--- | :--- | :--- | :--- |
| Who decides the next call | An outside chat client | An outside agent | Its own agent per DCC |
| Runs with nobody at a keyboard | No | With an outside scheduler | Yes: schedules and recipes |
| Worker lifetime | Usually the artist's open session | Running sessions it discovers | Processes it spawns, pings and respawns |
| After a failed mutation | The application's undo, or versioned saves | Up to the adapter | Roll back to a verified checkpoint |
| A replayed request | Usually runs again; a few keep operation receipts | Up to the adapter | Returns the first result |
| Agent-to-agent work | Not applicable | Through the outside agent | Events on a durable bus, with a hop ceiling |
| Before a publish | Left to the client | Left to the client | Held for a person |
| NDA or restricted content | Left to the client | Left to the client | Forced onto local models by the envelope |
| Drives a real DCC today | Yes | Yes | Blender, in runs by hand on a synthetic shot. The Nuke worker is built, and only a scripted model has driven it, in a test; Houdini is planned |

## What Bjorn does not do

- It does not expose an MCP endpoint. An artist who wants to steer a live session by chat is
  better served by one of the servers above.
- It does not replace a render farm manager or a production tracker. It has no farm
  integration: a final render is one of the calls the approval gate can hold. A Discord or
  Kitsu adapter on the approval subjects is an optional item in the last phase.
- It does not ship models. Each agent's models are named in
  [configuration](routing-and-content-flags.md), local first.

## Overlap worth watching

The tool-access layer is converging on MCP, including first-party servers from the DCC vendors.
Bjorn's sidecars speak their own small [JSON-RPC protocol](sidecar-protocol.md) because the
control plane needs things MCP does not standardise: a mutation lock, an idempotency cache, a
checkpoint before every change, and one set of error codes across five tools. Nothing stops a
worker from wrapping a vendor's MCP server behind that protocol, the way the
[ComfyUI worker](comfyui-worker.md) wraps ComfyUI's HTTP API.
