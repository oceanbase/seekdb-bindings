import { execFileSync } from "node:child_process";
import { readFileSync } from "node:fs";

function readJson(url) {
  return JSON.parse(readFileSync(url, "utf8"));
}

export const SUPPORTED_PLATFORMS = Object.freeze(
  readJson(new URL("./platforms.json", import.meta.url)),
);

function readOwnManifest() {
  try {
    return readJson(new URL("../package.json", import.meta.url));
  } catch {
    return {};
  }
}

export function detectGlibcVersion(getReport = () => process.report?.getReport?.()) {
  try {
    const report = getReport();
    const version = report?.header?.glibcVersionRuntime;
    return typeof version === "string" && version.length > 0 ? version : null;
  } catch {
    return null;
  }
}

export function detectRosetta({
  platform = process.platform,
  arch = process.arch,
  exec = execFileSync,
} = {}) {
  if (platform !== "darwin" || arch !== "x64") {
    return false;
  }
  try {
    const output = exec("sysctl", ["-in", "sysctl.proc_translated"], {
      encoding: "utf8",
      timeout: 1000,
      stdio: ["ignore", "pipe", "ignore"],
    }).trim();
    if (output === "1") return true;
    if (output === "0") return false;
    return null;
  } catch {
    return null;
  }
}

export function formatSupportedPlatforms(platforms = SUPPORTED_PLATFORMS) {
  return platforms.map((item) => item.label).join(", ");
}

export function formatRuntime({ platform, arch, glibcVersion }) {
  if (platform === "linux") {
    return glibcVersion
      ? `${platform}/${arch} (glibc ${glibcVersion})`
      : `${platform}/${arch} (non-glibc / musl)`;
  }
  return `${platform}/${arch}`;
}

function createDiagnosticError(message, code, cause) {
  const error = cause !== undefined ? new Error(message, { cause }) : new Error(message);
  error.code = code;
  return error;
}

export function resolvePlatformPackage(options = {}) {
  const manifest = options.manifest ?? readOwnManifest();
  const packageName = options.packageName ?? manifest.name ?? "@oceanbase/seekdb-node";
  const packageVersion = options.packageVersion ?? manifest.version ?? "unknown";
  const optionalDependencies = options.optionalDependencies ?? manifest.optionalDependencies ?? {};
  const platforms = options.platforms ?? SUPPORTED_PLATFORMS;
  const platform = options.platform ?? process.platform;
  const arch = options.arch ?? process.arch;
  const nodeVersion = options.nodeVersion ?? process.version;
  const glibcVersion = platform === "linux"
    ? (options.glibcVersion !== undefined ? options.glibcVersion : detectGlibcVersion(options.getReport))
    : null;
  const runtime = formatRuntime({ platform, arch, glibcVersion });
  const supported = formatSupportedPlatforms(platforms);

  const entry = platforms.find((item) => item.platform === platform && item.arch === arch);
  if (!entry) {
    let guidance;
    if (platform === "darwin" && arch === "x64") {
      const isRosetta = options.isRosetta !== undefined
        ? options.isRosetta
        : detectRosetta({ platform, arch, exec: options.exec });
      if (isRosetta === true) {
        guidance =
          "This release does not include an Intel Mac (darwin/x64) runtime. " +
          "This process is running x64 Node.js under Rosetta on Apple Silicon; " +
          "install native arm64 Node.js and reinstall dependencies.";
      } else if (isRosetta === false) {
        guidance =
          "This release does not include an Intel Mac (darwin/x64) runtime; " +
          "an Apple Silicon Mac (darwin/arm64) or another supported platform is required.";
      } else {
        guidance =
          "This release does not include an Intel Mac (darwin/x64) runtime. " +
          "If you are on Apple Silicon running x64 Node.js under Rosetta, " +
          "switch to native arm64 Node.js and reinstall dependencies.";
      }
    } else {
      guidance = "Use one of the supported OS/architecture combinations listed above.";
    }

    throw createDiagnosticError(
      `Unsupported platform for ${packageName}@${packageVersion} (Node.js ${nodeVersion}): ` +
      `detected ${runtime}. ` +
      `Supported platforms for this release: ${supported}. ` +
      guidance,
      "SEEKDB_UNSUPPORTED_PLATFORM",
    );
  }

  if (entry.libc === "glibc" && !glibcVersion) {
    throw createDiagnosticError(
      `Unsupported Linux libc for ${packageName}@${packageVersion} (Node.js ${nodeVersion}): ` +
      `detected ${runtime}, but ${entry.package} requires glibc (musl/Alpine is not supported). ` +
      `Supported platforms for this release: ${supported}. ` +
      "Use a glibc-based Linux distribution (glibc 2.28 or newer).",
      "SEEKDB_UNSUPPORTED_LIBC",
    );
  }

  const expectedVersion = optionalDependencies[entry.package] ?? packageVersion;
  return {
    entry,
    expectedVersion,
    runtime,
    supported,
    packageName,
    packageVersion,
    nodeVersion,
  };
}

function isModuleNotFoundError(error) {
  return Boolean(
    error &&
    typeof error === "object" &&
    (error.code === "ERR_MODULE_NOT_FOUND" || error.code === "MODULE_NOT_FOUND"),
  );
}

export async function loadPlatformBinding(options = {}) {
  const resolved = resolvePlatformPackage(options);
  const {
    entry,
    expectedVersion,
    runtime,
    supported,
    packageName,
    packageVersion,
    nodeVersion,
  } = resolved;
  const resolvePackage = options.resolvePackage ?? ((specifier) => import.meta.resolve(specifier));
  const importPackage = options.importPackage ?? ((specifier) => import(specifier));

  let moduleSpecifier;
  try {
    moduleSpecifier = resolvePackage(entry.package);
  } catch (error) {
    if (isModuleNotFoundError(error)) {
      throw createDiagnosticError(
        `Missing native runtime package ${entry.package}@${expectedVersion} for ` +
        `${packageName}@${packageVersion} (Node.js ${nodeVersion}) on ${runtime}. ` +
        `${packageName} installs platform binaries through optionalDependencies; ` +
        "reinstall dependencies with optional dependencies enabled (do not pass --omit=optional or --no-optional) " +
        "and avoid copying node_modules across different operating systems or CPU architectures. " +
        `Supported platforms for this release: ${supported}.`,
        "SEEKDB_MISSING_NATIVE_PACKAGE",
        error,
      );
    }
    const detail = error instanceof Error ? error.message : String(error);
    throw createDiagnosticError(
      `Failed to resolve native runtime package ${entry.package}@${expectedVersion} for ` +
      `${packageName}@${packageVersion} (Node.js ${nodeVersion}) on ${runtime}: ${detail}`,
      "SEEKDB_NATIVE_LOAD_FAILED",
      error,
    );
  }

  try {
    return await importPackage(moduleSpecifier);
  } catch (error) {
    const detail = error instanceof Error ? error.message : String(error);
    throw createDiagnosticError(
      `Failed to load installed native runtime package ${entry.package}@${expectedVersion} for ` +
      `${packageName}@${packageVersion} (Node.js ${nodeVersion}) on ${runtime}: ${detail}. ` +
      "The platform package is present, which indicates a native runtime/loader incompatibility " +
      "or corrupted installation; reinstall dependencies for this host and inspect the error cause.",
      "SEEKDB_NATIVE_LOAD_FAILED",
      error,
    );
  }
}
