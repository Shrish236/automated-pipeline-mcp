// JSON logs, with every configured secret masked as a last line of defence.

export type Logger = (level: "info" | "warn" | "error", msg: string, fields?: object) => void;

export function maskSecrets(text: string, secrets: readonly string[]): string {
  // Longest first, so a secret that contains another is masked whole. Also mask the JSON-escaped
  // form, which is what appears inside a serialised log line.
  const variants = secrets
    .filter(Boolean)
    .flatMap((s) => [s, JSON.stringify(s).slice(1, -1)])
    .sort((a, b) => b.length - a.length);
  let out = text;
  for (const variant of variants) out = out.split(variant).join("***");
  return out;
}

export function makeLogger(secrets: readonly string[], sink: (line: string) => void = console.log): Logger {
  return (level, msg, fields = {}) => {
    const line = JSON.stringify({ ts: new Date().toISOString(), level, msg, ...fields });
    sink(maskSecrets(line, secrets));
  };
}
