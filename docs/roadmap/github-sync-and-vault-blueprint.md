> **Status: Planned / Exploratory Architecture Blueprint (Not Yet Implemented)**
>
> These pre-release technical findings will help shape the [roadmap](README.md) when post-`v0.1.1` milestone work opens. Scope and timing remain open. The [v0.1.1 panel](v0.1.1.md) intentionally omits the GitHub Sync UI until the redesign ships.

# ONX Manager — GitHub Sync & Vault Architecture Blueprint

**Target:** Post-`v0.1.1` — no assigned release.  
**Scope:** GitHub authorization, repository binding, branch synchronization, Secret Vault and companion service exposure.  
**Status:** Research and design only.

---

## Executive recommendation

Connect GitHub once in **Settings → Integrations**. On each server, choose the repository and review which branches will change. Keep synchronization separate from deploying a revision or restoring a server.

## 1. GitHub account and repository access

Use [GitHub OAuth Device Flow](https://docs.github.com/en/apps/oauth-apps/building-oauth-apps/authorizing-oauth-apps#device-flow) for browser sign-in on `localhost`, a VPS or Electron. The operator enters a code on GitHub. ONX needs neither a callback server nor an embedded client secret. Store credentials encrypted and refresh expiring tokens on the backend.

Offer a [prefilled fine-grained personal access token](https://github.com/settings/personal-access-tokens/new?name=ONX%20Manager&contents=write) as a fallback for an existing repository.

Only panel administrators should manage the account, list repositories and approve bindings. Let them pick an existing repository or create an empty private one in one click when permissions allow. Server operators with sync permission can use only the approved repository.

## 2. Sync all branches

Preview changes across active branches, including `main`. Exclude archived branches and temporary internal branches such as `settings/*` by default.

- Validate outgoing history for secrets and JAR binaries before publishing committed changes.
- Validate incoming content and require a clean, unlocked worktree before applying a fast-forward.
- Report diverged histories, renames and deletions for review. Never force-push or infer permission to delete a branch. Review tags separately.

## 3. Recovery boundary

**GitHub sync is not a server backup.** It carries committed configuration and `onx-jars.lock.json`, not JAR binaries, worlds or secret values. Starting on a fresh machine would require a separate bootstrap workflow to rebuild and verify the content-addressed store (CAS) and restore live data and secrets.

## 4. Secret Vault and Exposure

Prompt operators to extract detected secrets during commit review instead of asking them to enter values again in a separate form. Preview the placeholder and keep the value in the server’s encrypted vault.

For `playit.gg` and [companion services](v0.1.2-bedrock-voice-chat-blueprint.md), use one level-triggered Exposure reconciler. Compare the requested configuration with current runtime and tunnel state after restarts and configuration changes. Apply only the differences, so repeated checks do not create duplicate tunnels.
