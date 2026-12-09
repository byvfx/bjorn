# JetStream topology

The streams and consumer settings of spec section 5.4 (ADR-011), as files:

| File | What it is |
| :--- | :--- |
| `streams/VFX_EVENTS.json` | `schedule.>`, `houdini.>`, `blender.>`, `nuke.>`, `usd.>`, `comfyui.>`, `a2a.>`; kept 7 days; `duplicate_window` 15 minutes |
| `streams/VFX_APPROVALS.json` | `workflow.approval_requested`, `workflow.approved`, `workflow.rejected`; kept 7 days; `duplicate_window` 15 minutes |
| `streams/VFX_DLQ.json` | `dlq.>`; kept 30 days |
| `consumer-defaults.json` | every durable pull consumer: explicit acks, `ack_wait` 120 seconds, `max_deliver` 250 (a backstop: the dispatcher counts failed tries itself, ADR-028) |
| `bootstrap.sh` | what the `nats-init` service runs: creates or updates the streams |

The files are in the JetStream API's own format, so durations are nanoseconds:
`900000000000` is 15 minutes, `120000000000` is 120 seconds, `604800000000000` is 7 days and
`2592000000000000` is 30 days.

`duplicate_window` must stay above the cron bridge's 5-minute lookback window; JetStream's
default is 2 minutes. Consumers are created by the dispatcher in Phase 1, from
`consumer-defaults.json`. `tests/contract/jetstream.test.ts` checks a live server against all
of these files.
