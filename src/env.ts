import type { PipelineObject } from "./object";

/** Bindings. Everything except PIPELINE is a plain var or a secret, so all are optional strings. */
export interface Env {
  PIPELINE: DurableObjectNamespace<PipelineObject>;
  DRY_RUN?: string;
  JIRA_BASE_URL?: string;
  JIRA_EMAIL?: string;
  JIRA_API_TOKEN?: string;
  MCP_AUTH_SECRET?: string;
  SKIP_LABELS?: string;
  SKIP_TYPES?: string;
  ROUTINE_IMPLEMENT_URL?: string;
  ROUTINE_IMPLEMENT_TOKEN?: string;
  ROUTINE_CODE_REVIEW_URL?: string;
  ROUTINE_CODE_REVIEW_TOKEN?: string;
  ROUTINE_VERIFICATION_URL?: string;
  ROUTINE_VERIFICATION_TOKEN?: string;
  ROUTINE_MERGE_CHECK_URL?: string;
  ROUTINE_MERGE_CHECK_TOKEN?: string;
}
