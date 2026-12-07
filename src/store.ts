// The record of every fire attempt, in the Durable Object's SQLite database.

// Outcomes that end the story for a (ticket, status, entered_at, routine) entry.
export const OK = "ok";
export const FAILED = "failed"; // a clear failure that a later poll may retry
export const UNKNOWN = "unknown"; // may have been sent; never retried (no idempotency key)
export const PENDING = "pending"; // written before the request, so a crash cannot cause a second fire
export const DRY_RUN = "dry_run";
export const BASELINE = "baseline"; // recorded without firing, to adopt tickets already in flight

export interface FireRecord {
  key: string;
  status: string;
  entered_at: string;
  routine: string;
  source: string;
  outcome: string;
  http_status: number | null;
  fired_at: string;
}

export interface Entry {
  key: string;
  status: string;
  enteredAt: string;
  routine: string;
}

const COLUMNS = "key, status, entered_at, routine, source, outcome, http_status, fired_at";

export class SqlStore {
  constructor(private readonly sql: SqlStorage) {
    sql.exec(`CREATE TABLE IF NOT EXISTS fires (
      id INTEGER PRIMARY KEY AUTOINCREMENT,
      key TEXT NOT NULL, status TEXT NOT NULL, entered_at TEXT NOT NULL, routine TEXT NOT NULL,
      source TEXT NOT NULL, outcome TEXT NOT NULL, http_status INTEGER, fired_at TEXT NOT NULL)`);
    sql.exec("CREATE INDEX IF NOT EXISTS fires_entry ON fires (key, status, entered_at, routine)");
    sql.exec("CREATE TABLE IF NOT EXISTS settings (name TEXT PRIMARY KEY, value TEXT NOT NULL)");
    sql.exec(`CREATE TABLE IF NOT EXISTS entry_cache (
      key TEXT PRIMARY KEY, status TEXT NOT NULL, updated TEXT NOT NULL, entered_at TEXT NOT NULL)`);
  }

  /** After an eviction a pending row means the request may have gone out: mark it unknown. */
  recoverPending(): number {
    const n = this.sql.exec("SELECT COUNT(*) AS n FROM fires WHERE outcome = ?", PENDING).one().n;
    if (n) this.sql.exec("UPDATE fires SET outcome = ? WHERE outcome = ?", UNKNOWN, PENDING);
    return Number(n);
  }

  record(entry: Entry, source: string, outcome: string, firedAt: string, httpStatus: number | null = null): number {
    const row = this.sql
      .exec(
        `INSERT INTO fires (key, status, entered_at, routine, source, outcome, http_status, fired_at)
         VALUES (?, ?, ?, ?, ?, ?, ?, ?) RETURNING id`,
        entry.key, entry.status, entry.enteredAt, entry.routine, source, outcome, httpStatus, firedAt,
      )
      .one();
    return Number(row.id);
  }

  finish(id: number, outcome: string, httpStatus: number | null, firedAt: string): void {
    this.sql.exec(
      "UPDATE fires SET outcome = ?, http_status = ?, fired_at = ? WHERE id = ?",
      outcome, httpStatus, firedAt, id,
    );
  }

  private counts(entry: Entry): Record<string, number> {
    const rows = this.sql
      .exec(
        `SELECT outcome, COUNT(*) AS n FROM fires
         WHERE key = ? AND status = ? AND entered_at = ? AND routine = ? GROUP BY outcome`,
        entry.key, entry.status, entry.enteredAt, entry.routine,
      )
      .toArray();
    return Object.fromEntries(rows.map((r) => [String(r.outcome), Number(r.n)]));
  }

  /**
   * True when this entry into a status must not fire again.
   *
   * A dry-run row only settles a dry run: it must not stop the real fire after DRY_RUN is switched
   * off. A failed entry stays open until it has used up its attempts.
   */
  isSettled(entry: Entry, opts: { dryRun: boolean; maxAttempts: number }): boolean {
    const c = this.counts(entry);
    if ([OK, UNKNOWN, PENDING, BASELINE].some((o) => c[o])) return true;
    if ((c[FAILED] ?? 0) >= opts.maxAttempts) return true;
    return opts.dryRun && Boolean(c[DRY_RUN]);
  }

  failedAttempts(entry: Entry): number {
    return this.counts(entry)[FAILED] ?? 0;
  }

  /** The latest outcome recorded for one entry, or null when nothing was recorded. */
  entryOutcome(entry: Entry): string | null {
    const rows = this.sql
      .exec(
        `SELECT outcome FROM fires WHERE key = ? AND status = ? AND entered_at = ? AND routine = ?
         ORDER BY id DESC LIMIT 1`,
        entry.key, entry.status, entry.enteredAt, entry.routine,
      )
      .toArray();
    return rows.length ? String(rows[0].outcome) : null;
  }

  /** Routines that have really fired for this ticket at any time. */
  firedRoutines(key: string): Set<string> {
    const rows = this.sql
      .exec("SELECT DISTINCT routine FROM fires WHERE key = ? AND outcome IN (?, ?, ?)", key, OK, UNKNOWN, PENDING)
      .toArray();
    return new Set(rows.map((r) => String(r.routine)));
  }

  recent(limit = 20): FireRecord[] {
    return this.sql.exec(`SELECT ${COLUMNS} FROM fires ORDER BY id DESC LIMIT ?`, limit).toArray() as unknown as FireRecord[];
  }

  recentFailures(limit = 20): FireRecord[] {
    return this.sql
      .exec(`SELECT ${COLUMNS} FROM fires WHERE outcome IN (?, ?) ORDER BY id DESC LIMIT ?`, FAILED, UNKNOWN, limit)
      .toArray() as unknown as FireRecord[];
  }

  // ---- settings and the per-ticket entry-time cache --------------------------------------------

  getSetting(name: string): string | null {
    const rows = this.sql.exec("SELECT value FROM settings WHERE name = ?", name).toArray();
    return rows.length ? String(rows[0].value) : null;
  }

  setSetting(name: string, value: string): void {
    this.sql.exec(
      "INSERT INTO settings (name, value) VALUES (?, ?) ON CONFLICT (name) DO UPDATE SET value = excluded.value",
      name, value,
    );
  }

  isPaused(): boolean {
    return this.getSetting("paused") === "1";
  }

  setPaused(paused: boolean): void {
    this.setSetting("paused", paused ? "1" : "0");
  }

  /** Cached entry time, valid only while the ticket's status and updated stamp are unchanged. */
  cachedEnteredAt(key: string, status: string, updated: string): string | null {
    const rows = this.sql
      .exec("SELECT entered_at FROM entry_cache WHERE key = ? AND status = ? AND updated = ?", key, status, updated)
      .toArray();
    return rows.length ? String(rows[0].entered_at) : null;
  }

  cacheEnteredAt(key: string, status: string, updated: string, enteredAt: string): void {
    this.sql.exec(
      `INSERT INTO entry_cache (key, status, updated, entered_at) VALUES (?, ?, ?, ?)
       ON CONFLICT (key) DO UPDATE SET status = excluded.status, updated = excluded.updated,
         entered_at = excluded.entered_at`,
      key, status, updated, enteredAt,
    );
  }
}
