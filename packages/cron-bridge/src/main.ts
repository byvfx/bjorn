// Run the cron bridge: `pnpm cron-bridge [--schedules <path>] [--interval-ms <ms>] [--once]`
// (plain Node with tools/workspace-packages.mjs, which resolves @vfx-harness/contracts).
// NATS_URL (or NATS_PORT) says where the bus is, as for the tests.
import { fileURLToPath } from "node:url";
import { parseArgs } from "node:util";
import { jetstream } from "@nats-io/jetstream";
import { connect } from "@nats-io/transport-node";
import { CronBridge, jetStreamPublisher, printableNatsUrl } from "./bridge.ts";
import { fireTimestamp } from "./fires.ts";
import { type Schedule, ScheduleConfigError, loadSchedules } from "./schedules.ts";

const { values } = parseArgs({
  options: {
    schedules: { type: "string", default: fileURLToPath(new URL("../schedules.json", import.meta.url)) },
    "interval-ms": { type: "string", default: "15000" },
    once: { type: "boolean", default: false },
  },
});

function refuse(message: string): never {
  console.error(`cron bridge: ${message}`);
  process.exit(2);
}

let schedules: Schedule[];
try {
  schedules = loadSchedules(values.schedules);
} catch (error) {
  if (!(error instanceof ScheduleConfigError)) throw error;
  refuse(`${error.message}`);
}
const intervalMs = Number(values["interval-ms"]);
if (!Number.isInteger(intervalMs) || intervalMs < 1000) refuse("--interval-ms must be an integer of 1000 or more");

const url = process.env.NATS_URL ?? `nats://127.0.0.1:${process.env.NATS_PORT || "4222"}`;
// The URL may carry a user and password: only its printable form goes to a log line.
const printableUrl = printableNatsUrl(url);
const nc = await connect({ servers: url }).catch((error: Error) =>
  refuse(`NATS is not reachable at ${printableUrl} (${error.message}): run \`pnpm bus:up\`, or set NATS_URL`),
);
const bridge = new CronBridge({
  schedules,
  publisher: jetStreamPublisher(jetstream(nc)),
  intervalMs,
  onPublished: (fire, envelope, duplicate) =>
    console.log(
      `${duplicate ? "already on the bus" : "published"}: ${fire.schedule.id} ${envelope.durability.idempotency_key} (${fireTimestamp(fire.fireTimeMs)})`,
    ),
  onError: (error, fire) => console.error(`could not publish${fire ? ` ${fire.schedule.id}` : ""}: ${error.message}`),
});

if (values.once) {
  const result = await bridge.tick();
  await nc.close();
  process.exit(result.failed ? 1 : 0);
}

console.log(`cron bridge: ${schedules.length} schedules, publishing to ${printableUrl}`);
bridge.start();
let stopping = false;
for (const signal of ["SIGINT", "SIGTERM"] as const) {
  process.on(signal, () => {
    if (stopping) process.exit(signal === "SIGINT" ? 130 : 143);
    stopping = true;
    void bridge
      .stop()
      .then(() => nc.drain())
      .finally(() => process.exit(0));
  });
}
