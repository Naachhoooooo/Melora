import {
  ArrowUpRight,
  Check,
  ChevronDown,
  ChevronRight,
  Copy,
  Download,
  FolderOpen,
  RefreshCw,
} from "lucide-react";
import { useEffect, useState } from "react";
import { TopBar } from "../components/TopBar";
import type { NodeBridge } from "../lib/bridge";
import type {
  LiveSnapshot,
  NodeConfig,
  SourcesPayload,
  ThemePreference,
  UpdateCheckResult,
} from "../types/node";

interface SettingsViewProps {
  bridge: NodeBridge;
  config: NodeConfig;
  version: string;
  registrationString: string;
  snapshot: LiveSnapshot;
  updateInfo: UpdateCheckResult | null;
  installingUpdate: boolean;
  updateNotice: string;
  onUpdateInfoChange: (next: UpdateCheckResult | null) => void;
  onInstallUpdate: (infoOverride?: UpdateCheckResult) => Promise<void>;
  onConfigSaved: (nextConfig: NodeConfig, nextSources: SourcesPayload) => void;
  onResetPairing: () => void;
  onDisconnectRemote?: () => void;
}

export function SettingsView({
  bridge,
  config,
  version,
  registrationString,
  snapshot,
  updateInfo,
  installingUpdate,
  updateNotice,
  onUpdateInfoChange,
  onInstallUpdate,
  onConfigSaved,
  onResetPairing,
  onDisconnectRemote,
}: SettingsViewProps) {
  const [draft, setDraft] = useState<NodeConfig>(config);
  const [saving, setSaving] = useState(false);
  const [checkingUpdates, setCheckingUpdates] = useState(false);
  const [copiedKey, setCopiedKey] = useState(false);
  const [advancedOpen, setAdvancedOpen] = useState(false);
  const [confirmReset, setConfirmReset] = useState(false);
  const [feedback, setFeedback] = useState<{ tone: "ok" | "err"; text: string } | null>(null);

  useEffect(() => {
    setDraft(config);
  }, [config]);

  const handleSave = async () => {
    setFeedback(null);
    setSaving(true);
    try {
      const res = await bridge.updateSettings({
        worker_url: draft.worker_url,
        device_name: draft.device_name,
        vault_dir: draft.vault_dir,
        mirror_playlists: draft.mirror_playlists,
        write_m3u8: draft.write_m3u8,
        auto_upgrade_lossless: draft.auto_upgrade_lossless,
        theme: draft.theme,
        minimize_to_tray: draft.minimize_to_tray,
        prefetch_depth: draft.prefetch_depth,
        enable_musicbrainz: draft.enable_musicbrainz,
        cookies_browser: draft.cookies_browser,
        cookies_file: draft.cookies_file,
        github_repo: draft.github_repo,
        auto_check_updates: draft.auto_check_updates,
      });
      onConfigSaved(res.config, res.sources);
      setFeedback({ tone: "ok", text: "Settings saved" });
    } catch (err) {
      setFeedback({
        tone: "err",
        text: err instanceof Error ? err.message : "Failed to save settings",
      });
    } finally {
      setSaving(false);
    }
  };

  const handleBrowseVault = async () => {
    const picked = await bridge.pickDirectory();
    if (picked) {
      setDraft((d) => ({ ...d, vault_dir: picked }));
    }
  };

  const handleCopyKey = async () => {
    try {
      await navigator.clipboard.writeText(registrationString);
      setCopiedKey(true);
      window.setTimeout(() => setCopiedKey(false), 1800);
    } catch {
      setFeedback({ tone: "err", text: "Could not copy key to clipboard" });
    }
  };

  const handleCheckUpdates = async () => {
    setCheckingUpdates(true);
    try {
      const res = await bridge.checkForUpdates(true, draft.github_repo);
      onUpdateInfoChange(res);
    } catch (err) {
      onUpdateInfoChange({
        ok: false,
        repo: draft.github_repo || "Naachhoooooo/melora",
        current_version: version,
        latest_version: version,
        tag_name: `v${version}`,
        update_available: false,
        release_name: "",
        release_url: `https://github.com/${draft.github_repo || "Naachhoooooo/melora"}/releases/latest`,
        release_notes: "",
        published_at: "",
        checked_at: Math.floor(Date.now() / 1000),
        assets: {
          windows_exe: "",
          linux_appimage: "",
          linux_deb: "",
          android_apk: "",
          sha256_sums: "",
        },
        error: err instanceof Error ? err.message : "Could not check for updates",
      });
    } finally {
      setCheckingUpdates(false);
    }
  };

  return (
    <div className="flex flex-col h-full min-h-0">
      <TopBar
        title="Settings"
        subtitle="Connection, FLAC vault storage, and desktop preferences"
        action={
          <button
            type="button"
            onClick={handleSave}
            disabled={saving}
            className="h-8 px-4 rounded-md text-[13px] font-medium whitespace-nowrap bg-[#111827] text-white dark:bg-[#F3F4F6] dark:text-[#0D0F12] hover:opacity-90 disabled:opacity-50 transition-opacity"
          >
            {saving ? "Saving..." : "Save Changes"}
          </button>
        }
      />

      <div className="flex-1 overflow-y-auto px-8 py-6">
        <div className="max-w-[760px] divide-y divide-[#E5E7EB] dark:divide-[#232832]">
          {feedback ? (
            <div className="pb-5">
              <div
                className={`px-4 py-3 rounded-lg text-[13px] border ${
                  feedback.tone === "ok"
                    ? "border-[#16A34A]/30 bg-[#F0FDF4] dark:bg-[#112418] text-[#15803D] dark:text-[#86EFAC]"
                    : "border-[#DC2626]/30 bg-[#FEF2F2] dark:bg-[#2A1416] text-[#B91C1C] dark:text-[#FCA5A5]"
                }`}
              >
                {feedback.text}
              </div>
            </div>
          ) : null}

          {/* Section 1: Connection */}
          <section className="py-6 first:pt-0 space-y-4">
            <div>
              <h2 className="font-display text-[15px] font-semibold text-[#111827] dark:text-[#F3F4F6]">
                Connection
              </h2>
              <p className="mt-0.5 text-[13px] text-[#6B7280] dark:text-[#9CA3AF]">
                Cloudflare Worker control plane and Ed25519 device identity.
              </p>
            </div>

            {onDisconnectRemote ? (
              <div className="flex flex-wrap items-center justify-between gap-3 px-4 py-3 rounded-lg border border-[#E5E7EB] dark:border-[#232832] bg-[#FAFAFA] dark:bg-[#0D0F12]">
                <div className="min-w-0">
                  <div className="text-[12px] font-medium text-[#374151] dark:text-[#D1D5DB]">
                    Connected Remote Node
                  </div>
                  <div className="font-mono-num text-[12px] text-[#6B7280] dark:text-[#9CA3AF] truncate">
                    {bridge.remoteUrl}
                  </div>
                </div>
                <button
                  type="button"
                  onClick={onDisconnectRemote}
                  className="h-8 px-3 rounded-md text-[12.5px] font-medium whitespace-nowrap border border-[#E5E7EB] dark:border-[#2A303C] bg-[#FFFFFF] dark:bg-[#14171D] text-[#111827] dark:text-[#F3F4F6] hover:bg-[#F3F4F6] dark:hover:bg-[#1E232D] transition-colors"
                >
                  Switch Node
                </button>
              </div>
            ) : null}

            <div className="grid grid-cols-1 sm:grid-cols-2 gap-4">
              <div>
                <label className="block text-[12px] font-medium text-[#374151] dark:text-[#D1D5DB] mb-1.5">
                  Worker URL
                </label>
                <input
                  type="url"
                  value={draft.worker_url}
                  onChange={(e) => setDraft({ ...draft, worker_url: e.target.value })}
                  className="w-full h-9 px-3 rounded-md text-[13px] bg-[#FFFFFF] dark:bg-[#14171D] border border-[#E5E7EB] dark:border-[#2A303C] text-[#111827] dark:text-[#F3F4F6]"
                />
              </div>
              <div>
                <label className="block text-[12px] font-medium text-[#374151] dark:text-[#D1D5DB] mb-1.5">
                  Device Name
                </label>
                <input
                  type="text"
                  value={draft.device_name}
                  onChange={(e) => setDraft({ ...draft, device_name: e.target.value })}
                  className="w-full h-9 px-3 rounded-md text-[13px] bg-[#FFFFFF] dark:bg-[#14171D] border border-[#E5E7EB] dark:border-[#2A303C] text-[#111827] dark:text-[#F3F4F6]"
                />
              </div>
            </div>

            <div className="pt-1 flex flex-wrap items-center justify-between gap-3">
              <div className="min-w-0">
                <div className="text-[12px] font-medium text-[#374151] dark:text-[#D1D5DB]">
                  Registered Ed25519 Key
                </div>
                <div className="font-mono-num text-[12px] text-[#6B7280] dark:text-[#9CA3AF] truncate max-w-[440px]">
                  {config.key_id} · stored in OS Keyring
                </div>
              </div>
              <div className="flex items-center gap-2">
                <button
                  type="button"
                  onClick={handleCopyKey}
                  className="h-8 px-3 rounded-md text-[12.5px] font-medium whitespace-nowrap border border-[#E5E7EB] dark:border-[#2A303C] bg-[#FFFFFF] dark:bg-[#14171D] text-[#111827] dark:text-[#F3F4F6] hover:bg-[#F3F4F6] dark:hover:bg-[#1E232D] inline-flex items-center gap-1.5 transition-colors"
                >
                  {copiedKey ? (
                    <Check className="w-3.5 h-3.5 text-[#16A34A]" />
                  ) : (
                    <Copy className="w-3.5 h-3.5" />
                  )}
                  {copiedKey ? "Copied" : "Copy Public Key"}
                </button>
                {!confirmReset ? (
                  <button
                    type="button"
                    onClick={() => setConfirmReset(true)}
                    className="h-8 px-3 rounded-md text-[12.5px] font-medium whitespace-nowrap border border-[#E5E7EB] dark:border-[#2A303C] text-[#DC2626] dark:text-[#F87171] hover:bg-[#FEF2F2] dark:hover:bg-[#2A1416] transition-colors"
                  >
                    Reset Pairing
                  </button>
                ) : (
                  <button
                    type="button"
                    onClick={onResetPairing}
                    className="h-8 px-3 rounded-md text-[12.5px] font-medium whitespace-nowrap bg-[#DC2626] text-white hover:opacity-90 transition-opacity"
                  >
                    Confirm Reset
                  </button>
                )}
              </div>
            </div>
          </section>

          {/* Section 2: Storage & Dual Audio Output */}
          <section className="py-6 space-y-4">
            <div>
              <h2 className="font-display text-[15px] font-semibold text-[#111827] dark:text-[#F3F4F6]">
                Storage &amp; Audio Output
              </h2>
              <p className="mt-0.5 text-[13px] text-[#6B7280] dark:text-[#9CA3AF]">
                Native FLAC masters are archived locally; 16-bit / 44.1 kHz ALAC M4A files (48 MB
                cap) are uploaded to Telegram.
              </p>
            </div>

            <div>
              <label className="block text-[12px] font-medium text-[#374151] dark:text-[#D1D5DB] mb-1.5">
                Local FLAC Vault Folder
              </label>
              <div className="flex gap-2">
                <input
                  type="text"
                  value={draft.vault_dir}
                  onChange={(e) => setDraft({ ...draft, vault_dir: e.target.value })}
                  className="flex-1 min-w-0 h-9 px-3 rounded-md font-mono-num text-[12.5px] bg-[#FFFFFF] dark:bg-[#14171D] border border-[#E5E7EB] dark:border-[#2A303C] text-[#111827] dark:text-[#F3F4F6]"
                />
                <button
                  type="button"
                  onClick={handleBrowseVault}
                  className="h-9 px-3 rounded-md text-[12.5px] font-medium whitespace-nowrap border border-[#E5E7EB] dark:border-[#2A303C] bg-[#FFFFFF] dark:bg-[#14171D] text-[#111827] dark:text-[#F3F4F6] hover:bg-[#F3F4F6] dark:hover:bg-[#1E232D] inline-flex items-center gap-1.5 transition-colors"
                >
                  <FolderOpen className="w-3.5 h-3.5" />
                  Browse
                </button>
              </div>
            </div>

            <div className="space-y-3 pt-1">
              <label className="flex items-start gap-2.5 cursor-pointer select-none">
                <input
                  type="checkbox"
                  checked={draft.auto_upgrade_lossless}
                  onChange={(e) =>
                    setDraft({ ...draft, auto_upgrade_lossless: e.target.checked })
                  }
                  className="mt-0.5 w-4 h-4 rounded accent-[#111827] dark:accent-[#F3F4F6]"
                />
                <span className="text-[13px] text-[#111827] dark:text-[#F3F4F6]">
                  Auto-upgrade fallback tracks to lossless FLAC when mirrors recover
                </span>
              </label>

              <label className="flex items-start gap-2.5 cursor-pointer select-none">
                <input
                  type="checkbox"
                  checked={draft.mirror_playlists}
                  onChange={(e) => setDraft({ ...draft, mirror_playlists: e.target.checked })}
                  className="mt-0.5 w-4 h-4 rounded accent-[#111827] dark:accent-[#F3F4F6]"
                />
                <span className="text-[13px] text-[#111827] dark:text-[#F3F4F6]">
                  Mirror ordered playlist folders using zero-copy hardlinks
                </span>
              </label>

              <label className="flex items-start gap-2.5 cursor-pointer select-none">
                <input
                  type="checkbox"
                  checked={draft.write_m3u8}
                  onChange={(e) => setDraft({ ...draft, write_m3u8: e.target.checked })}
                  className="mt-0.5 w-4 h-4 rounded accent-[#111827] dark:accent-[#F3F4F6]"
                />
                <span className="text-[13px] text-[#111827] dark:text-[#F3F4F6]">
                  Write portable .m3u8 playlists alongside mirrored folders
                </span>
              </label>
            </div>
          </section>

          {/* Section 3: Appearance & Desktop */}
          <section className="py-6 space-y-4">
            <div>
              <h2 className="font-display text-[15px] font-semibold text-[#111827] dark:text-[#F3F4F6]">
                Appearance &amp; Desktop
              </h2>
            </div>

            <div className="flex flex-wrap items-center justify-between gap-4">
              <div>
                <div className="text-[13px] font-medium text-[#111827] dark:text-[#F3F4F6]">
                  Theme
                </div>
                <div className="text-[12.5px] text-[#6B7280] dark:text-[#9CA3AF]">
                  Follow OS preference or lock light or dark mode.
                </div>
              </div>
              <div className="inline-flex rounded-md border border-[#E5E7EB] dark:border-[#2A303C] bg-[#FFFFFF] dark:bg-[#14171D] p-0.5">
                {(["system", "light", "dark"] as ThemePreference[]).map((t) => (
                  <button
                    key={t}
                    type="button"
                    onClick={() => setDraft({ ...draft, theme: t })}
                    className={`h-7 px-3 rounded text-[12.5px] font-medium capitalize transition-colors ${
                      draft.theme === t
                        ? "bg-[#111827] text-white dark:bg-[#F3F4F6] dark:text-[#0D0F12]"
                        : "text-[#6B7280] dark:text-[#9CA3AF] hover:text-[#111827] dark:hover:text-[#F3F4F6]"
                    }`}
                  >
                    {t}
                  </button>
                ))}
              </div>
            </div>

            <label className="flex items-center gap-2.5 cursor-pointer select-none">
              <input
                type="checkbox"
                checked={draft.minimize_to_tray}
                onChange={(e) => setDraft({ ...draft, minimize_to_tray: e.target.checked })}
                className="w-4 h-4 rounded accent-[#111827] dark:accent-[#F3F4F6]"
              />
              <span className="text-[13px] text-[#111827] dark:text-[#F3F4F6]">
                Keep running in system tray when window closes
              </span>
            </label>
          </section>

          {/* Section 4: Updates */}
          <section className="py-6 space-y-4">
            <div className="flex flex-wrap items-start justify-between gap-4">
              <div>
                <h2 className="font-display text-[15px] font-semibold text-[#111827] dark:text-[#F3F4F6]">
                  Updates
                </h2>
                <p className="mt-0.5 text-[13px] text-[#6B7280] dark:text-[#9CA3AF]">
                  Silent startup check against GitHub Releases for desktop installers and Android APK builds.
                </p>
              </div>
              <div className="font-mono-num text-[12px] text-[#6B7280] dark:text-[#9CA3AF] shrink-0">
                Installed v{version}
              </div>
            </div>

            <div className="grid grid-cols-1 sm:grid-cols-2 gap-4 items-end">
              <div>
                <label className="block text-[12px] font-medium text-[#374151] dark:text-[#D1D5DB] mb-1.5">
                  GitHub Releases Repository
                </label>
                <input
                  type="text"
                  value={draft.github_repo}
                  onChange={(e) => setDraft({ ...draft, github_repo: e.target.value })}
                  placeholder="Naachhoooooo/melora"
                  className="w-full h-9 px-3 rounded-md font-mono-num text-[12.5px] bg-[#FFFFFF] dark:bg-[#14171D] border border-[#E5E7EB] dark:border-[#2A303C] text-[#111827] dark:text-[#F3F4F6]"
                />
              </div>

              <div className="flex items-center gap-2">
                <button
                  type="button"
                  onClick={() => void handleCheckUpdates()}
                  disabled={checkingUpdates}
                  className="h-9 px-3.5 rounded-md text-[12.5px] font-medium whitespace-nowrap shrink-0 border border-[#E5E7EB] dark:border-[#2A303C] bg-[#FFFFFF] dark:bg-[#14171D] text-[#111827] dark:text-[#F3F4F6] hover:bg-[#F3F4F6] dark:hover:bg-[#1E232D] disabled:opacity-50 inline-flex items-center gap-1.5 transition-colors"
                >
                  <RefreshCw className={`w-3.5 h-3.5 ${checkingUpdates ? "animate-spin" : ""}`} />
                  <span>{checkingUpdates ? "Checking..." : "Check for Updates"}</span>
                </button>

                {updateInfo?.update_available ? (
                  <button
                    type="button"
                    disabled={installingUpdate}
                    onClick={() => void onInstallUpdate(updateInfo)}
                    className="h-9 px-3.5 rounded-md text-[12.5px] font-medium whitespace-nowrap shrink-0 bg-[#111827] text-white dark:bg-[#F3F4F6] dark:text-[#0D0F12] hover:opacity-90 disabled:opacity-50 inline-flex items-center gap-1.5 transition-opacity"
                  >
                    <Download className="w-3.5 h-3.5" />
                    <span>
                      {installingUpdate
                        ? "Downloading..."
                        : bridge.platform === "android" || bridge.platform === "ios"
                          ? "Download APK"
                          : "Install Update"}
                    </span>
                  </button>
                ) : null}
              </div>
            </div>

            <label className="flex items-center gap-2.5 cursor-pointer select-none">
              <input
                type="checkbox"
                checked={draft.auto_check_updates}
                onChange={(e) => setDraft({ ...draft, auto_check_updates: e.target.checked })}
                className="w-4 h-4 rounded accent-[#111827] dark:accent-[#F3F4F6]"
              />
              <span className="text-[13px] text-[#111827] dark:text-[#F3F4F6]">
                Check for updates silently on startup
              </span>
            </label>

            {updateInfo ? (
              <div className="flex flex-wrap items-center justify-between gap-3 pt-1 text-[12.5px]">
                <div className="flex flex-wrap items-center gap-x-2 gap-y-1">
                  {updateInfo.error ? (
                    <span className="text-[#B91C1C] dark:text-[#FCA5A5]">{updateInfo.error}</span>
                  ) : updateInfo.update_available ? (
                    <>
                      <span className="font-medium text-[#111827] dark:text-[#F3F4F6]">
                        Update ready
                      </span>
                      <span className="text-[#9CA3AF] dark:text-[#6B7280]" aria-hidden="true">
                        ·
                      </span>
                      <span className="font-mono-num text-[#6B7280] dark:text-[#9CA3AF]">
                        v{updateInfo.current_version} -&gt; v{updateInfo.latest_version}
                      </span>
                    </>
                  ) : (
                    <>
                      <span className="text-[#15803D] dark:text-[#86EFAC] font-medium">
                        Up to date
                      </span>
                      <span className="text-[#9CA3AF] dark:text-[#6B7280]" aria-hidden="true">
                        ·
                      </span>
                      <span className="font-mono-num text-[#6B7280] dark:text-[#9CA3AF]">
                        v{updateInfo.latest_version}
                      </span>
                    </>
                  )}
                  {updateNotice ? (
                    <>
                      <span className="text-[#9CA3AF] dark:text-[#6B7280]" aria-hidden="true">
                        ·
                      </span>
                      <span className="text-[#D97706] dark:text-[#F59E0B]">{updateNotice}</span>
                    </>
                  ) : null}
                </div>

                {updateInfo.release_url ? (
                  <button
                    type="button"
                    onClick={() => void bridge.openExternalUrl(updateInfo.release_url)}
                    className="text-[12px] font-medium text-[#6B7280] dark:text-[#9CA3AF] hover:text-[#111827] dark:hover:text-[#F3F4F6] inline-flex items-center gap-1 whitespace-nowrap shrink-0 transition-colors"
                  >
                    <span>GitHub Releases</span>
                    <ArrowUpRight className="w-3 h-3" />
                  </button>
                ) : null}
              </div>
            ) : null}
          </section>

          {/* Section 5: Advanced Disclosure (Collapsed by default) */}
          <section className="py-6">
            <button
              type="button"
              onClick={() => setAdvancedOpen((o) => !o)}
              className="w-full flex items-center justify-between text-left"
            >
              <span className="flex items-center gap-2 font-display text-[15px] font-semibold text-[#111827] dark:text-[#F3F4F6]">
                {advancedOpen ? (
                  <ChevronDown className="w-4 h-4 text-[#6B7280]" />
                ) : (
                  <ChevronRight className="w-4 h-4 text-[#6B7280]" />
                )}
                Advanced
              </span>
              <span className="text-[12.5px] text-[#6B7280] dark:text-[#9CA3AF]">
                Prefetch, YouTube cookies, rate limits
              </span>
            </button>

            {advancedOpen ? (
              <div className="mt-5 space-y-4">
                <div className="grid grid-cols-1 sm:grid-cols-2 gap-4">
                  <div>
                    <label className="block text-[12px] font-medium text-[#374151] dark:text-[#D1D5DB] mb-1.5">
                      Lookahead Prefetch Depth (1–4)
                    </label>
                    <input
                      type="number"
                      min={1}
                      max={4}
                      value={draft.prefetch_depth}
                      onChange={(e) =>
                        setDraft({
                          ...draft,
                          prefetch_depth: Math.max(1, Math.min(4, Number(e.target.value) || 2)),
                        })
                      }
                      className="w-full h-9 px-3 rounded-md font-mono-num text-[13px] bg-[#FFFFFF] dark:bg-[#14171D] border border-[#E5E7EB] dark:border-[#2A303C] text-[#111827] dark:text-[#F3F4F6]"
                    />
                  </div>
                  <div>
                    <label className="block text-[12px] font-medium text-[#374151] dark:text-[#D1D5DB] mb-1.5">
                      YouTube Fallback Cookies Browser (optional)
                    </label>
                    <input
                      type="text"
                      value={draft.cookies_browser || ""}
                      onChange={(e) =>
                        setDraft({
                          ...draft,
                          cookies_browser: e.target.value.trim() || null,
                        })
                      }
                      placeholder="e.g. firefox, chrome, edge"
                      className="w-full h-9 px-3 rounded-md text-[13px] bg-[#FFFFFF] dark:bg-[#14171D] border border-[#E5E7EB] dark:border-[#2A303C] text-[#111827] dark:text-[#F3F4F6]"
                    />
                  </div>
                </div>

                <div>
                  <label className="block text-[12px] font-medium text-[#374151] dark:text-[#D1D5DB] mb-1.5">
                    YouTube Fallback cookies.txt Path (optional)
                  </label>
                  <input
                    type="text"
                    value={draft.cookies_file || ""}
                    onChange={(e) =>
                      setDraft({
                        ...draft,
                        cookies_file: e.target.value.trim() || null,
                      })
                    }
                    placeholder="/path/to/cookies.txt"
                    className="w-full h-9 px-3 rounded-md font-mono-num text-[12.5px] bg-[#FFFFFF] dark:bg-[#14171D] border border-[#E5E7EB] dark:border-[#2A303C] text-[#111827] dark:text-[#F3F4F6]"
                  />
                </div>

                <label className="flex items-center gap-2.5 cursor-pointer select-none">
                  <input
                    type="checkbox"
                    checked={draft.enable_musicbrainz}
                    onChange={(e) => setDraft({ ...draft, enable_musicbrainz: e.target.checked })}
                    className="w-4 h-4 rounded accent-[#111827] dark:accent-[#F3F4F6]"
                  />
                  <span className="text-[13px] text-[#111827] dark:text-[#F3F4F6]">
                    Enable MusicBrainz ISRC enrichment for YouTube fallback matching
                  </span>
                </label>

                <div className="pt-3 border-t border-[#F3F4F6] dark:border-[#1D222B] flex flex-wrap items-center gap-6 text-[12px] text-[#6B7280] dark:text-[#9CA3AF]">
                  <span>
                    Frontend Bucket:{" "}
                    <strong className="font-mono-num text-[#111827] dark:text-[#F3F4F6]">
                      {snapshot.frontend_rpm} / 20 rpm
                    </strong>
                  </span>
                  <span>
                    Backend Bucket:{" "}
                    <strong className="font-mono-num text-[#111827] dark:text-[#F3F4F6]">
                      {snapshot.backend_rpm} / 19 rpm
                    </strong>
                  </span>
                  <span>
                    Heartbeat Age:{" "}
                    <strong className="font-mono-num text-[#111827] dark:text-[#F3F4F6]">
                      {snapshot.last_hb_age}s
                    </strong>
                  </span>
                </div>
              </div>
            ) : null}
          </section>
        </div>
      </div>
    </div>
  );
}
