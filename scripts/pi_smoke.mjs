// Loads this package the way pi does, in a throwaway config folder, and fails on anything pi would
// only print as a startup warning.
import assert from "node:assert/strict";
import { mkdtempSync, readdirSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { basename, join, resolve } from "node:path";
import { createEventBus, DefaultResourceLoader, VERSION } from "@earendil-works/pi-coding-agent";

const root = resolve(import.meta.dirname, "..");
const agentDir = mkdtempSync(join(tmpdir(), "hengliuu-skills-"));
// Pi also reads ~/.agents/skills, where a copy of these skills would win and hide ours.
process.env.HOME = agentDir;

const eventBus = createEventBus();
const roles = new Map();
// Stands in for pi-subagents, which CI does not install and which rejects a field it does not know.
const fields = new Set(
	["description", "systemPrompt", "systemPromptMode", "inheritProjectContext", "model", "thinking", "tools", "skills"],
);
eventBus.on("pi-subagents:runtime-agent-register:v1", (request) => {
	assert.deepEqual(Object.keys(request.definition).filter((key) => !fields.has(key)), [], request.name);
	roles.set(request.name, request.definition);
	request.result = { ok: true, registration: { dispose() {} } };
});
// Only a plain `claude-<family>-<version>` from Anthropic counts, and 5.10 is newer than 5.9.
const catalog = [
	["anthropic", "claude-opus-5-9"],
	["anthropic", "claude-opus-5-10"],
	["anthropic", "claude-opus-4-20250514"],
	["anthropic", "claude-opus-7-preview"],
	["another-provider", "claude-opus-8"],
	["anthropic", "claude-sonnet-5-6"],
	["anthropic", "claude-sonnet-6"],
	["anthropic", "claude-haiku-5-5"],
].map(([provider, id]) => ({ provider, id }));
const newest = { opus: "claude-opus-5-10", sonnet: "claude-sonnet-6", haiku: "claude-haiku-5-5" };

try {
	writeFileSync(join(agentDir, "settings.json"), JSON.stringify({ packages: [root] }));
	const loader = new DefaultResourceLoader({ cwd: agentDir, agentDir, eventBus });
	await loader.reload();

	const { extensions, errors } = loader.getExtensions();
	assert.deepEqual(errors, []);
	assert.equal(extensions.length, 1);

	const { skills, diagnostics } = loader.getSkills();
	const ours = skills.filter((skill) => skill.filePath.startsWith(root)).map((skill) => skill.name).sort();
	const listed = JSON.parse(readFileSync(join(root, ".claude-plugin/plugin.json"), "utf8")).skills;
	assert.deepEqual(diagnostics.filter((item) => item.path?.startsWith(root)), []);
	assert.deepEqual(ours, listed.map((path) => basename(path)).sort());

	for (const handler of extensions[0].handlers.get("session_start") ?? []) {
		await handler({ type: "session_start" }, { modelRegistry: { getAll: () => catalog } });
	}
	const files = readdirSync(join(root, "pi/agents"));
	assert.deepEqual([...roles.keys()].sort(), files.map((file) => `hengliuu-skills.${basename(file, ".md")}`).sort());
	for (const file of files) {
		const family = /^model: (.+)$/m.exec(readFileSync(join(root, "pi/agents", file), "utf8"))[1];
		assert.equal(roles.get(`hengliuu-skills.${basename(file, ".md")}`).model, `anthropic/${newest[family]}`, file);
	}
	const reviewer = roles.get("hengliuu-skills.reviewer");
	assert.deepEqual(reviewer.tools, ["read", "grep", "find", "ls", "bash"]);
	assert.deepEqual(reviewer.skills, ["role-reviewer", "karpathy-guidelines"]);
	assert.equal(reviewer.thinking, "high");

	console.log(`pi ${VERSION}: 1 extension, ${ours.length} skills and ${roles.size} roles load`);
} finally {
	rmSync(agentDir, { recursive: true, force: true });
}
