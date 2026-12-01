/**
 * Every action is pinned to one version across the workflows (#456).
 *
 * `dry-run-sql` was added while Dependabot's `actions` group was moving every
 * other job to v7, and it reached main with checkout@v4 and setup-node@v4 (and
 * supabase/setup-cli@v1 next to two v3 jobs). Nothing failed, so nothing said
 * so. Dependabot would later have raised it as a cross-major bump with no
 * visible reason why that one job differed. This test makes the drift a red
 * check instead.
 *
 *   node --test scripts/ci/workflow-action-versions.test.mjs
 */

import assert from "node:assert/strict";
import { readdirSync, readFileSync } from "node:fs";
import { join, resolve } from "node:path";
import { describe, it } from "node:test";

const WORKFLOWS = resolve(import.meta.dirname, "../../.github/workflows");

/** `uses: owner/repo@ref` lines, with where each one is. Local (`./`) and docker refs carry no version to compare. */
function actionRefs(text, file) {
  const refs = [];
  text.split("\n").forEach((line, index) => {
    const match = line.match(/^\s*(?:-\s+)?uses:\s*["']?([^\s"'#]+)["']?/);
    if (!match) return;
    const ref = match[1];
    if (ref.startsWith("./") || ref.startsWith("docker://")) return;
    const at = ref.lastIndexOf("@");
    if (at <= 0) return;
    refs.push({ action: ref.slice(0, at), version: ref.slice(at + 1), where: `${file}:${index + 1}` });
  });
  return refs;
}

/** action → version → places it is used, for every action used at more than one version. */
function mixedVersions(refs) {
  const byAction = new Map();
  for (const { action, version, where } of refs) {
    if (!byAction.has(action)) byAction.set(action, new Map());
    const versions = byAction.get(action);
    if (!versions.has(version)) versions.set(version, []);
    versions.get(version).push(where);
  }
  return [...byAction].filter(([, versions]) => versions.size > 1);
}

describe("workflow action versions", () => {
  it("finds the uses: lines it is meant to read", () => {
    const refs = actionRefs(
      [
        "      - uses: actions/checkout@v7",
        "        uses: supabase/setup-cli@v3",
        "        uses: ./local-action",
        "        uses: docker://alpine:3",
        "        # uses: actions/checkout@v1",
      ].join("\n"),
      "x.yml",
    );
    assert.deepEqual(
      refs.map((ref) => `${ref.action}@${ref.version}`),
      ["actions/checkout@v7", "supabase/setup-cli@v3"],
    );
  });

  it("reports an action used at two versions", () => {
    const refs = actionRefs("- uses: actions/checkout@v7\n- uses: actions/checkout@v4\n", "x.yml");
    const mixed = mixedVersions(refs);
    assert.equal(mixed.length, 1);
    assert.equal(mixed[0][0], "actions/checkout");
  });

  it("pins each action in .github/workflows to a single version", () => {
    const files = readdirSync(WORKFLOWS).filter((name) => /\.ya?ml$/.test(name));
    assert.ok(files.length > 0, "no workflow files found");
    const refs = files.flatMap((name) =>
      actionRefs(readFileSync(join(WORKFLOWS, name), "utf8"), `.github/workflows/${name}`),
    );
    assert.ok(refs.length > 0, "no uses: lines found; the parser no longer matches the workflows");

    const mixed = mixedVersions(refs);
    const report = mixed
      .map(([action, versions]) =>
        [...versions].map(([version, places]) => `${action}@${version}: ${places.join(", ")}`).join("\n"),
      )
      .join("\n\n");
    assert.equal(mixed.length, 0, `actions pinned to more than one version:\n${report}`);
  });
});
