import { createRequire } from "node:module";
import { existsSync, readFileSync } from "node:fs";
import { dirname, resolve } from "node:path";
import { fileURLToPath } from "node:url";

export interface OpenOptions {
  /** seekdb server parameters. Ordinary parameters apply on first initialization. */
  parameters?: Readonly<Record<string, string>>;
}

export type ConnectionOptions =
  | { transport: "tcp"; user: string; host: string; port: number }
  | { transport: "unix_socket"; user: string; unixSocket: string }
  | { transport: "named_pipe"; user: string; namedPipe: string };

interface NativeBinding {
  open(dbDir: string, parameters: string[]): Promise<object>;
  connectionOptions(handle: object): ConnectionOptions;
  close(handle: object): void;
}

const require = createRequire(import.meta.url);
const nativeDir = resolve(dirname(fileURLToPath(import.meta.url)), "native");
let native: NativeBinding | undefined;

function loadNative(): NativeBinding {
  if (native === undefined) {
    const platformFile = resolve(nativeDir, "platform.json");
    let builtFor: {
      platform: string;
      arch: string;
      libc?: string;
      minimumGlibc?: string;
    };
    try {
      builtFor = JSON.parse(readFileSync(platformFile, "utf8")) as {
        platform: string;
        arch: string;
        libc?: string;
        minimumGlibc?: string;
      };
    } catch (error) {
      const detail = error instanceof Error ? error.message : String(error);
      throw new Error(
        `Failed to read seekdb native platform metadata at ${platformFile} ` +
        `on ${process.platform}/${process.arch} (Node.js ${process.version}): ${detail}. ` +
        "Reinstall @oceanbase/seekdb-node for this host.",
        { cause: error },
      );
    }
    if (builtFor.platform !== process.platform || builtFor.arch !== process.arch) {
      throw new Error(
        `seekdb native files target ${builtFor.platform}/${builtFor.arch}, ` +
        `but this runtime is ${process.platform}/${process.arch} (Node.js ${process.version}). ` +
        "Avoid copying node_modules across platforms and reinstall @oceanbase/seekdb-node for this host.",
      );
    }
    if (builtFor.libc === "glibc") {
      const report = process.report?.getReport?.() as
        | { header?: { glibcVersionRuntime?: string } }
        | undefined;
      if (!report?.header?.glibcVersionRuntime) {
        const minGlibc = builtFor.minimumGlibc ? ` (>= ${builtFor.minimumGlibc})` : "";
        throw new Error(
          `This seekdb native package requires glibc${minGlibc} on ${process.platform}/${process.arch} ` +
          `(Node.js ${process.version}); musl/Alpine is not supported.`,
        );
      }
    }
    const packagedAddon = resolve(nativeDir, "bin", "seekdb_native.node");
    const addonPath = existsSync(packagedAddon)
      ? packagedAddon
      : resolve(nativeDir, "seekdb_native.node");
    try {
      native = require(addonPath) as NativeBinding;
    } catch (error) {
      const detail = error instanceof Error ? error.message : String(error);
      const wrapped = new Error(
        `Failed to load seekdb native addon at ${addonPath} on ${process.platform}/${process.arch} ` +
        `(Node.js ${process.version}): ${detail}`,
        { cause: error },
      ) as Error & { code?: string };
      if (error && typeof error === "object" && "code" in error && typeof error.code === "string") {
        wrapped.code = error.code;
      }
      throw wrapped;
    }
  }
  return native;
}

/** A failure reported by libseekdb. */
export class seekdbError extends Error {
  readonly returnCode: number;

  constructor(message: string, returnCode: number, options?: ErrorOptions) {
    super(message, options);
    this.name = "seekdbError";
    this.returnCode = returnCode;
  }
}

function parameterPairs(options?: OpenOptions): string[] {
  if (options === undefined) return [];
  if (options === null || typeof options !== "object") {
    throw new TypeError("options must be an object");
  }
  const parameters = options.parameters;
  if (parameters === undefined) return [];
  if (parameters === null || typeof parameters !== "object" || Array.isArray(parameters)) {
    throw new TypeError("parameters must be a record of string values");
  }
  const pairs: string[] = [];
  for (const [key, value] of Object.entries(parameters)) {
    if (!key || typeof value !== "string") {
      throw new TypeError("parameter keys must be nonempty and values must be strings");
    }
    pairs.push(key, value);
  }
  return pairs;
}

/** An open, local seekdb runtime. Close SQL clients before closing this handle. */
export class seekdb {
  readonly dbDir: string;
  #handle: object | undefined;

  private constructor(dbDir: string, handle: object) {
    this.dbDir = dbDir;
    this.#handle = handle;
  }

  /** Validate this package for the current runtime and load its native addon. */
  static checkPlatform(): void {
    loadNative();
  }

  static async open(dbDir: string, options?: OpenOptions): Promise<seekdb> {
    if (typeof dbDir !== "string" || dbDir.length === 0) {
      throw new TypeError("dbDir must be a nonempty string");
    }
    const pairs = parameterPairs(options);
    const normalized = resolve(dbDir);
    try {
      const handle = await loadNative().open(normalized, pairs);
      return new seekdb(normalized, handle);
    } catch (error) {
      if (error instanceof Error && "returnCode" in error &&
          typeof error.returnCode === "number") {
        throw new seekdbError(error.message, error.returnCode, { cause: error });
      }
      throw error;
    }
  }

  get closed(): boolean {
    return this.#handle === undefined;
  }

  connectionOptions(): ConnectionOptions {
    if (this.#handle === undefined) {
      throw new Error("seekdb is closed");
    }
    return loadNative().connectionOptions(this.#handle);
  }

  close(): void {
    if (this.#handle !== undefined) {
      loadNative().close(this.#handle);
      this.#handle = undefined;
    }
  }
}
