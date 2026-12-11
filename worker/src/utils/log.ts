export function logInfo(event: string, fields: Record<string, unknown> = {}): void {
  console.log(JSON.stringify({ level: "info", event, ...fields }));
}

export function logWarn(event: string, fields: Record<string, unknown> = {}): void {
  console.warn(JSON.stringify({ level: "warn", event, ...fields }));
}

export function logError(
  event: string,
  err: unknown,
  fields: Record<string, unknown> = {}
): void {
  const error = err instanceof Error ? err.message : String(err);
  console.error(JSON.stringify({ level: "error", event, error, ...fields }));
}
