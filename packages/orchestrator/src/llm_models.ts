// The pi-ai model catalog the host runs on: every model agents.json names, under its provider.
// Ollama (local, keyless) and OpenRouter (cloud, key from the environment) both speak the
// OpenAI chat-completions API.
import { openAICompletionsApi } from "@earendil-works/pi-ai/api/openai-completions.lazy";
import { type Models, type ModelsRequestTransforms, type MutableModels, createModels, createProvider } from "@earendil-works/pi-ai/models";
import type { LlmRef } from "@vfx-harness/contracts";
import type { Agents } from "./agents.ts";

export const OPENROUTER_KEY_ENV = "OPENROUTER_API_KEY";

export interface ProviderSettings {
  baseUrl: string;
  /** The env var holding its key; absent for a keyless local server. */
  keyEnv?: string;
  /** Assumed for every model of the provider: the catalog has no other source for it. */
  contextWindow: number;
  /** The model's own output cap; the agent's `max_tokens_per_turn` caps each request below it. */
  maxTokens: number;
}

export const DEFAULT_PROVIDERS: Readonly<Record<string, ProviderSettings>> = {
  ollama: { baseUrl: "http://127.0.0.1:11434/v1", contextWindow: 32_768, maxTokens: 32_768 },
  openrouter: {
    baseUrl: "https://openrouter.ai/api/v1",
    keyEnv: OPENROUTER_KEY_ENV,
    contextWindow: 200_000,
    maxTokens: 64_000,
  },
};

export class ModelCatalogError extends Error {
  override name = "ModelCatalogError";
}

/** The calls of a catalog that send something to a model's provider: `(model, input, options)` each. */
const SENDING: ReadonlySet<string | symbol> = new Set([
  "stream", "complete", "streamSimple", "completeSimple", "streamDeferred", "fetchDeferred", "generateImages", "classify",
] satisfies (keyof Models)[]);

/**
 * `models` with `check` run on every request before its provider is handed anything: a `check`
 * that throws refuses the request, which ends as a failed answer. It runs in `transformHeaders`,
 * the catalog's own last step before any provider. A hook of the harness cannot refuse one: pi-durable
 * reports a hook that throws, skips it and sends the request.
 */
export function guardedModels(models: Models, check: (model: LlmRef) => Promise<void>): Models {
  return new Proxy(models, {
    get(target, name) {
      const member: unknown = Reflect.get(target, name, target);
      if (typeof member !== "function") return member;
      if (!SENDING.has(name)) return member.bind(target);
      return (model: { provider: string; id: string }, input: unknown, options: ModelsRequestTransforms = {}) =>
        member.call(target, model, input, {
          ...options,
          transformHeaders: async (headers) => {
            // The caller's own step first, which may wait: nothing comes between the check and the provider.
            const sent = options.transformHeaders === undefined ? headers : await options.transformHeaders(headers);
            await check({ provider: model.provider, model: model.id });
            return sent;
          },
        } satisfies ModelsRequestTransforms);
    },
  });
}

/** Every LLM reference of every agent, once. */
export function agentLlms(agents: Agents): LlmRef[] {
  const seen = new Map<string, LlmRef>();
  for (const agent of agents.all()) {
    for (const llm of [agent.primary_llm, agent.local_fallback_llm, agent.escalation_llm, agent.local_vlm]) {
      if (llm !== undefined) seen.set(`${llm.provider}/${llm.model}`, llm);
    }
  }
  return [...seen.values()];
}

/**
 * A model catalog holding the models agents.json names. A provider it does not know needs
 * settings in `providers`; the key itself is only ever read from the environment, by pi-ai, when
 * a request is made.
 */
export function createAgentModels(
  agents: Agents,
  providers: Readonly<Record<string, ProviderSettings>> = DEFAULT_PROVIDERS,
): MutableModels {
  const byProvider = new Map<string, LlmRef[]>();
  for (const llm of agentLlms(agents)) byProvider.set(llm.provider, [...(byProvider.get(llm.provider) ?? []), llm]);
  // Only a VLM is sent images; a text model declared image-capable would be handed them.
  const vision = new Set(
    agents.all().flatMap((agent) => (agent.local_vlm === undefined ? [] : [`${agent.local_vlm.provider}/${agent.local_vlm.model}`])),
  );
  const models = createModels();
  for (const [id, llms] of byProvider) {
    const settings = providers[id];
    if (settings === undefined) throw new ModelCatalogError(`agents.json names provider ${id}, which has no settings`);
    const keyEnv = settings.keyEnv;
    models.setProvider(
      createProvider({
        id,
        baseUrl: settings.baseUrl,
        auth: {
          apiKey: {
            name: keyEnv === undefined ? `${id} (keyless)` : `${id} API key (${keyEnv})`,
            resolve: async ({ ctx, signal }) => {
              signal.throwIfAborted();
              // An OpenAI-compatible client sends some bearer; a local server ignores it.
              if (keyEnv === undefined) return { auth: { apiKey: "local" }, source: "keyless" };
              const key = await ctx.env(keyEnv);
              return key ? { auth: { apiKey: key }, source: keyEnv } : undefined;
            },
          },
        },
        models: llms.map((llm) => ({
          id: llm.model,
          name: llm.model,
          api: "openai-completions" as const,
          provider: id,
          baseUrl: settings.baseUrl,
          input: vision.has(`${id}/${llm.model}`) ? ["text", "image"] : ["text"],
          cost: { input: 0, output: 0, cacheRead: 0, cacheWrite: 0 },
          reasoning: false,
          contextWindow: settings.contextWindow,
          maxTokens: settings.maxTokens,
        })),
        api: openAICompletionsApi(),
      }),
    );
  }
  return models;
}
