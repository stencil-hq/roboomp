// URL helpers shared by the client and stream URLs (pure; unit-tested).

export type QueryValue = string | number | boolean | string[] | null | undefined;

/** Builds `?a=1&b=x,y`, dropping empty values. Arrays are comma-joined. */
export function qs(params: object | undefined): string {
  if (!params) return "";
  const search = new URLSearchParams();
  const record = params as Record<string, QueryValue>;
  for (const key in record) {
    const value = record[key];
    if (value == null || value === "") continue;
    if (Array.isArray(value)) {
      if (value.length) search.set(key, value.join(","));
    } else {
      search.set(key, String(value));
    }
  }
  const out = search.toString();
  return out ? `?${out}` : "";
}

/** "owner/name" with each segment URL-encoded. */
export function repoSegment(repo: string): string {
  return repo.split("/").map(encodeURIComponent).join("/");
}

/** Appends one query parameter to a URL that may already carry a query. */
export function withParam(url: string, key: string, value: string): string {
  return `${url}${url.includes("?") ? "&" : "?"}${encodeURIComponent(key)}=${encodeURIComponent(value)}`;
}
