#!/usr/bin/env bash
# Post-deploy checks against the public URL. Usage: deploy/verify.sh <hostname> [--insecure]
# --insecure accepts a self-signed certificate, for a local test with DOMAIN=localhost only.
set -uo pipefail

host="${1:?usage: deploy/verify.sh <hostname> [--insecure]}"
curl_opts=(-s --max-time 15 --noproxy '*')
[ "${2:-}" = "--insecure" ] && curl_opts+=(-k)
failures=0

check() { # name, expected, actual
  if [ "$2" = "$3" ]; then echo "  PASS  $1"; else echo "  FAIL  $1 (expected $2, got $3)"; failures=$((failures + 1)); fi
}
code() { curl "${curl_opts[@]}" -o /dev/null -w '%{http_code}' "$@"; }

check "GET /health over HTTPS" 200 "$(code "https://$host/health")"
check "unknown path is a 404" 404 "$(code "https://$host/anything")"
check "MCP without the secret is a 401" 401 \
  "$(code -X POST "https://$host/mcp" -H 'content-type: application/json' -d '{}')"
check "MCP with a wrong secret is a 401" 401 \
  "$(code -X POST "https://$host/mcp" -H 'Authorization: Bearer wrong' -H 'content-type: application/json' -d '{}')"
check "HTTP redirects to HTTPS" 308 "$(code "http://$host/health")"

echo "  health body: $(curl "${curl_opts[@]}" "https://$host/health")"
if [ "$failures" -ne 0 ]; then echo "$failures check(s) failed"; exit 1; fi
echo "all checks passed"
