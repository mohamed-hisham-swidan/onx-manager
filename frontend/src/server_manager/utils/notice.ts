/** Keep short provider explanations, never diagnostic codes or multi-line traces. */
export function notice(error: unknown, fallback = "Check the server and try again."): string {
  const message = error instanceof Error ? error.message : error;
  if (typeof message !== "string" || !message.trim() || message.length > 150 ||
      /[\r\n]|\b[A-Z][A-Z0-9]*(_[A-Z0-9]+)+\b|\b(?:[A-Z][a-z]+){2,}(?:Error|Event|Exception)\b/.test(message)) {
    return fallback;
  }
  return message.trim();
}
