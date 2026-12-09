import { useState, type FormEvent } from "react";
import { useMutation, useQuery } from "@tanstack/react-query";
import { createAuthenticatedApi } from "@/services/api";

export function UpdateSection() {
  const api = createAuthenticatedApi();
  const status = useQuery({ queryKey: ["native-update"], queryFn: api.getUpdate });
  const preview = useMutation({ mutationFn: api.previewUpdate });
  const [tag, setTag] = useState("");
  const [checksum, setChecksum] = useState("");

  function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    preview.mutate({ tag: tag.trim(), sha256: checksum.trim().toLowerCase() });
  }

  return (
    <section className="max-w-2xl space-y-4">
      <h2 className="text-lg font-semibold text-text-primary">Update</h2>
      {status.isPending && <p>Checking the installed release…</p>}
      {status.error && <p role="alert">{status.error.message}</p>}
      {status.data && <p>Installed release: {status.data.current}</p>}
      {status.data?.receipt && (
        <p>Last committed release: {status.data.receipt.tag} (schema {status.data.receipt.revision})</p>
      )}
      {status.data?.native === false && (
        <p>Use the published manual update instructions for desktop packages or Compose deployments.</p>
      )}
      {status.data?.native && (
        <>
          <p>Only use a supported release bundle and its separately published SHA-256. Drain games and finish active jobs before previewing. Applying the update requires stopping the panel and running the command on the host.</p>
          <form onSubmit={submit} className="flex flex-col items-start gap-3">
            <label className="w-full">
              Release tag
              <input className="block w-full rounded border bg-transparent p-2" required placeholder="v0.1.2" value={tag} maxLength={40} onChange={(event) => { setTag(event.target.value); preview.reset(); }} />
            </label>
            <label className="w-full">
              Trusted bundle SHA-256
              <input className="block w-full rounded border bg-transparent p-2" required value={checksum} pattern="[0-9a-fA-F]{64}" onChange={(event) => { setChecksum(event.target.value); preview.reset(); }} />
            </label>
            <button type="submit" className="rounded border px-3 py-2" disabled={preview.isPending}>Preview update</button>
          </form>
          {preview.error && <p role="alert">{preview.error.message}</p>}
          {preview.data && (
            <div className="space-y-2" aria-live="polite">
              <p>{preview.data.current} → {preview.data.tag}; incumbent schema {preview.data.revision}. Rollback and staging need at least {Math.ceil(preview.data.minimum_bytes / 1048576)} MiB before bundle and dependency overhead.</p>
              <p>As the account that runs ONX, stop the panel, then run:</p>
              <pre className="overflow-auto"><code>{`onx update apply ${preview.data.authorization} "PATH_TO_RELEASE.bundle"`}</code></pre>
              <p>Restart the panel after a successful apply. If interrupted, repeat the same apply command or inspect <code>onx update status</code>.</p>
            </div>
          )}
        </>
      )}
    </section>
  );
}
