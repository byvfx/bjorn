// Five-field cron expressions (minute hour day-of-month month day-of-week), matched against the
// wall-clock time of an instant in a schedule's IANA timezone.
//
// The bridge walks its window one minute at a time and asks whether each minute matches. A local
// minute repeated by the autumn change occurs twice and matches twice (the idempotency template,
// whose buckets are local time, decides whether that is one event or two). One skipped by the
// spring change is matched at the first minute after the jump (fires.ts, firesAt).

/** The wall-clock fields of an instant in one timezone. */
export interface WallClock {
  year: number;
  month: number; // 1-12
  day: number; // 1-31
  hour: number; // 0-23
  minute: number; // 0-59
  weekday: number; // 0 (Sunday) - 6
}

export class CronSyntaxError extends Error {
  override name = "CronSyntaxError";
}

interface Field {
  readonly values: ReadonlySet<number>;
  /** Starts with `*` (a star, or a star with a step): for the day fields, "no restriction" as vixie cron reads it. */
  readonly star: boolean;
}

const FIELDS = [
  { name: "minute", min: 0, max: 59 },
  { name: "hour", min: 0, max: 23 },
  { name: "day of month", min: 1, max: 31 },
  { name: "month", min: 1, max: 12 },
  { name: "day of week", min: 0, max: 7 }, // 7 is Sunday too
] as const;

const NUMBER = /^[0-9]{1,2}$/;

function parseField(text: string, spec: (typeof FIELDS)[number]): Field {
  const values = new Set<number>();
  const number = (part: string): number => {
    if (!NUMBER.test(part)) throw new CronSyntaxError(`${spec.name}: "${part}" is not a number`);
    const value = Number(part);
    if (value < spec.min || value > spec.max) {
      throw new CronSyntaxError(`${spec.name}: ${value} is outside ${spec.min}-${spec.max}`);
    }
    return value;
  };
  for (const item of text.split(",")) {
    const [range, stepText, extra] = item.split("/");
    if (extra !== undefined || range === undefined || range === "") {
      throw new CronSyntaxError(`${spec.name}: "${item}" is not a value, a range or a step`);
    }
    let step = 1;
    if (stepText !== undefined) {
      if (!NUMBER.test(stepText) || Number(stepText) === 0) {
        throw new CronSyntaxError(`${spec.name}: the step in "${item}" must be 1 or more`);
      }
      step = Number(stepText);
    }
    let low: number;
    let high: number;
    if (range === "*") {
      [low, high] = [spec.min, spec.max];
    } else if (range.includes("-")) {
      const [from, to, more] = range.split("-");
      if (more !== undefined || from === undefined || to === undefined) {
        throw new CronSyntaxError(`${spec.name}: "${range}" is not a range`);
      }
      [low, high] = [number(from), number(to)];
      if (low > high) throw new CronSyntaxError(`${spec.name}: the range "${range}" runs backwards`);
    } else {
      // A bare value with a step ("5/15") means different things to different crons: refused.
      if (stepText !== undefined) throw new CronSyntaxError(`${spec.name}: write "${range}-${spec.max}/${step}", not "${item}"`);
      [low, high] = [number(range), number(range)];
    }
    for (let value = low; value <= high; value += step) values.add(value);
  }
  return { values, star: text.startsWith("*") };
}

export class CronExpression {
  readonly source: string;
  readonly #minute: Field;
  readonly #hour: Field;
  readonly #day: Field;
  readonly #month: Field;
  readonly #weekday: Field;

  constructor(source: string) {
    const parts = source.trim().split(/\s+/);
    if (parts.length !== 5) {
      throw new CronSyntaxError(`"${source}" has ${parts.length} fields, not 5 (minute hour day month weekday)`);
    }
    const [minute, hour, day, month, weekday] = parts.map((part, index) => parseField(part, FIELDS[index]!));
    this.source = source;
    this.#minute = minute!;
    this.#hour = hour!;
    this.#day = day!;
    this.#month = month!;
    const sunday = weekday!.values.has(7) ? new Set([...weekday!.values, 0]) : weekday!.values;
    this.#weekday = { values: sunday, star: weekday!.star };
  }

  /** Neither the minute nor the hour is written with a leading `*`: a job set for a time of day. */
  get fixedTime(): boolean {
    return !this.#minute.star && !this.#hour.star;
  }

  /** How many times in one hour it can fire (the minutes it lists), and in one day. */
  get timesPerHour(): number {
    return this.#minute.values.size;
  }

  get timesPerDay(): number {
    return this.#minute.values.size * this.#hour.values.size;
  }

  matches(time: WallClock): boolean {
    if (!this.#minute.values.has(time.minute) || !this.#hour.values.has(time.hour)) return false;
    if (!this.#month.values.has(time.month)) return false;
    const day = this.#day.values.has(time.day);
    const weekday = this.#weekday.values.has(time.weekday);
    // vixie cron: with both day fields restricted, either may match; otherwise the restricted one.
    if (this.#day.star || this.#weekday.star) return day && weekday;
    return day || weekday;
  }
}

const WEEKDAYS: Record<string, number> = { Sun: 0, Mon: 1, Tue: 2, Wed: 3, Thu: 4, Fri: 5, Sat: 6 };
const formatters = new Map<string, Intl.DateTimeFormat>();

function formatterFor(timeZone: string): Intl.DateTimeFormat {
  let formatter = formatters.get(timeZone);
  if (formatter === undefined) {
    formatter = new Intl.DateTimeFormat("en-US", {
      timeZone,
      hourCycle: "h23",
      year: "numeric",
      month: "numeric",
      day: "numeric",
      hour: "numeric",
      minute: "numeric",
      weekday: "short",
    });
    formatters.set(timeZone, formatter);
  }
  return formatter;
}

/** Throws a RangeError for a name that is not an IANA timezone. */
export function checkTimeZone(timeZone: string): void {
  formatterFor(timeZone);
}

/** The wall-clock time of an instant (ms since the epoch) in an IANA timezone. */
export function wallClock(instantMs: number, timeZone: string): WallClock {
  const parts: Record<string, string> = {};
  for (const part of formatterFor(timeZone).formatToParts(instantMs)) parts[part.type] = part.value;
  const weekday = WEEKDAYS[parts.weekday ?? ""];
  if (weekday === undefined) throw new Error(`no weekday for ${instantMs} in ${timeZone}`);
  return {
    year: Number(parts.year),
    month: Number(parts.month),
    day: Number(parts.day),
    hour: Number(parts.hour),
    minute: Number(parts.minute),
    weekday,
  };
}
