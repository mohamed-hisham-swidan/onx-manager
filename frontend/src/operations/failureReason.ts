import type { OperationSummary } from "./types";

export function operationFailureReason(
  operation: Pick<OperationSummary, "status" | "failure_code" | "error_message" | "current_step_id">,
): string {
  const message = operation.error_message?.trim().replace(/\s+/g, " ");
  if (message?.includes("lifecycle lease must be acquired before repo lease")) {
    return "The server lock was requested too late to sync files.";
  }
  if (operation.failure_code === "LIVE_SYNC_CONFLICT") {
    return "Live files changed. Reload the preview and review your choices.";
  }
  if (message && !/^[A-Z_]+$/.test(message)) {
    return message.replace(/\b[a-f0-9]{40,64}\b/gi, "the snapshot");
  }
  if (operation.status === "TIMED_OUT") return "The operation took too long to finish.";
  if (operation.status === "CANCELLED") return "The operation was cancelled.";
  const reason = operation.failure_code || message;
  if (reason && reason !== "INTERNAL_ERROR") {
    const words = reason.toLowerCase().replaceAll("_", " ");
    return words.charAt(0).toUpperCase() + words.slice(1);
  }
  const step = operation.current_step_id?.replaceAll("_", " ").toLowerCase();
  return step ? `Could not finish “${step}”. Open details for logs.` : "No reason was recorded. Open details for logs.";
}
