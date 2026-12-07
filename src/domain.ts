// Stages, the status-to-stage mapping, ticket key validation and the skip rules.

export const STAGES = ["implement", "code_review", "verification", "merge_check"] as const;
export type Stage = (typeof STAGES)[number];

// What the poller asks Jira for. The mapping below must cover exactly these statuses.
export const JQL =
  'project = SS AND sprint in openSprints() AND status in ("In Progress","Code Review","Verification","Ready For Merge")';

const STATUS_TO_STAGE = new Map<string, Stage>([
  ["in progress", "implement"],
  ["code review", "code_review"],
  ["verification", "verification"],
  ["ready for merge", "merge_check"],
]);

export function stageForStatus(status: string): Stage | null {
  return STATUS_TO_STAGE.get(status.trim().toLowerCase()) ?? null;
}

// No "m" flag: "$" then matches only at the very end, so "SS-1\n" is rejected.
const TICKET_KEY = /^SS-[0-9]+$/;

export function isValidTicketKey(key: unknown): key is string {
  return typeof key === "string" && TICKET_KEY.test(key);
}

export interface Ticket {
  key: string;
  status: string;
  issueType: string;
  labels: string[];
  created: string;
  updated: string;
}

/** Why automation must leave this ticket alone, or null when it may fire. */
export function skipReason(
  ticket: Ticket,
  skipLabels: ReadonlySet<string>,
  skipTypes: ReadonlySet<string>,
): string | null {
  for (const label of ticket.labels) {
    if (skipLabels.has(label.toLowerCase())) return `label:${label.toLowerCase()}`;
  }
  const type = ticket.issueType.toLowerCase();
  return skipTypes.has(type) ? `type:${type}` : null;
}
