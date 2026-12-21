// Pure helpers for api.ts (no imports, so node --test can load them directly).

/** A failed API call. `status` is the HTTP status (0 = network error). Pages
 * must render an explicit error state for it — never zeros / "all clear". */
export class ApiError extends Error {
  status: number;
  constructor(status: number, message: string) {
    super(message);
    this.name = "ApiError";
    this.status = status;
  }
}

/** 401 (no / expired session) and 403 (session is not a super-admin) both mean
 * "you can't see Ops right now" → login. Treating 403 as data-less success is
 * what made an expired session read as "0 stuck · Have a coffee" (AUDIT §2.1). */
export function isAuthFailure(status: number): boolean {
  return status === 401 || status === 403;
}

export function loginPathFor(status: number, basePath: string): string {
  const reason = status === 403 ? "forbidden" : "expired";
  return `${basePath}/login?reason=${reason}`;
}

