import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import { describe, expect, it } from "vitest";

const ROOT = resolve(__dirname, "../..");

const PAIRS: ReadonlyArray<[npmPkg: string, crate: string]> = [
  ["@tauri-apps/api", "tauri"],
  ["@tauri-apps/plugin-dialog", "tauri-plugin-dialog"],
  ["@tauri-apps/plugin-notification", "tauri-plugin-notification"],
  ["@tauri-apps/plugin-process", "tauri-plugin-process"],
  ["@tauri-apps/plugin-shell", "tauri-plugin-shell"],
  ["@tauri-apps/plugin-stronghold", "tauri-plugin-stronghold"],
  ["@tauri-apps/plugin-updater", "tauri-plugin-updater"],
];

function majorMinor(version: string): string {
  const match = version.match(/(\d+\.\d+)/);
  if (!match) {
    throw new Error(`Could not extract major.minor from ${version}`);
  }
  return match[1];
}

function cargoCrateVersions(cargoToml: string, crate: string): string[] {
  const escaped = crate.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
  const pattern = new RegExp(
    `^\\s*${escaped}\\s*=\\s*(?:"([^"]+)"|\\{[^}]*\\bversion\\s*=\\s*"([^"]+)"[^}]*\\})`,
    "gm",
  );
  const versions: string[] = [];
  for (const match of cargoToml.matchAll(pattern)) {
    versions.push(match[1] ?? match[2]);
  }
  return versions;
}

describe("Tauri npm and Rust crate versions", () => {
  const pkg = JSON.parse(readFileSync(resolve(ROOT, "package.json"), "utf8"));
  const lock = JSON.parse(readFileSync(resolve(ROOT, "package-lock.json"), "utf8"));
  const cargoToml = readFileSync(resolve(ROOT, "src-tauri/Cargo.toml"), "utf8");

  it.each(PAIRS)(
    "%s matches %s major.minor and Cargo.toml pins its minor with ~",
    (npmPkg, crate) => {
      const declaredNpm: string | undefined = pkg.dependencies?.[npmPkg];
      const lockedNpm: string | undefined = lock.packages?.[`node_modules/${npmPkg}`]?.version;
      const crateSpecs = cargoCrateVersions(cargoToml, crate);

      expect(declaredNpm, `${npmPkg} missing in package.json`).toBeTruthy();
      expect(lockedNpm, `${npmPkg} missing in package-lock.json`).toBeTruthy();
      expect(crateSpecs.length, `${crate} missing in src-tauri/Cargo.toml`).toBeGreaterThan(0);

      const expectedMinor = majorMinor(lockedNpm!);
      expect(majorMinor(declaredNpm!)).toBe(expectedMinor);

      for (const spec of crateSpecs) {
        expect(spec, `${crate} must use tilde (~) minor pin in Cargo.toml`).toMatch(/^~\d+\.\d+\.\d+/);
        expect(majorMinor(spec)).toBe(expectedMinor);
      }
    },
  );
});
