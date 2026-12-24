import assert from "node:assert/strict";
import { copyFileSync, mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import test from "node:test";
import { pathToFileURL } from "node:url";

import {
  SUPPORTED_PLATFORMS,
  detectGlibcVersion,
  detectRosetta,
  loadPlatformBinding,
  resolvePlatformPackage,
} from "../src/runtime-diagnostics.mjs";

const SAMPLE_MANIFEST = {
  name: "@oceanbase/seekdb-node",
  version: "1.4.2",
  optionalDependencies: Object.fromEntries(
    SUPPORTED_PLATFORMS.map((item) => [item.package, "1.4.2"]),
  ),
};

test("shared support matrix stays in sync with README", () => {
  const readme = readFileSync(new URL("../README.md", import.meta.url), "utf8");
  assert.deepEqual(
    SUPPORTED_PLATFORMS.map((item) => `${item.platform}/${item.arch}`),
    ["linux/x64", "linux/arm64", "darwin/arm64", "win32/x64"],
  );
  for (const item of SUPPORTED_PLATFORMS) {
    assert.ok(readme.includes(item.package), `README should list ${item.package}`);
  }
});

test("darwin/x64 on an Intel Mac reports unsupported Intel runtime without Rosetta-only advice", () => {
  const isRosetta = detectRosetta({
    platform: "darwin",
    arch: "x64",
    exec: () => "0\n",
  });
  assert.equal(isRosetta, false);

  assert.throws(
    () =>
      resolvePlatformPackage({
        manifest: SAMPLE_MANIFEST,
        platform: "darwin",
        arch: "x64",
        nodeVersion: "v22.14.0",
        isRosetta,
      }),
    (error) => {
      assert.equal(error.code, "SEEKDB_UNSUPPORTED_PLATFORM");
      assert.match(error.message, /@oceanbase\/seekdb-node@1\.4\.2/);
      assert.match(error.message, /Node\.js v22\.14\.0/);
      assert.match(error.message, /darwin\/x64/);
      assert.match(error.message, /does not include an Intel Mac \(darwin\/x64\) runtime/);
      assert.match(error.message, /Linux x64 \(glibc 2\.28\+\)/);
      assert.match(error.message, /macOS arm64 \(Apple Silicon\)/);
      assert.doesNotMatch(error.message, /under Rosetta/i);
      return true;
    },
  );
});

test("darwin/x64 under Rosetta advises switching to native arm64 Node.js", () => {
  const isRosetta = detectRosetta({
    platform: "darwin",
    arch: "x64",
    exec: () => "1\n",
  });
  assert.equal(isRosetta, true);

  assert.throws(
    () =>
      resolvePlatformPackage({
        manifest: SAMPLE_MANIFEST,
        platform: "darwin",
        arch: "x64",
        nodeVersion: "v24.0.0",
        isRosetta,
      }),
    (error) => {
      assert.equal(error.code, "SEEKDB_UNSUPPORTED_PLATFORM");
      assert.match(error.message, /running x64 Node\.js under Rosetta on Apple Silicon/);
      assert.match(error.message, /install native arm64 Node\.js and reinstall dependencies/);
      return true;
    },
  );
});

test("darwin/x64 falls back to conditional Rosetta guidance when sysctl is unavailable", () => {
  const isRosetta = detectRosetta({
    platform: "darwin",
    arch: "x64",
    exec: () => {
      throw new Error("sysctl ENOENT");
    },
  });
  assert.equal(isRosetta, null);

  assert.throws(
    () =>
      resolvePlatformPackage({
        manifest: SAMPLE_MANIFEST,
        platform: "darwin",
        arch: "x64",
        nodeVersion: "v22.14.0",
        isRosetta,
      }),
    (error) => {
      assert.equal(error.code, "SEEKDB_UNSUPPORTED_PLATFORM");
      assert.match(error.message, /does not include an Intel Mac \(darwin\/x64\) runtime/);
      assert.match(error.message, /If you are on Apple Silicon running x64 Node\.js under Rosetta/);
      return true;
    },
  );
});

test("other unsupported OS/architecture pairs report the release support matrix", () => {
  assert.throws(
    () =>
      resolvePlatformPackage({
        manifest: SAMPLE_MANIFEST,
        platform: "win32",
        arch: "arm64",
        nodeVersion: "v22.14.0",
      }),
    (error) => {
      assert.equal(error.code, "SEEKDB_UNSUPPORTED_PLATFORM");
      assert.match(error.message, /win32\/arm64/);
      assert.match(error.message, /Windows x64/);
      assert.doesNotMatch(error.message, /Rosetta/i);
      return true;
    },
  );
});

test("Linux musl/Alpine is diagnosed separately from unsupported OS/architecture", () => {
  assert.equal(detectGlibcVersion(() => ({ header: {} })), null);
  assert.equal(detectGlibcVersion(() => ({ header: { glibcVersionRuntime: "2.35" } })), "2.35");

  for (const arch of ["x64", "arm64"]) {
    assert.throws(
      () =>
        resolvePlatformPackage({
          manifest: SAMPLE_MANIFEST,
          platform: "linux",
          arch,
          nodeVersion: "v22.14.0",
          getReport: () => ({ header: {} }),
        }),
      (error) => {
        assert.equal(error.code, "SEEKDB_UNSUPPORTED_LIBC");
        assert.match(error.message, /@oceanbase\/seekdb-node@1\.4\.2/);
        assert.match(error.message, new RegExp(`linux/${arch} \\(non-glibc / musl\\)`));
        assert.match(error.message, /musl\/Alpine is not supported/);
        assert.match(error.message, /glibc 2\.28/);
        return true;
      },
    );
  }
});

test("missing supported platform package names the required package and optionalDependencies", async () => {
  const cause = Object.assign(new Error("Cannot find package '@oceanbase/seekdb-node-darwin-arm64'"), {
    code: "ERR_MODULE_NOT_FOUND",
  });
  await assert.rejects(
    loadPlatformBinding({
      manifest: SAMPLE_MANIFEST,
      platform: "darwin",
      arch: "arm64",
      nodeVersion: "v22.14.0",
      resolvePackage: () => {
        throw cause;
      },
    }),
    (error) => {
      assert.equal(error.code, "SEEKDB_MISSING_NATIVE_PACKAGE");
      assert.equal(error.cause, cause);
      assert.match(error.message, /@oceanbase\/seekdb-node-darwin-arm64@1\.4\.2/);
      assert.match(error.message, /optionalDependencies/);
      assert.match(error.message, /--omit=optional/);
      assert.match(error.message, /copying node_modules across/);
      return true;
    },
  );
});

test("installed platform package load failure is distinguished from missing optional package", async () => {
  const dlopenError = new Error("dlopen(seekdb_native.node): symbol not found");
  await assert.rejects(
    loadPlatformBinding({
      manifest: SAMPLE_MANIFEST,
      platform: "linux",
      arch: "x64",
      glibcVersion: "2.35",
      nodeVersion: "v24.1.0",
      resolvePackage: () => "file:///node_modules/@oceanbase/seekdb-node-linux-x64-gnu/dist/index.js",
      importPackage: async () => {
        throw dlopenError;
      },
    }),
    (error) => {
      assert.equal(error.code, "SEEKDB_NATIVE_LOAD_FAILED");
      assert.equal(error.cause, dlopenError);
      assert.match(error.message, /@oceanbase\/seekdb-node-linux-x64-gnu@1\.4\.2/);
      assert.match(error.message, /linux\/x64 \(glibc 2\.35\)/);
      assert.match(error.message, /dlopen\(seekdb_native\.node\): symbol not found/);
      assert.doesNotMatch(error.message, /--omit=optional/);
      return true;
    },
  );
});

test("packaged npm-entry distinguishes missing, failing, and healthy platform packages", async (t) => {
  const hostEntry = SUPPORTED_PLATFORMS.find(
    (item) => item.platform === process.platform && item.arch === process.arch,
  );
  if (!hostEntry || (hostEntry.libc === "glibc" && !detectGlibcVersion())) {
    t.skip(`Host ${process.platform}/${process.arch} is not a supported native target`);
    return;
  }

  function stageCommonPackage(root) {
    const pkgRoot = join(root, "node_modules/@oceanbase/seekdb-node");
    const distDir = join(pkgRoot, "dist");
    mkdirSync(distDir, { recursive: true });
    writeFileSync(
      join(pkgRoot, "package.json"),
      JSON.stringify({
        name: "@oceanbase/seekdb-node",
        version: "1.4.2",
        type: "module",
        exports: { ".": { import: "./dist/index.js" } },
        optionalDependencies: { [hostEntry.package]: "1.4.2" },
      }),
    );
    copyFileSync(new URL("../src/npm-entry.mjs", import.meta.url), join(distDir, "index.js"));
    copyFileSync(
      new URL("../src/runtime-diagnostics.mjs", import.meta.url),
      join(distDir, "runtime-diagnostics.mjs"),
    );
    copyFileSync(
      new URL("../src/platforms.json", import.meta.url),
      join(distDir, "platforms.json"),
    );
    return join(distDir, "index.js");
  }

  function stagePlatformStub(root, indexBody) {
    const platformRoot = join(root, "node_modules", ...hostEntry.package.split("/"));
    mkdirSync(join(platformRoot, "dist"), { recursive: true });
    writeFileSync(
      join(platformRoot, "package.json"),
      JSON.stringify({
        name: hostEntry.package,
        version: "1.4.2",
        type: "module",
        exports: { ".": { import: "./dist/index.js" } },
      }),
    );
    writeFileSync(join(platformRoot, "dist/index.js"), indexBody);
  }

  // 1. Missing optional package.
  const missingRoot = mkdtempSync(join(tmpdir(), "seekdb-diag-missing-"));
  t.after(() => rmSync(missingRoot, { recursive: true, force: true }));
  const missingEntry = stageCommonPackage(missingRoot);
  await assert.rejects(
    import(pathToFileURL(missingEntry).href),
    (error) => {
      assert.equal(error.code, "SEEKDB_MISSING_NATIVE_PACKAGE");
      assert.ok(error.message.includes(`${hostEntry.package}@1.4.2`));
      return true;
    },
  );

  // 2. Installed package that fails on load.
  const brokenRoot = mkdtempSync(join(tmpdir(), "seekdb-diag-broken-"));
  t.after(() => rmSync(brokenRoot, { recursive: true, force: true }));
  const brokenEntry = stageCommonPackage(brokenRoot);
  stagePlatformStub(brokenRoot, 'throw new Error("simulated native loader failure");\n');
  await assert.rejects(
    import(pathToFileURL(brokenEntry).href),
    (error) => {
      assert.equal(error.code, "SEEKDB_NATIVE_LOAD_FAILED");
      assert.match(error.message, /simulated native loader failure/);
      assert.match(error.cause?.message ?? "", /simulated native loader failure/);
      return true;
    },
  );

  // 3. Healthy installed package.
  const okRoot = mkdtempSync(join(tmpdir(), "seekdb-diag-ok-"));
  t.after(() => rmSync(okRoot, { recursive: true, force: true }));
  const okEntry = stageCommonPackage(okRoot);
  stagePlatformStub(
    okRoot,
    "export class seekdb {} export class seekdbError extends Error {}\n",
  );
  const loaded = await import(pathToFileURL(okEntry).href);
  assert.equal(typeof loaded.seekdb, "function");
  assert.equal(typeof loaded.seekdbError, "function");
});
