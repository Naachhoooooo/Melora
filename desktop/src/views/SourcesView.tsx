import { ArrowRight, ExternalLink, RefreshCw } from "lucide-react";
import { useEffect, useRef, useState } from "react";
import { TopBar } from "../components/TopBar";
import type { NodeBridge } from "../lib/bridge";
import type {
  NodeConfig,
  SourcesPayload,
  TidalDeviceAuthStart,
} from "../types/node";

interface SourcesViewProps {
  bridge: NodeBridge;
  config: NodeConfig;
  sources: SourcesPayload;
  onSourcesUpdated: (next: SourcesPayload, nextConfig?: NodeConfig) => void;
}

type AccountDrawer = null | "tidal" | "qobuz" | "deezer";

export function SourcesView({
  bridge,
  config,
  sources,
  onSourcesUpdated,
}: SourcesViewProps) {
  const [probing, setProbing] = useState(false);
  const [manifestUrl, setManifestUrl] = useState(sources.mirror_manifest_url || "");
  const [savingManifest, setSavingManifest] = useState(false);
  const [feedback, setFeedback] = useState<{ tone: "ok" | "err"; text: string } | null>(null);

  const [drawer, setDrawer] = useState<AccountDrawer>(null);
  const [tidalFlow, setTidalFlow] = useState<TidalDeviceAuthStart | null>(null);
  const [tidalBusy, setTidalBusy] = useState(false);
  const tidalTimerRef = useRef<number | null>(null);

  const [qobuzToken, setQobuzToken] = useState("");
  const [qobuzAppId, setQobuzAppId] = useState("");
  const [qobuzLabel, setQobuzLabel] = useState("");
  const [deezerArl, setDeezerArl] = useState("");
  const [deezerLabel, setDeezerLabel] = useState("");
  const [accountBusy, setAccountBusy] = useState(false);

  useEffect(() => {
    setManifestUrl(sources.mirror_manifest_url || "");
  }, [sources.mirror_manifest_url]);

  useEffect(() => {
    return () => {
      if (tidalTimerRef.current !== null) {
        window.clearInterval(tidalTimerRef.current);
      }
    };
  }, []);

  const stopTidalPolling = () => {
    if (tidalTimerRef.current !== null) {
      window.clearInterval(tidalTimerRef.current);
      tidalTimerRef.current = null;
    }
  };

  const handleToggleLossless = async (enabled: boolean) => {
    setFeedback(null);
    try {
      const res = await bridge.updateSettings({ lossless_enabled: enabled });
      onSourcesUpdated(res.sources, res.config);
    } catch (err) {
      setFeedback({
        tone: "err",
        text: err instanceof Error ? err.message : "Could not update lossless toggle",
      });
    }
  };

  const handleProbeMirrors = async () => {
    setFeedback(null);
    setProbing(true);
    try {
      const res = await bridge.probeMirrors();
      onSourcesUpdated({ ...sources, mirrors: res.mirrors });
      const healthy = res.mirrors.filter((m) => m.status === "ready").length;
      setFeedback({
        tone: "ok",
        text: `Probed ${res.mirrors.length} mirrors · ${healthy} ready`,
      });
    } catch (err) {
      setFeedback({
        tone: "err",
        text: err instanceof Error ? err.message : "Mirror probe failed",
      });
    } finally {
      setProbing(false);
    }
  };

  const handleSaveManifest = async () => {
    setFeedback(null);
    setSavingManifest(true);
    try {
      const res = await bridge.updateSettings({ mirror_manifest_url: manifestUrl.trim() });
      onSourcesUpdated(res.sources, res.config);
      setFeedback({
        tone: "ok",
        text: manifestUrl.trim()
          ? "Custom HTTPS mirror manifest saved"
          : "Reverted to built-in zero-config mirror pool",
      });
    } catch (err) {
      setFeedback({
        tone: "err",
        text: err instanceof Error ? err.message : "Invalid manifest URL",
      });
    } finally {
      setSavingManifest(false);
    }
  };

  const handleStartTidal = async () => {
    stopTidalPolling();
    setDrawer("tidal");
    setTidalFlow(null);
    setTidalBusy(true);
    setFeedback(null);
    try {
      const flow = await bridge.startTidalAuth();
      setTidalFlow(flow);
      const intervalMs = Math.max(2000, (flow.interval || 3) * 1000);
      tidalTimerRef.current = window.setInterval(async () => {
        try {
          const poll = await bridge.pollTidalAuth(flow.device_code);
          if (poll.status === "connected") {
            stopTidalPolling();
            onSourcesUpdated({ ...sources, accounts: poll.accounts });
            setDrawer(null);
            setTidalFlow(null);
            setFeedback({
              tone: "ok",
              text: `Tidal connected (${poll.account_label || "OS Keyring"})`,
            });
          } else if (poll.status === "failed") {
            stopTidalPolling();
            setFeedback({ tone: "err", text: poll.error || "Tidal authorization denied" });
            setDrawer(null);
          }
        } catch {
          // Keep polling until user cancels
        }
      }, intervalMs);
    } catch (err) {
      setFeedback({
        tone: "err",
        text: err instanceof Error ? err.message : "Could not start Tidal sign-in",
      });
      setDrawer(null);
    } finally {
      setTidalBusy(false);
    }
  };

  const handleSaveQobuz = async () => {
    setAccountBusy(true);
    setFeedback(null);
    try {
      const res = await bridge.connectQobuz(qobuzToken, qobuzAppId, qobuzLabel);
      onSourcesUpdated({ ...sources, accounts: res.accounts });
      setQobuzToken("");
      setQobuzAppId("");
      setQobuzLabel("");
      setDrawer(null);
      setFeedback({ tone: "ok", text: "Qobuz credentials stored in OS Keyring" });
    } catch (err) {
      setFeedback({
        tone: "err",
        text: err instanceof Error ? err.message : "Could not save Qobuz credentials",
      });
    } finally {
      setAccountBusy(false);
    }
  };

  const handleSaveDeezer = async () => {
    setAccountBusy(true);
    setFeedback(null);
    try {
      const res = await bridge.connectDeezer(deezerArl, deezerLabel);
      onSourcesUpdated({ ...sources, accounts: res.accounts });
      setDeezerArl("");
      setDeezerLabel("");
      setDrawer(null);
      setFeedback({ tone: "ok", text: "Deezer ARL stored in OS Keyring" });
    } catch (err) {
      setFeedback({
        tone: "err",
        text: err instanceof Error ? err.message : "Could not save Deezer ARL",
      });
    } finally {
      setAccountBusy(false);
    }
  };

  const handleDisconnect = async (provider: "tidal" | "qobuz" | "deezer") => {
    setFeedback(null);
    try {
      const res = await bridge.disconnectAccount(provider);
      onSourcesUpdated({ ...sources, accounts: res.accounts });
      setFeedback({ tone: "ok", text: `${provider[0].toUpperCase()}${provider.slice(1)} disconnected` });
    } catch (err) {
      setFeedback({
        tone: "err",
        text: err instanceof Error ? err.message : "Failed to remove credentials",
      });
    }
  };

  return (
    <div className="flex flex-col h-full min-h-0">
      <TopBar
        title="Sources"
        subtitle="Hybrid lossless acquisition & official accounts"
        action={
          <button
            type="button"
            onClick={handleProbeMirrors}
            disabled={probing}
            className="h-8 px-3.5 rounded-md text-[13px] font-medium whitespace-nowrap bg-[#111827] text-white dark:bg-[#F3F4F6] dark:text-[#0D0F12] hover:opacity-90 disabled:opacity-50 inline-flex items-center gap-1.5 transition-opacity"
          >
            <RefreshCw className={`w-3.5 h-3.5 ${probing ? "animate-spin" : ""}`} />
            {probing ? "Testing..." : "Test Sources"}
          </button>
        }
      />

      <div className="flex-1 overflow-y-auto px-8 py-6">
        <div className="max-w-[920px] space-y-8">
          {feedback ? (
            <div
              className={`px-4 py-3 rounded-lg text-[13px] border ${
                feedback.tone === "ok"
                  ? "border-[#16A34A]/30 bg-[#F0FDF4] dark:bg-[#112418] text-[#15803D] dark:text-[#86EFAC]"
                  : "border-[#DC2626]/30 bg-[#FEF2F2] dark:bg-[#2A1416] text-[#B91C1C] dark:text-[#FCA5A5]"
              }`}
            >
              {feedback.text}
            </div>
          ) : null}

          {/* Acquisition Waterfall */}
          <section className="space-y-4">
            <div className="flex items-start justify-between gap-4">
              <div>
                <h2 className="font-display text-[15px] font-semibold text-[#111827] dark:text-[#F3F4F6]">
                  Automatic Lossless Acquisition
                </h2>
                <p className="mt-1 text-[13px] text-[#6B7280] dark:text-[#9CA3AF]">
                  Resolves Spotify tracks via Songlink &amp; ISRC, downloads verified native FLAC to
                  your local vault, and encodes 16-bit ALAC for Telegram.
                </p>
              </div>
              <label className="inline-flex items-center gap-2 text-[13px] font-medium text-[#111827] dark:text-[#F3F4F6] cursor-pointer shrink-0 select-none">
                <input
                  type="checkbox"
                  checked={config.lossless_enabled}
                  onChange={(e) => handleToggleLossless(e.target.checked)}
                  className="w-4 h-4 rounded accent-[#111827] dark:accent-[#F3F4F6]"
                />
                <span>Enabled</span>
              </label>
            </div>

            <div className="rounded-lg border border-[#E5E7EB] dark:border-[#232832] bg-[#FFFFFF] dark:bg-[#14171D] px-5 py-3.5 flex flex-wrap items-center gap-3 text-[13px]">
              <span className="font-medium text-[#111827] dark:text-[#F3F4F6]">Local FLAC Vault</span>
              <ArrowRight className="w-3.5 h-3.5 text-[#9CA3AF]" />
              <span className="font-medium text-[#111827] dark:text-[#F3F4F6]">
                Official Accounts
              </span>
              <ArrowRight className="w-3.5 h-3.5 text-[#9CA3AF]" />
              <span className="font-medium text-[#111827] dark:text-[#F3F4F6]">
                Zero-Config Mirrors
              </span>
              <ArrowRight className="w-3.5 h-3.5 text-[#9CA3AF]" />
              <span className="text-[#6B7280] dark:text-[#9CA3AF]">YouTube Music Fallback</span>
            </div>
          </section>

          {/* Built-in Lossless Mirrors */}
          <section className="space-y-3">
            <div>
              <h2 className="font-display text-[15px] font-semibold text-[#111827] dark:text-[#F3F4F6]">
                Lossless Mirrors
              </h2>
              <p className="mt-1 text-[13px] text-[#6B7280] dark:text-[#9CA3AF]">
                Automatically ranked by latency with an adaptive circuit breaker when a relay hits
                rate limits.
              </p>
            </div>

            <div className="rounded-lg border border-[#E5E7EB] dark:border-[#232832] bg-[#FFFFFF] dark:bg-[#14171D] overflow-hidden">
              <table className="w-full text-left border-collapse">
                <thead>
                  <tr className="border-b border-[#E5E7EB] dark:border-[#232832] text-[12px] font-medium text-[#6B7280] dark:text-[#9CA3AF]">
                    <th className="py-2.5 px-4 font-medium">Mirror</th>
                    <th className="py-2.5 px-4 font-medium">Catalog</th>
                    <th className="py-2.5 px-4 font-medium">Endpoint</th>
                    <th className="py-2.5 px-4 font-medium">Status</th>
                    <th className="py-2.5 px-4 font-medium text-right">Latency</th>
                  </tr>
                </thead>
                <tbody className="divide-y divide-[#F3F4F6] dark:divide-[#1D222B] text-[13px]">
                  {sources.mirrors.map((m) => (
                    <tr key={m.id} className="h-[40px]">
                      <td className="px-4 font-medium text-[#111827] dark:text-[#F3F4F6]">
                        {m.name}
                      </td>
                      <td className="px-4 capitalize text-[#6B7280] dark:text-[#9CA3AF]">
                        {m.provider}
                      </td>
                      <td className="px-4 font-mono-num text-[12px] text-[#6B7280] dark:text-[#9CA3AF]">
                        {m.host}
                      </td>
                      <td className="px-4">
                        <span
                          className={`text-[12.5px] font-medium ${
                            m.status === "ready"
                              ? "text-[#16A34A] dark:text-[#22C55E]"
                              : m.status === "cooldown"
                                ? "text-[#D97706] dark:text-[#FBBF24]"
                                : "text-[#DC2626] dark:text-[#F87171]"
                          }`}
                        >
                          {m.status === "ready"
                            ? "Ready"
                            : m.status === "cooldown"
                              ? `Cooldown${m.cooldown_sec > 0 ? ` (${m.cooldown_sec}s)` : ""}`
                              : "Unreachable"}
                        </span>
                      </td>
                      <td className="px-4 text-right font-mono-num text-[12.5px] text-[#374151] dark:text-[#D1D5DB]">
                        {m.latency_ms > 0 ? `${m.latency_ms} ms` : "-"}
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>

            <div className="pt-1 flex flex-col sm:flex-row items-stretch sm:items-center gap-2">
              <input
                type="url"
                value={manifestUrl}
                onChange={(e) => setManifestUrl(e.target.value)}
                placeholder="Optional HTTPS JSON mirror manifest URL (leave blank for built-in pool)"
                className="flex-1 h-9 px-3 rounded-md text-[13px] bg-[#FFFFFF] dark:bg-[#14171D] border border-[#E5E7EB] dark:border-[#2A303C] text-[#111827] dark:text-[#F3F4F6] focus:outline-none focus:border-[#111827] dark:focus:border-[#F3F4F6]"
              />
              <button
                type="button"
                onClick={handleSaveManifest}
                disabled={savingManifest}
                className="h-9 px-3.5 rounded-md text-[13px] font-medium whitespace-nowrap border border-[#E5E7EB] dark:border-[#2A303C] bg-[#FFFFFF] dark:bg-[#14171D] text-[#111827] dark:text-[#F3F4F6] hover:bg-[#F3F4F6] dark:hover:bg-[#1E232D] disabled:opacity-50 transition-colors"
              >
                {savingManifest ? "Saving..." : "Save Manifest"}
              </button>
            </div>
          </section>

          {/* Optional Official Accounts */}
          <section className="space-y-3">
            <div>
              <h2 className="font-display text-[15px] font-semibold text-[#111827] dark:text-[#F3F4F6]">
                Official Streaming Accounts (Optional)
              </h2>
              <p className="mt-1 text-[13px] text-[#6B7280] dark:text-[#9CA3AF]">
                Sign in with your own lossless subscription for guaranteed reliability. Tokens are
                stored strictly in your OS Keyring.
              </p>
            </div>

            <div className="rounded-lg border border-[#E5E7EB] dark:border-[#232832] bg-[#FFFFFF] dark:bg-[#14171D] divide-y divide-[#E5E7EB] dark:divide-[#232832]">
              {/* Tidal Row */}
              <div className="p-4">
                <div className="flex items-center justify-between gap-4">
                  <div className="min-w-0">
                    <div className="text-[14px] font-medium text-[#111827] dark:text-[#F3F4F6]">
                      Tidal
                    </div>
                    <div className="text-[12.5px] text-[#6B7280] dark:text-[#9CA3AF]">
                      {sources.accounts.tidal.connected
                        ? `Connected · ${sources.accounts.tidal.label} · ${sources.accounts.tidal.quality}`
                        : "OAuth Device Code sign-in · FLAC 16-bit / 24-bit"}
                    </div>
                  </div>
                  {sources.accounts.tidal.connected ? (
                    <button
                      type="button"
                      onClick={() => handleDisconnect("tidal")}
                      className="h-8 px-3 rounded-md text-[12.5px] font-medium whitespace-nowrap border border-[#E5E7EB] dark:border-[#2A303C] text-[#DC2626] dark:text-[#F87171] hover:bg-[#FEF2F2] dark:hover:bg-[#2A1416] transition-colors"
                    >
                      Disconnect
                    </button>
                  ) : (
                    <button
                      type="button"
                      onClick={handleStartTidal}
                      disabled={tidalBusy}
                      className="h-8 px-3.5 rounded-md text-[12.5px] font-medium whitespace-nowrap border border-[#E5E7EB] dark:border-[#2A303C] text-[#111827] dark:text-[#F3F4F6] hover:bg-[#F3F4F6] dark:hover:bg-[#1E232D] transition-colors"
                    >
                      {tidalBusy ? "Starting..." : "Sign in"}
                    </button>
                  )}
                </div>

                {drawer === "tidal" && tidalFlow ? (
                  <div className="mt-4 pt-4 border-t border-[#F3F4F6] dark:border-[#1D222B] flex flex-wrap items-center justify-between gap-4">
                    <div>
                      <div className="text-[12px] text-[#6B7280] dark:text-[#9CA3AF]">
                        Enter this code at Tidal to authorize Melora Node:
                      </div>
                      <div className="mt-1 font-mono-num text-[20px] font-semibold tracking-wider text-[#111827] dark:text-[#F3F4F6]">
                        {tidalFlow.user_code}
                      </div>
                      <div className="mt-1 text-[12px] text-[#6B7280] dark:text-[#9CA3AF]">
                        Waiting for browser confirmation...
                      </div>
                    </div>
                    <div className="flex items-center gap-2">
                      <button
                        type="button"
                        onClick={() => void bridge.openExternalUrl(tidalFlow.verification_uri)}
                        className="h-8 px-3 rounded-md text-[12.5px] font-medium whitespace-nowrap bg-[#111827] text-white dark:bg-[#F3F4F6] dark:text-[#0D0F12] inline-flex items-center gap-1.5"
                      >
                        Open link.tidal.com
                        <ExternalLink className="w-3.5 h-3.5" />
                      </button>
                      <button
                        type="button"
                        onClick={() => {
                          stopTidalPolling();
                          setDrawer(null);
                          setTidalFlow(null);
                        }}
                        className="h-8 px-3 rounded-md text-[12.5px] font-medium whitespace-nowrap border border-[#E5E7EB] dark:border-[#2A303C] text-[#6B7280] dark:text-[#9CA3AF]"
                      >
                        Cancel
                      </button>
                    </div>
                  </div>
                ) : null}
              </div>

              {/* Qobuz Row */}
              <div className="p-4">
                <div className="flex items-center justify-between gap-4">
                  <div className="min-w-0">
                    <div className="text-[14px] font-medium text-[#111827] dark:text-[#F3F4F6]">
                      Qobuz
                    </div>
                    <div className="text-[12.5px] text-[#6B7280] dark:text-[#9CA3AF]">
                      {sources.accounts.qobuz.connected
                        ? `Connected · ${sources.accounts.qobuz.label} · ${sources.accounts.qobuz.quality}`
                        : "User Auth Token + App ID · Studio FLAC"}
                    </div>
                  </div>
                  {sources.accounts.qobuz.connected ? (
                    <button
                      type="button"
                      onClick={() => handleDisconnect("qobuz")}
                      className="h-8 px-3 rounded-md text-[12.5px] font-medium whitespace-nowrap border border-[#E5E7EB] dark:border-[#2A303C] text-[#DC2626] dark:text-[#F87171] hover:bg-[#FEF2F2] dark:hover:bg-[#2A1416] transition-colors"
                    >
                      Disconnect
                    </button>
                  ) : (
                    <button
                      type="button"
                      onClick={() => setDrawer(drawer === "qobuz" ? null : "qobuz")}
                      className="h-8 px-3.5 rounded-md text-[12.5px] font-medium whitespace-nowrap border border-[#E5E7EB] dark:border-[#2A303C] text-[#111827] dark:text-[#F3F4F6] hover:bg-[#F3F4F6] dark:hover:bg-[#1E232D] transition-colors"
                    >
                      {drawer === "qobuz" ? "Close" : "Connect"}
                    </button>
                  )}
                </div>

                {drawer === "qobuz" ? (
                  <div className="mt-4 pt-4 border-t border-[#F3F4F6] dark:border-[#1D222B] grid grid-cols-1 sm:grid-cols-3 gap-3">
                    <input
                      type="password"
                      value={qobuzToken}
                      onChange={(e) => setQobuzToken(e.target.value)}
                      placeholder="User Auth Token"
                      className="h-9 px-3 rounded-md text-[13px] bg-[#FAFAFA] dark:bg-[#0D0F12] border border-[#E5E7EB] dark:border-[#2A303C] text-[#111827] dark:text-[#F3F4F6]"
                    />
                    <input
                      type="text"
                      value={qobuzAppId}
                      onChange={(e) => setQobuzAppId(e.target.value)}
                      placeholder="App ID"
                      className="h-9 px-3 rounded-md text-[13px] bg-[#FAFAFA] dark:bg-[#0D0F12] border border-[#E5E7EB] dark:border-[#2A303C] text-[#111827] dark:text-[#F3F4F6]"
                    />
                    <div className="flex gap-2">
                      <input
                        type="text"
                        value={qobuzLabel}
                        onChange={(e) => setQobuzLabel(e.target.value)}
                        placeholder="Label (optional)"
                        className="flex-1 min-w-0 h-9 px-3 rounded-md text-[13px] bg-[#FAFAFA] dark:bg-[#0D0F12] border border-[#E5E7EB] dark:border-[#2A303C] text-[#111827] dark:text-[#F3F4F6]"
                      />
                      <button
                        type="button"
                        onClick={handleSaveQobuz}
                        disabled={accountBusy}
                        className="h-9 px-3.5 rounded-md text-[13px] font-medium whitespace-nowrap bg-[#111827] text-white dark:bg-[#F3F4F6] dark:text-[#0D0F12]"
                      >
                        Save
                      </button>
                    </div>
                  </div>
                ) : null}
              </div>

              {/* Deezer Row */}
              <div className="p-4">
                <div className="flex items-center justify-between gap-4">
                  <div className="min-w-0">
                    <div className="text-[14px] font-medium text-[#111827] dark:text-[#F3F4F6]">
                      Deezer
                    </div>
                    <div className="text-[12.5px] text-[#6B7280] dark:text-[#9CA3AF]">
                      {sources.accounts.deezer.connected
                        ? `Connected · ${sources.accounts.deezer.label} · ${sources.accounts.deezer.quality}`
                        : "HiFi ARL Cookie · FLAC 16-bit / 44.1 kHz"}
                    </div>
                  </div>
                  {sources.accounts.deezer.connected ? (
                    <button
                      type="button"
                      onClick={() => handleDisconnect("deezer")}
                      className="h-8 px-3 rounded-md text-[12.5px] font-medium whitespace-nowrap border border-[#E5E7EB] dark:border-[#2A303C] text-[#DC2626] dark:text-[#F87171] hover:bg-[#FEF2F2] dark:hover:bg-[#2A1416] transition-colors"
                    >
                      Disconnect
                    </button>
                  ) : (
                    <button
                      type="button"
                      onClick={() => setDrawer(drawer === "deezer" ? null : "deezer")}
                      className="h-8 px-3.5 rounded-md text-[12.5px] font-medium whitespace-nowrap border border-[#E5E7EB] dark:border-[#2A303C] text-[#111827] dark:text-[#F3F4F6] hover:bg-[#F3F4F6] dark:hover:bg-[#1E232D] transition-colors"
                    >
                      {drawer === "deezer" ? "Close" : "Connect"}
                    </button>
                  )}
                </div>

                {drawer === "deezer" ? (
                  <div className="mt-4 pt-4 border-t border-[#F3F4F6] dark:border-[#1D222B] flex flex-col sm:flex-row gap-3">
                    <input
                      type="password"
                      value={deezerArl}
                      onChange={(e) => setDeezerArl(e.target.value)}
                      placeholder="Deezer ARL token"
                      className="flex-1 h-9 px-3 rounded-md text-[13px] bg-[#FAFAFA] dark:bg-[#0D0F12] border border-[#E5E7EB] dark:border-[#2A303C] text-[#111827] dark:text-[#F3F4F6]"
                    />
                    <input
                      type="text"
                      value={deezerLabel}
                      onChange={(e) => setDeezerLabel(e.target.value)}
                      placeholder="Label (optional)"
                      className="sm:w-44 h-9 px-3 rounded-md text-[13px] bg-[#FAFAFA] dark:bg-[#0D0F12] border border-[#E5E7EB] dark:border-[#2A303C] text-[#111827] dark:text-[#F3F4F6]"
                    />
                    <button
                      type="button"
                      onClick={handleSaveDeezer}
                      disabled={accountBusy}
                      className="h-9 px-3.5 rounded-md text-[13px] font-medium whitespace-nowrap bg-[#111827] text-white dark:bg-[#F3F4F6] dark:text-[#0D0F12]"
                    >
                      Save
                    </button>
                  </div>
                ) : null}
              </div>
            </div>
          </section>
        </div>
      </div>
    </div>
  );
}
