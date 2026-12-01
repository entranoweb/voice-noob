/**
 * The pricing tiers an agent can be on. Only these have a voice engine: both run on
 * OpenAI Realtime. "balanced" and "budget" were planned cascaded pipelines that do not
 * exist; the backend refuses to create or move an agent onto them, and agents saved
 * earlier on one keep it until the owner picks a real tier.
 */
export const ENGINE_TIERS = ["premium", "premium-mini"] as const;
export type EngineTier = (typeof ENGINE_TIERS)[number];

export function isEngineTier(tier: string): tier is EngineTier {
  return (ENGINE_TIERS as readonly string[]).includes(tier);
}

/**
 * The `pricing_tier` to send on save: only a tier the user changed, and only one the
 * API accepts. Anything else is left out of the request so the stored tier is untouched
 * (the page used to derive a tier from provider/model fields and downgraded
 * premium-mini agents to "balanced" on every save).
 */
export function tierToSend(loaded: string, selected: string): EngineTier | undefined {
  if (selected === loaded) return undefined;
  return isEngineTier(selected) ? selected : undefined;
}
