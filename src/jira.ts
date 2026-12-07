// Read-only Jira Cloud client: the sprint search, one ticket, and when it entered its status.

import { Budget } from "./budget";
import { JQL, isValidTicketKey, type Ticket } from "./domain";
import { toUtc } from "./time";

const PAGE_SIZE = 100;
const MAX_PAGES = 20; // hard ceiling so a misbehaving API cannot loop a poll forever
const TIMEOUT_MS = 15_000;
const FIELDS = "status,issuetype,labels,created,updated";

/** A Jira call failed. The message carries a status code, never headers or bodies. */
export class JiraError extends Error {}

export interface JiraSettings {
  baseUrl: string;
  email: string;
  token: string;
}

type Json = Record<string, any>; // eslint-disable-line @typescript-eslint/no-explicit-any

function basicAuth(email: string, token: string): string {
  const bytes = new TextEncoder().encode(`${email}:${token}`);
  let binary = "";
  for (const byte of bytes) binary += String.fromCharCode(byte);
  return `Basic ${btoa(binary)}`;
}

function toTicket(issue: Json): Ticket {
  const fields = issue.fields;
  return {
    key: issue.key,
    status: fields.status.name,
    issueType: fields.issuetype.name,
    labels: Array.isArray(fields.labels) ? fields.labels : [],
    created: fields.created,
    updated: fields.updated ?? fields.created,
  };
}

export class JiraClient {
  constructor(
    private readonly settings: JiraSettings,
    private readonly doFetch: typeof fetch,
    private readonly budget: Budget,
  ) {}

  private async get(path: string, params: Record<string, string | number>): Promise<Response> {
    this.budget.take();
    const query = new URLSearchParams(Object.entries(params).map(([k, v]) => [k, String(v)]));
    try {
      return await this.doFetch(`${this.settings.baseUrl}${path}?${query}`, {
        headers: {
          Authorization: basicAuth(this.settings.email, this.settings.token),
          Accept: "application/json",
        },
        redirect: "manual", // a redirect must never carry the credentials elsewhere
        signal: AbortSignal.timeout(TIMEOUT_MS),
      });
    } catch (error) {
      throw new JiraError(`Jira request failed: ${error instanceof Error ? error.name : "error"}`);
    }
  }

  async sprintTickets(): Promise<Ticket[]> {
    const tickets: Ticket[] = [];
    let token: string | undefined;
    for (let page = 0; page < MAX_PAGES; page++) {
      const params: Record<string, string | number> = {
        jql: JQL,
        fields: FIELDS,
        maxResults: PAGE_SIZE,
      };
      if (token) params.nextPageToken = token;
      const response = await this.get("/rest/api/3/search/jql", params);
      if (response.status !== 200) throw new JiraError(`Jira search returned ${response.status}`);
      const body = (await response.json()) as Json;
      for (const issue of body.issues ?? []) tickets.push(toTicket(issue));
      token = body.nextPageToken;
      if (body.isLast !== false || !token) return tickets;
    }
    throw new JiraError("Jira search did not finish within the page limit");
  }

  /** The ticket, or null when Jira says it does not exist. */
  async getTicket(key: string): Promise<Ticket | null> {
    if (!isValidTicketKey(key)) throw new Error("invalid ticket key");
    const response = await this.get(`/rest/api/3/issue/${key}`, { fields: FIELDS });
    if (response.status === 404) return null;
    if (response.status !== 200) throw new JiraError(`Jira issue lookup returned ${response.status}`);
    return toTicket((await response.json()) as Json);
  }

  /**
   * When the ticket entered its current status: its newest status change, in UTC. A ticket created
   * straight into this status has no status change, so its creation time is used.
   *
   * Throws when the newest status change names a different status than the ticket shows now. That
   * is Jira's changelog lagging behind the ticket; using it would pick an entry that already
   * fired, so the ticket waits for the next poll instead.
   */
  async statusEnteredAt(ticket: Ticket): Promise<string> {
    let newest: { at: string; to: string } | null = null;
    let start = 0;
    for (let page = 0; page < MAX_PAGES; page++) {
      const response = await this.get(`/rest/api/3/issue/${ticket.key}/changelog`, {
        startAt: start,
        maxResults: PAGE_SIZE,
      });
      if (response.status !== 200) throw new JiraError(`Jira changelog returned ${response.status}`);
      const body = (await response.json()) as Json;
      const values: Json[] = body.values ?? [];
      for (const history of values) {
        const change = (history.items ?? []).find((item: Json) => item.field === "status");
        if (!change) continue;
        let at: string;
        try {
          at = toUtc(history.created);
        } catch {
          throw new JiraError("Jira changelog has an unrecognised timestamp");
        }
        if (!newest || at > newest.at) newest = { at, to: String(change.toString ?? "") };
      }
      start += values.length;
      if (body.isLast !== false || values.length === 0) {
        if (!newest) return toUtc(ticket.created);
        if (newest.to.trim().toLowerCase() !== ticket.status.trim().toLowerCase()) {
          throw new JiraError("Jira changelog is not up to date with the ticket status");
        }
        return newest.at;
      }
    }
    throw new JiraError("Jira changelog did not finish within the page limit");
  }
}
