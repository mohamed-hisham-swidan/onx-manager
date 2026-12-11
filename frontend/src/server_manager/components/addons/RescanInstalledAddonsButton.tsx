import { useMutation, useQueryClient } from "@tanstack/react-query";
import { Icon } from "@/components/ui/Icon";
import { createAuthenticatedApi } from "@/services/api";
import { queryKeys } from "@/services/queryClient";
import { toast } from "@/stores/toastStore";

export function RescanInstalledAddonsButton({
  serverId,
  disabled = false,
}: {
  serverId: string;
  disabled?: boolean;
}) {
  const queryClient = useQueryClient();
  const rescan = useMutation({
    mutationFn: (id: string) => createAuthenticatedApi().reconcilePlugins(id),
    onSuccess: async ({ added, removed }, id) => {
      await queryClient.invalidateQueries({ queryKey: queryKeys.plugins.list(id) });
      toast("success", "Add-on scan complete", `${added.length} added; ${removed.length} removed.`);
    },
    onError: (err) => toast("error", "Add-on scan failed", err.message),
  });
  return (
    <button
      type="button"
      disabled={disabled || rescan.isPending}
      onClick={() => rescan.mutate(serverId)}
      className="inline-flex items-center gap-1.5 rounded-lg border border-border-default px-3 py-1.5 text-xs font-medium text-text-secondary hover:bg-surface-hover disabled:opacity-50"
    >
      <Icon name="restart" size={14} />
      {rescan.isPending ? "Scanning files…" : "Rescan add-on files"}
    </button>
  );
}
