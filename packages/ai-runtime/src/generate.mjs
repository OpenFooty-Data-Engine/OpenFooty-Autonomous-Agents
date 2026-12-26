import { classifyError, failure, success } from "./contract.mjs";

async function loadSdk() {
  try {
    return await import("ai");
  } catch {
    return null;
  }
}

/**
 * A filtered answer arrives as a normal completion with no usable content, so
 * the finish reason, not the exception path, is what reports a refusal.
 */
function finishFailure(result, mode) {
  const reason = String(result?.finishReason ?? "");
  if (reason === "content-filter" || reason === "content_filter") {
    return failure("refusal", "the provider filtered the answer");
  }
  if (reason === "error") {
    return failure("transient", "the provider reported an error finish reason");
  }
  if (reason === "length" && mode === "object") {
    return failure("invalid_output", "the answer was cut off before the object was complete");
  }
  return null;
}

function usageOf(result) {
  const usage = result?.usage ?? result?.totalUsage;
  if (!usage) return null;
  return {
    input_tokens: usage.inputTokens ?? usage.promptTokens ?? null,
    output_tokens: usage.outputTokens ?? usage.completionTokens ?? null,
    total_tokens: usage.totalTokens ?? null,
  };
}

/**
 * Exactly one attempt against exactly one model. No retry, no fallback: the
 * caller decides whether a failure is worth another provider, and it can only
 * decide that if this function never quietly tries one itself.
 */
export async function generateOnce(request, { modelFactory, sdk } = {}) {
  if (typeof modelFactory !== "function") {
    return failure("configuration", "no model factory is configured");
  }
  const sdkModule = sdk ?? (await loadSdk());
  if (!sdkModule) {
    return failure("configuration", "the ai package is not installed in this environment");
  }
  let model;
  try {
    model = modelFactory(request);
  } catch (error) {
    return failure("configuration", String(error?.message ?? error));
  }
  const base = { model, prompt: request.prompt };
  if (request.system !== undefined) base.system = request.system;
  if (request.max_output_tokens !== undefined) base.maxOutputTokens = request.max_output_tokens;
  try {
    if (request.mode === "object") {
      const result = await sdkModule.generateObject({
        ...base,
        schema: sdkModule.jsonSchema(request.schema),
      });
      const stopped = finishFailure(result, "object");
      if (stopped) return stopped;
      return success({
        mode: "object",
        value: result.object,
        usage: usageOf(result),
        provider: request.provider,
        model: request.model,
      });
    }
    const result = await sdkModule.generateText(base);
    const stopped = finishFailure(result, "text");
    if (stopped) return stopped;
    return success({
      mode: "text",
      text: result.text,
      usage: usageOf(result),
      provider: request.provider,
      model: request.model,
    });
  } catch (error) {
    return failure(classifyError(error), String(error?.message ?? error));
  }
}
