import type { Env as WorkerEnv } from "../src/env";

declare global {
  namespace Cloudflare {
    // The bindings the test runtime provides are the Worker's own.
    interface Env extends WorkerEnv {}
  }
}
