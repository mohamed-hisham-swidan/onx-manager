export type EditChoice = "saved" | "live";
export type EditOperation = "deploy" | "to-advanced" | "to-simple";

export interface EditSelection {
  preview_id: string;
  choices: Record<string, EditChoice>;
}

export interface EditPreview {
  server_id: string;
  operation: EditOperation;
  saved_sha: string | null;
  deployed_sha: string | null;
  deployed_lock_sha256: string | null;
  live_sha256: string;
  preview_id: string;
  entries: {
    path: string;
    classification: string;
    saved_change: string;
    live_change: string;
    action: string;
  }[];
}
