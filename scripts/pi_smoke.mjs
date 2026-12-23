// Loads this package the way pi does, in a throwaway config folder, and fails on anything pi would
// only print as a startup warning.
import assert from "node:assert/strict";
import { mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { basename, join, resolve } from "node:path";
import { DefaultResourceLoader, VERSION } from "@earendil-works/pi-coding-agent";

const root = resolve(import.meta.dirname, "..");
const agentDir = mkdtempSync(join(tmpdir(), "hengliuu-skills-"));
// Pi also reads ~/.agents/skills, where a copy of these skills would win and hide ours.
process.env.HOME = agentDir;

try {
	writeFileSync(join(agentDir, "settings.json"), JSON.stringify({ packages: [root] }));
	const loader = new DefaultResourceLoader({ cwd: agentDir, agentDir });
	await loader.reload();

	const { extensions, errors } = loader.getExtensions();
	assert.deepEqual(errors, []);
	assert.equal(extensions.length, 1);

	const { skills, diagnostics } = loader.getSkills();
	const ours = skills.filter((skill) => skill.filePath.startsWith(root)).map((skill) => skill.name).sort();
	const listed = JSON.parse(readFileSync(join(root, ".claude-plugin/plugin.json"), "utf8")).skills;
	assert.deepEqual(diagnostics.filter((item) => item.path?.startsWith(root)), []);
	assert.deepEqual(ours, listed.map((path) => basename(path)).sort());

	console.log(`pi ${VERSION}: 1 extension and ${ours.length} skills load`);
} finally {
	rmSync(agentDir, { recursive: true, force: true });
}
