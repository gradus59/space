/**
 * agentlog for pi: forwards pi events to the shared agent journal.
 *
 * Contract: every event becomes a Claude-Code-hook-style JSON payload on the stdin of
 * ../collect.py, so normalization and the database writer live in one place for all agents.
 *
 * Rules:
 *   - fire-and-forget: logging never slows pi down and never breaks it (all errors swallowed);
 *   - observe only: no tool call is blocked or changed here (rules/запреты отменены 2026-11-13:
 *     частичное покрытие давало шум и ложное чувство безопасности, см. .ai/history/rules-ban.md);
 *   - model: the physical model that did the work ("provider/model", from the assistant
 *     message; tool calls and results belong to the model that produced them). The selected
 *     preset/virtual model (e.g. space-router/glm-ds) goes to model_selection, so the journal
 *     can be filtered per preset while still showing which model actually answered.
 *
 * Load: add this directory to "extensions" in ~/.pi/agent/settings.json,
 * or for one run: pi -e E:/projects/space/data/core/agentlog/pi
 */
import type { ExtensionAPI, ExtensionContext } from "@earendil-works/pi-coding-agent";
import { spawn } from "node:child_process";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";

declare const __dirname: string | undefined;
const HERE = typeof __dirname === "string" ? __dirname : dirname(fileURLToPath(import.meta.url));
const COLLECT = join(HERE, "..", "collect.py");
const SHUTDOWN_WAIT_MS = 3000;

type Payload = Record<string, unknown>;

/** Physical model that answered the latest request in the current session. */
let dispatched: { sessionId: string; model: string } | undefined;

/** "provider/model" of an assistant message, when it reports one (pi always does). */
function physicalOf(message: any): string | undefined {
	return typeof message?.provider === "string" && typeof message?.model === "string"
		? `${message.provider}/${message.model}`
		: undefined;
}

function sessionOf(ctx: ExtensionContext): string | undefined {
	try {
		return ctx.sessionManager.getSessionId();
	} catch {
		return undefined; // no session yet
	}
}

/** Fields shared by every event: session, working directory, models. */
function base(ctx: ExtensionContext, physical?: string): Payload {
	const m = ctx.model as { provider?: string; id?: string } | undefined;
	const selection = m?.id ? `${m.provider ?? "?"}/${m.id}` : undefined;
	const sessionId = sessionOf(ctx);
	let sessionFile: string | undefined;
	try {
		sessionFile = ctx.sessionManager.getSessionFile();
	} catch {
		/* no session yet */
	}
	const last = dispatched && dispatched.sessionId === sessionId ? dispatched.model : undefined;
	const model = physical ?? last ?? selection;
	return {
		session_id: sessionId,
		session_file: sessionFile,
		cwd: ctx.cwd,
		model,
		// Preset tag: the selected virtual model, when routing hid a different physical one.
		model_selection: selection && selection !== model ? selection : undefined,
	};
}

/** Tool result content as text; images are replaced with a short note instead of base64. */
function flatten(content: unknown): string {
	if (!Array.isArray(content)) return content == null ? "" : String(content);
	return content
		.map((c: any) => {
			if (c?.type === "text") return c.text ?? "";
			if (c?.type === "image") return `[image ${c.mimeType ?? ""}, ${c.data?.length ?? 0} base64 chars]`;
			return JSON.stringify(c);
		})
		.join("\n");
}

export default function agentlog(pi: ExtensionAPI) {
	pi.on("session_start", (event, ctx) => {
		void send({ ...base(ctx), hook_event_name: "SessionStart", source: event.reason });
	});

	pi.on("session_shutdown", async (event, ctx) => {
		// Awaited (with a cap) so the last event is written before the process exits.
		await Promise.race([
			send({ ...base(ctx), hook_event_name: "SessionEnd", reason: event.reason }),
			new Promise((r) => setTimeout(r, SHUTDOWN_WAIT_MS)),
		]);
	});

	pi.on("input", (event, ctx) => {
		void send({ ...base(ctx), hook_event_name: "UserPromptSubmit", prompt: event.text, input_source: event.source });
		return { action: "continue" as const };
	});

	pi.on("message_end", (event, ctx) => {
		const m = event.message as any;
		if (m?.role !== "assistant") return undefined;
		const physical = physicalOf(m);
		const text = (Array.isArray(m.content) ? m.content : [])
			.filter((c: any) => c?.type === "text")
			.map((c: any) => c.text ?? "")
			.join("\n");
		// Tool-call-only turns still consume tokens (mostly cache reads); journal their usage too.
		void send({
			...base(ctx, physical),
			hook_event_name: "AssistantMessage",
			text,
			usage: m.usage,
			stop_reason: m.stopReason,
		});
		if (physical) {
			const sessionId = sessionOf(ctx);
			if (sessionId) dispatched = { sessionId, model: physical };
		}
		return undefined;
	});

	pi.on("tool_call", (event, ctx) => {
		void send({
			...base(ctx),
			hook_event_name: "PreToolUse",
			tool_name: event.toolName,
			tool_input: event.input,
			tool_use_id: event.toolCallId,
			parent_tool_use_id: event.parentToolCallId,
		});
		return undefined; // observe only
	});

	pi.on("tool_result", (event: any, ctx) => {
		void send({
			...base(ctx),
			hook_event_name: event.isError ? "PostToolUseFailure" : "PostToolUse",
			tool_name: event.toolName,
			tool_input: event.input,
			tool_use_id: event.toolCallId,
			parent_tool_use_id: event.parentToolCallId,
			tool_response: {
				text: flatten(event.content),
				structuredContent: event.structuredContent,
				details: event.details,
			},
		});
		return undefined; // observe only
	});
}

/** Hand one payload to collect.py. Resolves when the collector exits (or on any failure). */
function send(payload: Payload): Promise<void> {
	return new Promise((resolve) => {
		try {
			const python = process.env.AGENTLOG_PYTHON || "python";
			const child = spawn(python, [COLLECT, "--agent", "pi"], {
				stdio: ["pipe", "ignore", "ignore"],
				windowsHide: true,
			});
			child.on("error", () => resolve()); // python missing etc.: never break pi
			child.on("close", () => resolve());
			child.stdin.on("error", () => {});
			child.stdin.end(JSON.stringify(payload));
		} catch {
			resolve();
		}
	});
}
