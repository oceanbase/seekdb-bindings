// The platform packages contain the original tested JS API, addon and runtime.
import { loadPlatformBinding } from "./runtime-diagnostics.mjs";

const implementation = await loadPlatformBinding();

export const seekdb = implementation.seekdb;
export const seekdbError = implementation.seekdbError;
