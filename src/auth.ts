// Bearer-secret check. Compared as SHA-256 digests with a constant-time comparison, so neither
// the secret's length nor its content leaks through timing.

async function digest(text: string): Promise<Uint8Array> {
  const bytes = new TextEncoder().encode(text);
  return new Uint8Array(await crypto.subtle.digest("SHA-256", bytes));
}

export async function safeEqual(a: string, b: string): Promise<boolean> {
  const [da, db] = await Promise.all([digest(a), digest(b)]);
  return crypto.subtle.timingSafeEqual(da, db);
}

export async function isAuthorized(request: Request, secret: string): Promise<boolean> {
  const header = request.headers.get("authorization") ?? "";
  const space = header.indexOf(" ");
  if (space < 0) return false;
  if (header.slice(0, space).toLowerCase() !== "bearer") return false;
  return safeEqual(header.slice(space + 1).trim(), secret);
}
