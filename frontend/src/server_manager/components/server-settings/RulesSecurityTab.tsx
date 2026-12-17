import { DistanceSliderControl, ServerSwitchRow, SettingsCard, SettingsRow } from "./ServerSettingsControls";
import { SPAWN_PROTECTION_MAX, SPAWN_PROTECTION_MIN, type ServerSettingsFormState } from "./serverSettingsModel";
import type { GameplayWorldTabProps } from "./GameplayWorldTab";

export interface RulesSecurityTabProps extends Pick<GameplayWorldTabProps,
  "rawDrafts" | "onNumericChange" | "onNumericBlur" | "onNumericStep"> {
  form: ServerSettingsFormState;
  disabled: boolean;
  onUpdateForm: (patch: Partial<ServerSettingsFormState>) => void;
}

export function RulesSecurityTab({
  form,
  disabled,
  onUpdateForm,
  rawDrafts,
  onNumericChange,
  onNumericBlur,
  onNumericStep,
}: RulesSecurityTabProps) {
  return (
    <div className="space-y-6" data-testid="server-settings-tab-rules">
      <header className="space-y-1">
        <h2 className="text-lg font-semibold tracking-tight text-text-primary">
          Rules &amp; Security
        </h2>
        <p className="text-xs text-text-muted">
          Authentication, player permissions, and spawn protection.
        </p>
      </header>

      <SettingsCard title="Access & Security">
        <ServerSwitchRow
          id="srv-setting-online-mode"
          label="Online Mode"
          description="Verify players with Mojang authentication."
          badge={!form.onlineMode ? "Critical" : undefined}
          hint={!form.onlineMode ? "Player identity verification is off. Players can impersonate other usernames." : null}
          icon="shield"
          checked={form.onlineMode}
          disabled={disabled}
          onChange={(onlineMode) => onUpdateForm({ onlineMode })}
        />
        <ServerSwitchRow
          id="srv-setting-whitelist"
          label="Whitelist"
          description="Allow only players listed in whitelist.json."
          icon="users"
          checked={form.whitelist}
          disabled={disabled}
          onChange={(whitelist) => onUpdateForm({ whitelist })}
        />
        <ServerSwitchRow
          id="srv-setting-enforce-secure-profile"
          label="Enforce Secure Profile"
          description="Require Mojang-signed keys for player chat."
          icon="shield"
          checked={form.enforceSecureProfile}
          disabled={disabled}
          onChange={(enforceSecureProfile) =>
            onUpdateForm({ enforceSecureProfile })
          }
        />
        <SettingsRow
          id="srv-setting-spawn-protection"
          label="Spawn Protection"
          description="Block radius around spawn locked for non-operators."
        >
          <DistanceSliderControl
            id="srv-setting-spawn-protection"
            label="Spawn Protection"
            value={form.spawnProtection}
            draftValue={rawDrafts.spawnProtection}
            onChange={(v) => onNumericChange("spawnProtection", v)}
            onBlur={() => onNumericBlur("spawnProtection")}
            onStep={(d) => onNumericStep("spawnProtection", d)}
            min={SPAWN_PROTECTION_MIN}
            max={SPAWN_PROTECTION_MAX}
            unit="blocks"
            disabled={disabled}
            hint={form.spawnProtection === 0 ? "0 = disabled" : null}
          />
        </SettingsRow>
      </SettingsCard>

      <SettingsCard title="Combat & Players">
        <ServerSwitchRow
          id="srv-setting-pvp"
          label="PvP"
          description="Allow combat damage between players."
          icon="swords"
          checked={form.pvp}
          disabled={disabled}
          onChange={(pvp) => onUpdateForm({ pvp })}
        />
        <ServerSwitchRow
          id="srv-setting-command-block"
          label="Command Blocks"
          description="Allow redstone command blocks to execute commands."
          icon="terminal"
          checked={form.enableCommandBlock}
          disabled={disabled}
          onChange={(enableCommandBlock) =>
            onUpdateForm({ enableCommandBlock })
          }
        />
        <ServerSwitchRow
          id="srv-setting-allow-flight"
          label="Allow Flight"
          description="Prevent automated survival flight kicks."
          icon="feather"
          checked={form.allowFlight}
          disabled={disabled}
          onChange={(allowFlight) => onUpdateForm({ allowFlight })}
        />
      </SettingsCard>
    </div>
  );
}
