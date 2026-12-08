// The append-only JSONL audit log, `logs/audit.jsonl`, rotated daily (spec section 5.7, ADR-016).
import { appendFileSync, existsSync, mkdirSync, readFileSync, renameSync, statSync, unlinkSync } from "node:fs";
import { join } from "node:path";
import { AuditEntry } from "@vfx-harness/contracts";
import { Redactor } from "./redact.ts";

export const AUDIT_FILE = "audit.jsonl";

/** An audit line as a caller writes it: `ts` is filled in when left out. */
export type AuditInput = Omit<AuditEntry, "ts"> & { ts?: string };

export interface AuditLogOptions {
  /** The folder of `audit.jsonl` and its rotated days, `audit-YYYY-MM-DD.jsonl`. */
  dir: string;
  /** Applied to every line before it is checked and written. */
  redactor?: Redactor;
  now?: () => Date;
}

/** `2026-12-06T08:12:41Z`: UTC, whole seconds, as the spec's example. */
export function utcTimestamp(date: Date): string {
  return date.toISOString().replace(/\.[0-9]{3}Z$/, "Z");
}

function utcDay(date: Date): string {
  return date.toISOString().slice(0, 10);
}

/**
 * Each line is redacted, then checked against `audit_entry.v1` (a line that breaks the contract
 * throws instead of being written), then appended with one write. The current day's lines are in
 * `audit.jsonl`; the first line of a new UTC day moves the old file to `audit-<its day>.jsonl`.
 */
export class AuditLog {
  readonly dir: string;
  readonly path: string;
  readonly redactor: Redactor;
  readonly #now: () => Date;
  #day: string | null;

  constructor(options: AuditLogOptions) {
    this.dir = options.dir;
    this.path = join(options.dir, AUDIT_FILE);
    this.redactor = options.redactor ?? new Redactor();
    this.#now = options.now ?? (() => new Date());
    mkdirSync(this.dir, { recursive: true });
    // A file left by an earlier run belongs to the day it was last written.
    this.#day = existsSync(this.path) ? utcDay(statSync(this.path).mtime) : null;
  }

  write(input: AuditInput): AuditEntry {
    const now = this.#now();
    const entry = AuditEntry.parse(this.redactor.redact({ ...input, ts: input.ts ?? utcTimestamp(now) }));
    this.#rotate(utcDay(now));
    appendFileSync(this.path, `${JSON.stringify(entry)}\n`, { encoding: "utf8", flag: "a" });
    return entry;
  }

  #rotate(today: string): void {
    const day = this.#day;
    if (day === null || day === today || !existsSync(this.path)) {
      this.#day = today;
      return;
    }
    const rotated = join(this.dir, `audit-${day}.jsonl`);
    if (existsSync(rotated)) {
      // That day was rotated once already (the clock went back): add to it, lose nothing.
      appendFileSync(rotated, readFileSync(this.path));
      unlinkSync(this.path);
    } else {
      renameSync(this.path, rotated);
    }
    // Only now: a rotation that threw is tried again by the next write, so no two days mix.
    this.#day = today;
  }
}
