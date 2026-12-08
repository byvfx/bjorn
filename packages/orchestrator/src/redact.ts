// Secret hygiene (spec section 6.6): provider keys and sidecar tokens live in env vars, and are
// redacted before anything reaches the audit log, an envelope, a checkpoint or app state.

/** Env var names that hold a secret: their values are redacted wherever they show up. */
export const SECRET_ENV_NAME = /(KEY|TOKEN|SECRET|PASSWORD|PASSWD|CREDENTIAL|PRIVATE)/i;
/** Object keys whose value is a secret whatever it is. */
export const SECRET_FIELD = /^(auth_token|api_key|apikey|token|access_token|password|secret|authorization)$/i;
export const REDACTED = "[REDACTED]";
/**
 * Values shorter than this are not hunted for inside text: a short value (`1`, `true`, a port)
 * would mangle unrelated strings, and is not much of a secret.
 */
const MIN_SECRET_LENGTH = 8;

export class Redactor {
  readonly #secrets = new Set<string>();

  /** Starts with the secret-looking values of `env`. */
  constructor(env: NodeJS.ProcessEnv = process.env) {
    for (const [name, value] of Object.entries(env)) {
      if (value && SECRET_ENV_NAME.test(name)) this.add(value);
    }
  }

  /** A value to redact from now on, such as a sidecar's freshly made token. */
  add(secret: string): void {
    if (secret.length >= MIN_SECRET_LENGTH) this.#secrets.add(secret);
  }

  /** A deep copy of `value` with every known secret replaced, in keys and values alike. */
  redact<T>(value: T): T {
    // Longest first, so a secret that contains another is replaced whole.
    const secrets = [...this.#secrets].sort((a, b) => b.length - a.length);
    const text = (s: string): string => {
      let out = s;
      for (const secret of secrets) out = out.split(secret).join(REDACTED);
      return out;
    };
    const walk = (item: unknown): unknown => {
      if (typeof item === "string") return text(item);
      if (Array.isArray(item)) return item.map(walk);
      if (item !== null && typeof item === "object") {
        return Object.fromEntries(
          Object.entries(item).map(([key, inner]) => [
            text(key),
            SECRET_FIELD.test(key) && inner !== null && inner !== undefined ? REDACTED : walk(inner),
          ]),
        );
      }
      return item;
    };
    return walk(value) as T;
  }
}

/** `env` without the variables that hold secrets: what a child that needs none of them gets. */
export function withoutSecrets(env: NodeJS.ProcessEnv): NodeJS.ProcessEnv {
  return Object.fromEntries(Object.entries(env).filter(([name]) => !SECRET_ENV_NAME.test(name)));
}
