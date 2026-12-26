/**
 * Provider endpoints, all through the OpenAI-compatible surface so one adapter
 * covers every lane. Credentials are read from the sidecar's own environment
 * and never from the request, which is what keeps request bodies safe to log.
 */
const ENDPOINTS = {
  "workers-ai": {
    name: "workers-ai",
    baseURL: (env) => `https://api.cloudflare.com/client/v4/accounts/${env.CLOUDFLARE_ACCOUNT_ID}/ai/v1`,
    apiKey: (env) => env.CLOUDFLARE_API_TOKEN,
    requires: ["CLOUDFLARE_ACCOUNT_ID", "CLOUDFLARE_API_TOKEN"],
  },
  gemini: {
    name: "gemini",
    baseURL: () => "https://generativelanguage.googleapis.com/v1beta/openai/",
    apiKey: (env) => env.GEMINI_API_KEY,
    requires: ["GEMINI_API_KEY"],
  },
  nvidia: {
    name: "nvidia",
    baseURL: (env) => env.NVIDIA_BASE_URL ?? "https://integrate.api.nvidia.com/v1",
    apiKey: (env) => env.NVIDIA_API_KEY,
    requires: ["NVIDIA_API_KEY"],
  },
  "ai-gateway": {
    name: "ai-gateway",
    baseURL: (env) => env.AI_GATEWAY_BASE_URL,
    // The repository's own gateway is keyless; no key means no Authorization header.
    apiKey: (env) => env.AI_GATEWAY_API_KEY,
    requires: ["AI_GATEWAY_BASE_URL"],
  },
  "openai-compatible": {
    name: "openai-compatible",
    baseURL: (env) => env.AI_SDK_BASE_URL,
    apiKey: (env) => env.AI_SDK_API_KEY,
    requires: ["AI_SDK_BASE_URL", "AI_SDK_API_KEY"],
  },
};

export function providerNames() {
  return Object.keys(ENDPOINTS);
}

export class ProviderConfigurationError extends Error {}

export async function loadModelFactory({ env = process.env, createProvider } = {}) {
  const factory = createProvider ?? (await import("@ai-sdk/openai-compatible")).createOpenAICompatible;
  return ({ provider, model }) => {
    const endpoint = ENDPOINTS[provider];
    if (!endpoint) {
      throw new ProviderConfigurationError(`unknown provider ${provider}`);
    }
    const resolved = { ...env };
    const missing = endpoint.requires.filter((name) => !resolved[name]);
    if (missing.length > 0) {
      throw new ProviderConfigurationError(`${provider} is missing ${missing.join(", ")}`);
    }
    const client = factory({
      name: endpoint.name,
      baseURL: endpoint.baseURL(resolved),
      apiKey: endpoint.apiKey(resolved),
    });
    return client.chatModel(model);
  };
}
