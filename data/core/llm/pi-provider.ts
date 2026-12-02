/**
 * Local models for the space, registered as a pi provider named "space" (LM Studio, OpenAI-compatible).
 *
 * Loaded two ways:
 *   - by the space itself: `pi -p -e <this file>` from space_llm.py (env SPACE_LLM_CALL=1);
 *   - in interactive pi via ~/.pi/agent/settings.json "extensions", so the model is visible in /model.
 * ~/.pi/agent/models.json stays untouched. All calls pass through the global agentlog extension.
 *
 * Every request to this provider carries an idle TTL: LM Studio loads the model just-in-time and unloads it
 * after SPACE_LLM_TTL seconds without use (default 600 = 10 minutes), so memory frees itself.
 */
import type { ExtensionAPI } from "@earendil-works/pi-coding-agent";

const BASE_URL = process.env.SPACE_LLM_BASE_URL || "http://127.0.0.1:1234/v1";
const TTL_SECONDS = Number(process.env.SPACE_LLM_TTL || 600);
const SPACE_CALL = process.env.SPACE_LLM_CALL === "1";

export default function (pi: ExtensionAPI) {
	pi.registerProvider("space", {
		name: "Space local models (LM Studio)",
		baseUrl: BASE_URL,
		apiKey: "lm-studio",
		api: "openai-completions",
		models: [
			{
				type: "chat",
				id: "gemma-4-e4b-it-qat",
				name: "Gemma 4 E4B (QAT) via LM Studio",
				reasoning: false,
				input: ["text"],
				cost: { input: 0, output: 0, cacheRead: 0, cacheWrite: 0 },
				contextWindow: 32768,
				maxTokens: 4096,
			},
		],
	});

	pi.on("before_provider_request", (event, ctx) => {
		if (ctx.model?.provider !== "space") return undefined;
		const payload = event.payload as Record<string, unknown> | null;
		if (!payload || typeof payload !== "object") return undefined;
		payload.ttl = TTL_SECONDS; // LM Studio: unload after this many idle seconds
		if (SPACE_CALL) {
			// Quick structured tasks of the space: Gemma 4 would otherwise "think" ~5 s per short answer,
			// and the same input must give the same suggestion.
			payload.reasoning_effort = "none";
			payload.temperature = 0;
		}
		return payload;
	});
}
