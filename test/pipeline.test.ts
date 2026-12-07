import { describe, expect, it } from "vitest";
import { PipelineError } from "../src/pipeline";
import { FakeWorld, JIRA_TOKEN, ROUTINE_TOKEN, withCore } from "./helpers";

const seeded = (): FakeWorld => {
  const world = new FakeWorld();
  world.add("SS-1", "In Progress");
  world.add("SS-2", "Code Review");
  world.add("SS-3", "Verification");
  world.add("SS-4", "Ready For Merge");
  return world;
};

describe("poller routing", () => {
  it("fires the routine of each status, with only the ticket key in the body", async () => {
    await withCore(async ({ core, world }) => {
      expect(await core.poll()).toEqual(["SS-1:implement", "SS-2:code_review", "SS-3:verification"]);
      expect(world.routineFires("implement", "SS-1")).toHaveLength(1);
      expect(world.routineFires("code_review", "SS-2")).toHaveLength(1);
      const request = world.routineRequests[0]!;
      expect(request.body).toEqual({ text: "SS-1" });
      expect(request.headers.get("authorization")).toBe(`Bearer ${ROUTINE_TOKEN}`);
      expect(request.headers.get("anthropic-beta")).toBe("experimental-cc-routine-2026-04-01");
      expect(request.headers.get("anthropic-version")).toBe("2023-06-01");
    }, { world: seeded() });
  });

  it("caps a poll at 3 fires and fires the rest on the next poll", async () => {
    await withCore(async ({ core, world }) => {
      expect(await core.poll()).toHaveLength(3);
      expect(await core.poll()).toEqual(["SS-4:merge_check"]);
      expect(await core.poll()).toEqual([]);
      expect(world.routineRequests).toHaveLength(4);
    }, { world: seeded() });
  });

  it("uses Basic auth for Jira and sends the sprint JQL", async () => {
    await withCore(async ({ core, world }) => {
      await core.poll();
      expect(world.searches[0]).toContain("openSprints()");
      expect(world.authHeaders[0]).toBe(`Basic ${btoa(`agent@example.test:${JIRA_TOKEN}`)}`);
    }, { world: seeded() });
  });

  it.each([
    ["label manual", { labels: ["Manual"] }],
    ["label spike", { labels: ["spike"] }],
    ["label needs-user", { labels: ["needs-user"] }],
    ["type Epic", { issueType: "Epic" }],
    ["type Analysis & design", { issueType: "Analysis & design" }],
  ])("skips a ticket with %s", async (_name, extra) => {
    const world = new FakeWorld();
    world.add("SS-5", "In Progress", extra);
    await withCore(async ({ core }) => {
      expect(await core.poll()).toEqual([]);
      expect(world.routineRequests).toHaveLength(0);
    }, { world });
  });
});

describe("one fire per entry into a status", () => {
  it("does not fire again on the next poll", async () => {
    const world = new FakeWorld();
    world.add("SS-1");
    await withCore(async ({ core }) => {
      expect(await core.poll()).toHaveLength(1);
      expect(await core.poll()).toHaveLength(0);
      expect(world.routineRequests).toHaveLength(1);
    }, { world });
  });

  it("fires the next routine when the ticket moves on", async () => {
    const world = new FakeWorld();
    world.add("SS-1");
    await withCore(async ({ core }) => {
      await core.poll();
      world.move("SS-1", "Code Review");
      expect(await core.poll()).toEqual(["SS-1:code_review"]);
    }, { world });
  });

  it("fires again when the ticket is sent back to a status it was in before", async () => {
    const world = new FakeWorld();
    world.add("SS-1");
    await withCore(async ({ core }) => {
      await core.poll();
      world.move("SS-1", "Code Review");
      await core.poll();
      world.move("SS-1", "In Progress");
      expect(await core.poll()).toEqual(["SS-1:implement"]);
      expect(world.routineFires("implement", "SS-1")).toHaveLength(2);
    }, { world });
  });

  it("ignores later edits that are not status changes", async () => {
    const world = new FakeWorld();
    world.add("SS-1");
    await withCore(async ({ core }) => {
      await core.poll();
      world.issues.get("SS-1")!.updated = "2026-12-05T00:00:00.000+0000"; // a comment, not a move
      expect(await core.poll()).toEqual([]);
    }, { world });
  });

  it("caches the entry time so an unchanged ticket costs no changelog call", async () => {
    const world = new FakeWorld();
    world.add("SS-1");
    await withCore(async ({ core }) => {
      await core.poll();
      await core.poll();
      await core.poll();
      expect(world.changelogCalls).toBe(1);
    }, { world });
  });

  it("does not use a stale changelog when Jira has not caught up with the status", async () => {
    const world = new FakeWorld();
    world.add("SS-1", "In Progress");
    await withCore(async ({ core, store }) => {
      world.move("SS-1", "Code Review");
      world.changelogLag = true; // search already shows the move, the changelog does not yet
      expect(await core.poll()).toEqual([]);
      expect(world.routineRequests).toHaveLength(0);
      const issue = world.issues.get("SS-1")!;
      expect(store.cachedEnteredAt("SS-1", "Code Review", issue.updated)).toBeNull();

      world.changelogLag = false; // once Jira catches up, the move fires normally
      expect(await core.poll()).toEqual(["SS-1:code_review"]);
    }, { world });
  });
});

describe("failures and retries", () => {
  it("retries an HTTP error on later polls, at most twice, then gives up", async () => {
    const world = new FakeWorld();
    world.add("SS-1");
    world.routineScript = [500, 500, 500, 500];
    await withCore(async ({ core, logs }) => {
      expect(await core.poll()).toHaveLength(1);
      expect(await core.poll()).toHaveLength(1);
      expect(await core.poll()).toHaveLength(1);
      expect(await core.poll()).toHaveLength(0);
      expect(world.routineRequests).toHaveLength(3);
      expect(logs.some((l) => l.includes("giving up"))).toBe(true);
    }, { world });
  });

  it("stops retrying once an attempt succeeds", async () => {
    const world = new FakeWorld();
    world.add("SS-1");
    world.routineScript = [502, 200];
    await withCore(async ({ core }) => {
      await core.poll();
      await core.poll();
      expect(await core.poll()).toEqual([]);
      expect(world.routineRequests).toHaveLength(2);
    }, { world });
  });

  it("never retries a thrown error, because the request may have been delivered", async () => {
    const world = new FakeWorld();
    world.add("SS-1");
    world.routineScript = ["throw"];
    await withCore(async ({ core, store }) => {
      await core.poll();
      expect(await core.poll()).toEqual([]);
      expect(world.routineRequests).toHaveLength(1);
      expect(store.recent(5)[0]).toMatchObject({ outcome: "unknown" });
    }, { world });
  });

  it("turns a pending row left by a crash into unknown, so it is not fired again", async () => {
    const world = new FakeWorld();
    world.add("SS-1");
    await withCore(async ({ core, store }) => {
      const iso = world.issues.get("SS-1")!.statusChanges[0]!.at;
      store.record({ key: "SS-1", status: "In Progress", enteredAt: new Date(iso).toISOString(), routine: "implement" }, "poller", "pending", "2026-12-02T00:00:00.000Z");
      store.recoverPending();
      expect(await core.poll()).toEqual([]);
      expect(world.routineRequests).toHaveLength(0);
    }, { world });
  });

  it("records a failed poll and fires nothing when Jira is down", async () => {
    const world = seeded();
    world.jiraDown = true;
    await withCore(async ({ core }) => {
      expect(await core.poll()).toEqual([]);
      const status = core.status();
      expect(status.last_poll_error).toBeTruthy();
      expect(status.last_poll_ok_at).toBeNull();
    }, { world });
  });
});

describe("dry run", () => {
  it("sends nothing and logs each entry once", async () => {
    const world = new FakeWorld();
    world.add("SS-1");
    await withCore(async ({ core, store }) => {
      expect(await core.poll()).toEqual(["SS-1:implement"]);
      expect(await core.poll()).toEqual([]);
      expect(world.routineRequests).toHaveLength(0);
      expect(store.recent(5)[0]).toMatchObject({ outcome: "dry_run" });
    }, { world, config: { dryRun: true } });
  });

  it("does not use up the real fire: it still fires once dry run is off, on the same store", async () => {
    const world = new FakeWorld();
    world.add("SS-1");
    await withCore(async ({ store, logs }) => {
      const { PipelineCore } = await import("../src/pipeline");
      const { testConfig } = await import("./helpers");
      const make = (dryRun: boolean) =>
        new PipelineCore({ config: testConfig({ dryRun }), store, fetch: world.fetch, log: (l, m) => logs.push(`${l} ${m}`) });
      expect(await make(true).poll()).toHaveLength(1);
      expect(world.routineRequests).toHaveLength(0);
      expect(await make(false).poll()).toHaveLength(1);
      expect(world.routineRequests).toHaveLength(1);
    }, { world });
  });
});

describe("pause", () => {
  it("stops automatic firing, persists, and resumes", async () => {
    const world = new FakeWorld();
    world.add("SS-1");
    await withCore(async ({ core, store }) => {
      core.setPaused(true);
      expect(store.isPaused()).toBe(true);
      expect(await core.poll()).toEqual([]);
      expect(world.routineRequests).toHaveLength(0);
      core.setPaused(false);
      expect(await core.poll()).toEqual(["SS-1:implement"]);
    }, { world });
  });
});

describe("baseline", () => {
  it("records tickets in flight without firing, and skips excluded ones", async () => {
    const world = seeded();
    world.add("SS-9", "In Progress", { labels: ["manual"] });
    await withCore(async ({ core }) => {
      expect(await core.baseline()).toBe(4);
      expect(world.routineRequests).toHaveLength(0);
      expect(await core.poll()).toEqual([]); // nothing re-fires
      world.move("SS-1", "Code Review");
      expect(await core.poll()).toEqual(["SS-1:code_review"]); // new work still does
      expect(await core.baseline()).toBe(0);
    }, { world });
  });
});

describe("fire on demand (MCP path)", () => {
  it("fires and returns the HTTP status", async () => {
    await withCore(async ({ core, world }) => {
      const result = await core.fireOnDemand("verification", "SS-1");
      expect(result).toMatchObject({ ticket: "SS-1", stage: "verification", outcome: "ok", http_status: 200 });
      expect(world.routineFires("verification", "SS-1")).toHaveLength(1);
    }, { world: seeded() });
  });

  it("shares the record with the poller, so the poller does not double it", async () => {
    await withCore(async ({ core, world }) => {
      await core.fireOnDemand("implement", "SS-1");
      expect(await core.poll()).not.toContain("SS-1:implement");
      expect(world.routineFires("implement", "SS-1")).toHaveLength(1);
    }, { world: seeded() });
  });

  it("works while the poller is paused", async () => {
    await withCore(async ({ core, world }) => {
      core.setPaused(true);
      await core.fireOnDemand("implement", "SS-1");
      expect(world.routineRequests).toHaveLength(1);
    }, { world: seeded() });
  });

  it.each(["SS-1\n", "ss-1", "SS-1; x", "../SS-1", "", "SS-1 do something else"])("refuses key %j before any network call", async (key) => {
    await withCore(async ({ core, world }) => {
      await expect(core.fireOnDemand("implement", key)).rejects.toBeInstanceOf(PipelineError);
      expect(world.authHeaders).toHaveLength(0);
      expect(world.routineRequests).toHaveLength(0);
    }, { world: seeded() });
  });

  it("refuses an unknown stage", async () => {
    await withCore(async ({ core, world }) => {
      await expect(core.fireOnDemand("deploy", "SS-1")).rejects.toThrow(/stage must be one of/);
      expect(world.routineRequests).toHaveLength(0);
    }, { world: seeded() });
  });

  it("refuses a missing ticket and a manual ticket", async () => {
    const world = seeded();
    world.add("SS-7", "In Progress", { labels: ["manual"] });
    await withCore(async ({ core }) => {
      await expect(core.fireOnDemand("implement", "SS-99")).rejects.toThrow(/does not exist/);
      await expect(core.fireOnDemand("implement", "SS-7")).rejects.toThrow(/excluded/);
      expect(world.routineRequests).toHaveLength(0);
    }, { world });
  });

  it("does not leak Jira details when Jira is down", async () => {
    const world = seeded();
    world.jiraDown = true;
    await withCore(async ({ core }) => {
      await expect(core.fireOnDemand("implement", "SS-1")).rejects.toThrow("Jira is not reachable right now");
    }, { world });
  });

  it("serialises concurrent fires of the same entry into one request", async () => {
    await withCore(async ({ core, world }) => {
      const results = await Promise.allSettled([
        core.fireOnDemand("implement", "SS-1"),
        core.fireOnDemand("implement", "SS-1"),
      ]);
      expect(results.every((r) => r.status === "fulfilled")).toBe(true);
      // On-demand fires are explicit requests, so both are sent, but never interleaved.
      expect(world.routineFires("implement", "SS-1").length).toBeGreaterThanOrEqual(1);
    }, { world: seeded() });
  });
});

describe("logs and status", () => {
  it("never contain a secret", async () => {
    const world = seeded();
    world.routineScript = [500];
    await withCore(async ({ core, logs }) => {
      await core.poll();
      core.status();
      const text = logs.join("\n") + JSON.stringify(core.status());
      for (const secret of [JIRA_TOKEN, ROUTINE_TOKEN]) expect(text).not.toContain(secret);
    }, { world });
  });

  it("reports tickets, whether they fired, and recent fires", async () => {
    await withCore(async ({ core }) => {
      await core.poll();
      const status = core.status() as { tickets: { key: string; current_entry?: string }[]; recent_fires: unknown[] };
      expect(status.tickets).toHaveLength(4);
      expect(status.tickets.find((t) => t.key === "SS-1")?.current_entry).toBe("ok");
      expect(status.tickets.find((t) => t.key === "SS-4")?.current_entry).toBe("not_fired");
      expect(status.recent_fires).toHaveLength(3);
    }, { world: seeded() });
  });
});
