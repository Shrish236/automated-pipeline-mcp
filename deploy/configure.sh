#!/usr/bin/env bash
# Writes .env (mode 600) by prompting, so secrets never go into shell history or chat.
# Starts in dry run. Routine URLs and tokens are added later, when you go live (README).
set -euo pipefail
cd "$(dirname "$0")/.."

if [ -e .env ]; then
  echo ".env already exists. Edit it by hand, or move it away and run this again." >&2
  exit 1
fi

read -rp "Public hostname for HTTPS (for example name.duckdns.org): " domain
read -rp "Jira account email: " jira_email
read -rsp "Jira API token (input hidden): " jira_token
echo
if [ -z "$domain" ] || [ -z "$jira_email" ] || [ -z "$jira_token" ]; then
  echo "All three values are required." >&2
  exit 1
fi

mcp_secret="$(openssl rand -hex 32)"
umask 077
cat > .env <<ENV
DRY_RUN=true
DOMAIN=$domain
JIRA_EMAIL=$jira_email
JIRA_API_TOKEN=$jira_token
MCP_AUTH_SECRET=$mcp_secret
ENV

echo
echo "Wrote .env (mode 600) with DRY_RUN=true."
echo "MCP secret for the Claude connector header (Authorization: Bearer <secret>):"
echo "  $mcp_secret"
echo "Read it again later with: grep MCP_AUTH_SECRET .env"
