// Jira timestamps come in several shapes: 2026-12-07T22:04+0530 (no seconds, as in changelogs),
// 2026-12-07T22:04:18.123+0530, 2026-12-07T22:04:18+05:30, and ...Z. Date.parse is not reliable
// for the offset forms, so parse explicitly and return UTC with milliseconds.

const ISO =
  /^(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2})(?::(\d{2})(?:\.(\d{1,9}))?)?(Z|[+-]\d{2}(?::?\d{2})?)$/;

export function toUtc(raw: string): string {
  const m = ISO.exec(raw);
  if (!m) throw new Error("unrecognised timestamp");
  const [, y, mo, d, h, mi, s = "0", frac = "0", zone = "Z"] = m;
  const month = Number(mo);
  const day = Number(d);
  const hour = Number(h);
  const minute = Number(mi);
  const second = Number(s);
  if (month < 1 || month > 12 || day < 1 || day > 31 || hour > 23 || minute > 59 || second > 59) {
    throw new Error("unrecognised timestamp");
  }
  let offsetMinutes = 0;
  if (zone !== "Z") {
    const digits = zone.slice(1).replace(":", "");
    const sign = zone.startsWith("-") ? -1 : 1;
    offsetMinutes = sign * (Number(digits.slice(0, 2)) * 60 + Number(digits.slice(2, 4) || "0"));
  }
  const millis = Number(frac.padEnd(3, "0").slice(0, 3));
  const utc = Date.UTC(Number(y), month - 1, day, hour, minute, second, millis);
  return new Date(utc - offsetMinutes * 60_000).toISOString();
}
