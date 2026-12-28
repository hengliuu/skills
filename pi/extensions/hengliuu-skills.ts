/**
 * The pi side of hooks/hooks.json: the Golden Rules in every session, a setup note when a
 * prerequisite is missing, and the one-shot gates of hooks/gate.py. The gate logic stays in
 * Python, so both harnesses share it and its tests; this file only translates pi's events.
 * It also registers the roles in pi/agents with pi-subagents, each on its family's newest model.
 */

import { spawn } from "node:child_process";
import { readdirSync, readFileSync } from "node:fs";
import { dirname, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import { type ExtensionAPI, type ExtensionContext, parseFrontmatter } from "@earendil-works/pi-coding-agent";

const ROOT = resolve(dirname(fileURLToPath(import.meta.url)), "../..");
const RULES = resolve(ROOT, "skills/workflow/golden-rules/AGENTS.md");
const GATE = resolve(ROOT, "hooks/gate.py");
const ROLES = resolve(ROOT, "pi/agents");
const GATED_TOOLS = new Set(["edit", "write", "bash"]);
const SKILL_COMMAND = /^<skill name="([^"]+)"/;
// pi-subagents marks the children it spawns; gate.py skips subagents, as it does on Claude Code.
const IS_SUBAGENT = process.env.PI_SUBAGENT_CHILD === "1";

const SETUP_NOTES: Array<[(skills: string[], tools: string[], rolesAnswered: boolean) => boolean, string]> = [
	[
		(skills) => !skills.includes("using-superpowers"),
		"superpowers is not installed, and these skills hand planning, TDD and review to it. Install: `pi install git:github.com/obra/superpowers`",
	],
	[
		(_skills, tools) => !tools.includes("subagent"),
		"pi-subagents is not installed, so the roles (`hengliuu-skills.worker` and the rest) cannot be dispatched. Install: `pi install npm:pi-subagents`",
	],
	[
		(_skills, tools, rolesAnswered) => tools.includes("subagent") && !rolesAnswered,
		"the installed pi-subagents did not register the roles (`hengliuu-skills.worker` and the rest), so they cannot be dispatched. It needs 0.70.1 or later: `pi update npm:pi-subagents`",
	],
];

export default function hengliuuSkills(pi: ExtensionAPI) {
	if (IS_SUBAGENT) return;

	let rolesAnswered = false;
	pi.on("session_start", (_event, ctx) => {
		rolesAnswered = registerRoles(pi, ctx);
	});

	pi.on("before_agent_start", (event) => {
		const options = event.systemPromptOptions;
		// A user who linked the rules into ~/.pi/agent/AGENTS.md already has them as a context file.
		const linked = (options.contextFiles ?? []).some((file) => file.content.includes("# Golden Rules"));
		if (!linked) options.sections.golden_rules = readFileSync(RULES, "utf8");

		const skills = (options.skills ?? []).map((skill) => skill.name);
		const tools = pi.getAllTools().map((tool) => tool.name);
		const notes = SETUP_NOTES.filter(([missing]) => missing(skills, tools, rolesAnswered)).map(([, note]) => `- ${note}`);
		if (notes.length > 0) {
			options.sections.hengliuu_setup =
				"Say each note once, and only when the task needs what it names:\n" + notes.join("\n");
		} else {
			delete options.sections.hengliuu_setup;
		}
	});

	pi.on("tool_call", async (event, ctx) => {
		if (!GATED_TOOLS.has(event.toolName)) return undefined;
		const payload = {
			harness: "pi",
			session_id: ctx.sessionManager.getSessionId(),
			tool_name: event.toolName,
			tool_input: event.input,
			calls: branchCalls(ctx),
		};
		try {
			const decision = JSON.parse((await runGate(JSON.stringify(payload))) || "null");
			const output = decision?.hookSpecificOutput;
			if (output?.permissionDecision === "deny") return { block: true, reason: output.permissionDecisionReason };
		} catch {
			// A broken gate must never block work, the same rule gate.py follows.
		}
		return undefined;
	});
}

/**
 * pi-subagents takes only full model ids from an agent file, so the files name a family and the
 * version is filled in here. The model and thinking in `subagents.agentOverrides` still win.
 * Returns false when no pi-subagents that takes registrations is listening.
 */
function registerRoles(pi: ExtensionAPI, ctx: ExtensionContext): boolean {
	let answered = true;
	for (const file of readdirSync(ROLES).filter((name) => name.endsWith(".md"))) {
		const { frontmatter, body } = parseFrontmatter<Record<string, any>>(readFileSync(resolve(ROLES, file), "utf8"));
		const { name, package: namespace, model, tools, skills, ...rest } = frontmatter;
		const request: { version: 1; name: string; definition: object; result?: { ok: boolean; error?: Error } } = {
			version: 1,
			name: `${namespace}.${name}`,
			definition: {
				...rest,
				systemPrompt: body,
				model: `anthropic/${newestModel(model, ctx)}`,
				skills: skills.split(", "),
				...(tools ? { tools: tools.split(", ") } : {}),
			},
		};
		pi.events.emit("pi-subagents:runtime-agent-register:v1", request);
		if (!request.result) answered = false;
		else if (request.result.error) ctx.ui.notify(`${request.name}: ${request.result.error.message}`, "warning");
	}
	return answered;
}

/** With no match the family name goes through, and pi-subagents names the unknown model at launch. */
function newestModel(family: string, ctx: ExtensionContext): string {
	// At most two digits, so a date such as claude-opus-4-20250514 is not read as a version.
	const versioned = new RegExp(`^claude-${family}-\\d{1,2}(-\\d{1,2})?$`);
	const ids = ctx.modelRegistry
		.getAll()
		.filter((model) => model.provider === "anthropic" && versioned.test(model.id))
		.map((model) => model.id);
	return ids.sort((a, b) => b.localeCompare(a, "en", { numeric: true }))[0] ?? family;
}

/** Only what gate.py reads: skill-file reads, subagent dispatches and /skill: commands. */
function branchCalls(ctx: ExtensionContext): Array<Record<string, unknown>> {
	const calls: Array<Record<string, unknown>> = [];
	for (const entry of ctx.sessionManager.getBranch()) {
		if (entry.type !== "message") continue;
		const { role, content } = entry.message as { role: string; content: unknown };
		if (role === "assistant" && Array.isArray(content)) {
			for (const block of content) {
				if (block?.type !== "toolCall") continue;
				const args = block.arguments ?? {};
				if (block.name === "read") calls.push({ tool: "read", path: args.path });
				if (block.name === "subagent") {
					calls.push({ tool: "subagent", agent: args.agent, tasks: args.tasks, chain: args.chain });
				}
			}
		} else if (role === "user") {
			const text = typeof content === "string" ? content : Array.isArray(content) ? (content[0]?.text ?? "") : "";
			const match = SKILL_COMMAND.exec(text);
			if (match) calls.push({ tool: "Skill", skill: match[1] });
		}
	}
	return calls;
}

async function runGate(input: string): Promise<string> {
	try {
		return await runPython("python3", input);
	} catch {
		return await runPython("python", input);
	}
}

function runPython(binary: string, input: string): Promise<string> {
	return new Promise((resolvePromise, reject) => {
		const child = spawn(binary, [GATE], { stdio: ["pipe", "pipe", "ignore"] });
		const timer = setTimeout(() => child.kill(), 10_000);
		let stdout = "";
		child.stdout.on("data", (chunk) => (stdout += chunk));
		child.on("error", (error) => {
			clearTimeout(timer);
			reject(error);
		});
		child.on("close", () => {
			clearTimeout(timer);
			resolvePromise(stdout);
		});
		child.stdin.end(input);
	});
}
