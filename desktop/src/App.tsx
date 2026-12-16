import { ArrowUpRight, Download, X } from "lucide-react";
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { Sidebar } from "./components/Sidebar";
import { NodeBridge } from "./lib/bridge";
import type {
  BootstrapPayload,
  HandshakeInfo,
  LiveSnapshot,
  NavSection,
  NodeConfig,
  NodeLifecycleState,
  RunEvent,
  SessionSummary,
  SourcesPayload,
  ThemePreference,
  UpdateCheckResult,
} from "./types/node";
import { LibraryView } from "./views/LibraryView";
import { OnboardingView } from "./views/OnboardingView";
import { RemoteConnectView } from "./views/RemoteConnectView";
import { SettingsView } from "./views/SettingsView";
import { SourcesView } from "./views/SourcesView";
import { SyncView } from "./views/SyncView";

function resolveDark(pref: ThemePreference): boolean {
  if (pref === "dark") return true;
  if (pref === "light") return false;
  return window.matchMedia && window.matchMedia("(prefers-color-scheme: dark)").matches;
}

export function App() {
  const bridge = useMemo(() => new NodeBridge(), []);
  const [boot, setBoot] = useState<BootstrapPayload | null>(null);
  const [bootError, setBootError] = useState("");
  const [needsRemoteConnect, setNeedsRemoteConnect] = useState(false);
  const [nav, setNav] = useState<NavSection>("sync");

  const [paired, setPaired] = useState(false);
  const [config, setConfig] = useState<NodeConfig | null>(null);
  const [registrationString, setRegistrationString] = useState("");
  const [state, setState] = useState<NodeLifecycleState>("idle");
  const [handshake, setHandshake] = useState<HandshakeInfo | null>(null);
  const [snapshot, setSnapshot] = useState<LiveSnapshot | null>(null);
  const [events, setEvents] = useState<RunEvent[]>([]);
  const [lastSummary, setLastSummary] = useState<SessionSummary | null>(null);
  const [sources, setSources] = useState<SourcesPayload | null>(null);
  const [errorBanner, setErrorBanner] = useState("");
  const [themePref, setThemePref] = useState<ThemePreference>("system");
  const [isDark, setIsDark] = useState(() => resolveDark("system"));
  const [updateInfo, setUpdateInfo] = useState<UpdateCheckResult | null>(null);
  const [updateDismissed, setUpdateDismissed] = useState(false);
  const [installingUpdate, setInstallingUpdate] = useState(false);
  const [updateNotice, setUpdateNotice] = useState("");
  const initializedRef = useRef(false);
  const startupUpdateCheckedRef = useRef(false);

  // Synchronize Tailwind v4 `.dark` root class with ThemePreference
  useEffect(() => {
    const apply = () => {
      const dark = resolveDark(themePref);
      setIsDark(dark);
      document.documentElement.classList.toggle("dark", dark);
    };
    apply();
    if (themePref !== "system" || !window.matchMedia) return;
    const mq = window.matchMedia("(prefers-color-scheme: dark)");
    mq.addEventListener("change", apply);
    return () => mq.removeEventListener("change", apply);
  }, [themePref]);

  useEffect(() => {
    if (initializedRef.current) return;
    initializedRef.current = true;

    const unsub = bridge.subscribe((type, payload) => {
      if (type === "state") {
        const p = payload as { state: NodeLifecycleState };
        setState(p.state);
      } else if (type === "handshake") {
        const p = payload as HandshakeInfo & { cancelled?: boolean; approved?: boolean };
        if (p.cancelled || p.approved) {
          setHandshake(null);
        } else if (p.session_id) {
          setHandshake(p);
        }
      } else if (type === "snapshot") {
        setSnapshot(payload as LiveSnapshot);
      } else if (type === "event") {
        setEvents((prev) => [...prev.slice(-299), payload as RunEvent]);
      } else if (type === "summary") {
        setLastSummary(payload as SessionSummary);
      } else if (type === "error") {
        const p = payload as { message: string };
        setErrorBanner(p.message);
      }
    });

    const hydrateBootstrap = (data: BootstrapPayload) => {
      setNeedsRemoteConnect(false);
      setBoot(data);
      setPaired(data.paired);
      setConfig(data.config);
      setRegistrationString(data.registration_string || "");
      setState(data.state);
      setHandshake(data.handshake);
      setSnapshot(data.snapshot);
      setEvents(data.events || []);
      setLastSummary(data.last_summary);
      setSources(data.sources);
      if (data.config?.theme) {
        setThemePref(data.config.theme);
      }
    };

    bridge
      .init()
      .then((data) => {
        if (!data) {
          setNeedsRemoteConnect(true);
          return;
        }
        hydrateBootstrap(data);
      })
      .catch((err) => {
        setBootError(err instanceof Error ? err.message : "Failed to initialize Melora Node");
      });

    return () => {
      unsub();
      bridge.destroy();
    };
  }, [bridge]);

  // Silent background release check on startup (non-blocking, honors auto_check_updates)
  useEffect(() => {
    if (!paired || !config || !config.auto_check_updates || startupUpdateCheckedRef.current) {
      return;
    }
    startupUpdateCheckedRef.current = true;
    void bridge
      .checkForUpdates(false, config.github_repo)
      .then((info) => {
        setUpdateInfo(info);
      })
      .catch(() => {
        // Silent startup check ignores offline or API rate-limit errors
      });
  }, [bridge, paired, config]);

  const handleToggleThemeQuick = useCallback(async () => {
    const next: ThemePreference = isDark ? "light" : "dark";
    setThemePref(next);
    if (config) {
      try {
        const res = await bridge.updateSettings({ theme: next });
        setConfig(res.config);
        setSources(res.sources);
      } catch {
        // Ignore persistence failure on quick theme toggle
      }
    }
  }, [bridge, config, isDark]);

  const handleConnect = useCallback(
    async (watchMode: boolean) => {
      setErrorBanner("");
      try {
        await bridge.connectSession(watchMode);
      } catch (err) {
        setErrorBanner(err instanceof Error ? err.message : "Could not start session");
      }
    },
    [bridge]
  );

  const handleDisconnect = useCallback(async () => {
    try {
      await bridge.disconnectSession();
    } catch (err) {
      setErrorBanner(err instanceof Error ? err.message : "Failed to disconnect");
    }
  }, [bridge]);

  const handleTogglePause = useCallback(async () => {
    try {
      await bridge.togglePause();
    } catch {
      // Ignore
    }
  }, [bridge]);

  const handleAbortJob = useCallback(async () => {
    try {
      await bridge.abortJob();
    } catch {
      // Ignore
    }
  }, [bridge]);

  const handleToggleWatch = useCallback(async () => {
    try {
      await bridge.toggleWatch();
    } catch {
      // Ignore
    }
  }, [bridge]);

  const handleResetPairing = useCallback(async () => {
    try {
      await bridge.resetPairing();
      setPaired(false);
      setConfig(null);
      setRegistrationString("");
      setNav("sync");
    } catch (err) {
      setErrorBanner(err instanceof Error ? err.message : "Could not reset pairing");
    }
  }, [bridge]);

  const handleRemoteConnected = useCallback((data: BootstrapPayload) => {
    setNeedsRemoteConnect(false);
    setBootError("");
    setBoot(data);
    setPaired(data.paired);
    setConfig(data.config);
    setRegistrationString(data.registration_string || "");
    setState(data.state);
    setHandshake(data.handshake);
    setSnapshot(data.snapshot);
    setEvents(data.events || []);
    setLastSummary(data.last_summary);
    setSources(data.sources);
    if (data.config?.theme) {
      setThemePref(data.config.theme);
    }
  }, []);

  const handleDisconnectRemote = useCallback(() => {
    bridge.disconnectRemoteNode();
    setBoot(null);
    setConfig(null);
    setSnapshot(null);
    setSources(null);
    setNeedsRemoteConnect(true);
  }, [bridge]);

  const handleInstallUpdate = useCallback(
    async (infoOverride?: UpdateCheckResult) => {
      const target = infoOverride || updateInfo;
      if (!target || installingUpdate) return;
      setInstallingUpdate(true);
      setUpdateNotice("");
      try {
        const res = await bridge.installUpdate(target);
        setUpdateNotice(res.message);
      } catch (err) {
        setUpdateNotice(err instanceof Error ? err.message : "Could not install update");
      } finally {
        setInstallingUpdate(false);
      }
    },
    [bridge, installingUpdate, updateInfo]
  );

  if (needsRemoteConnect) {
    return (
      <RemoteConnectView
        bridge={bridge}
        platform={bridge.platform}
        onConnected={handleRemoteConnected}
      />
    );
  }

  if (bootError) {
    return (
      <div className="h-full flex items-center justify-center p-8 bg-[#FAFAFA] dark:bg-[#0D0F12]">
        <div className="max-w-md rounded-lg border border-[#E5E7EB] dark:border-[#232832] bg-[#FFFFFF] dark:bg-[#14171D] p-6">
          <h1 className="font-display text-[17px] font-semibold text-[#111827] dark:text-[#F3F4F6]">
            Melora Node could not start
          </h1>
          <p className="mt-2 text-[13px] text-[#6B7280] dark:text-[#9CA3AF]">{bootError}</p>
        </div>
      </div>
    );
  }

  if (!boot || !snapshot || !sources) {
    return (
      <div className="h-full flex items-center justify-center bg-[#FAFAFA] dark:bg-[#0D0F12]">
        <span className="text-[13.5px] text-[#6B7280] dark:text-[#9CA3AF]">
          Starting Melora Node...
        </span>
      </div>
    );
  }

  if (!paired || !config) {
    return (
      <OnboardingView
        bridge={bridge}
        defaultDeviceName={boot.runtime.hostname}
        onPaired={(res) => {
          setConfig(res.config);
          setRegistrationString(res.registration_string);
          setPaired(true);
          setNav("sync");
        }}
      />
    );
  }

  return (
    <div className="h-full w-full flex flex-col-reverse md:flex-row overflow-hidden bg-[#FAFAFA] dark:bg-[#0D0F12]">
      <Sidebar
        active={nav}
        onSelect={setNav}
        state={state}
        version={boot.version}
        isDark={isDark}
        onToggleTheme={handleToggleThemeQuick}
      />

      <main className="flex-1 min-w-0 min-h-0 h-full overflow-hidden flex flex-col">
        {updateInfo?.update_available && !updateDismissed ? (
          <div className="shrink-0 px-4 sm:px-8 py-2.5 border-b border-[#E5E7EB] dark:border-[#232832] bg-[#FFFFFF] dark:bg-[#14171D] flex flex-wrap items-center justify-between gap-3">
            <div className="flex flex-wrap items-center gap-x-2 gap-y-0.5 text-[12.5px] min-w-0">
              <span className="font-medium text-[#111827] dark:text-[#F3F4F6]">
                Update available
              </span>
              <span className="text-[#9CA3AF] dark:text-[#6B7280]" aria-hidden="true">
                ·
              </span>
              <span className="font-mono-num text-[#6B7280] dark:text-[#9CA3AF]">
                v{updateInfo.current_version} -&gt; v{updateInfo.latest_version}
              </span>
              {updateNotice ? (
                <>
                  <span className="text-[#9CA3AF] dark:text-[#6B7280]" aria-hidden="true">
                    ·
                  </span>
                  <span className="text-[#D97706] dark:text-[#F59E0B] truncate">
                    {updateNotice}
                  </span>
                </>
              ) : null}
            </div>
            <div className="flex items-center gap-2 shrink-0">
              <button
                type="button"
                onClick={() => void bridge.openExternalUrl(updateInfo.release_url)}
                className="h-7 px-2.5 rounded-md text-[12px] font-medium whitespace-nowrap shrink-0 border border-[#E5E7EB] dark:border-[#2A303C] text-[#374151] dark:text-[#D1D5DB] hover:bg-[#F3F4F6] dark:hover:bg-[#1E232D] inline-flex items-center gap-1 transition-colors"
              >
                <span>Release Notes</span>
                <ArrowUpRight className="w-3 h-3" />
              </button>
              <button
                type="button"
                disabled={installingUpdate}
                onClick={() => void handleInstallUpdate(updateInfo)}
                className="h-7 px-3 rounded-md text-[12px] font-medium whitespace-nowrap shrink-0 bg-[#111827] text-white dark:bg-[#F3F4F6] dark:text-[#0D0F12] hover:opacity-90 disabled:opacity-50 inline-flex items-center gap-1.5 transition-opacity"
              >
                <Download className="w-3 h-3" />
                <span>
                  {installingUpdate
                    ? "Downloading..."
                    : bridge.platform === "android" || bridge.platform === "ios"
                      ? "Download APK"
                      : "Install Update"}
                </span>
              </button>
              <button
                type="button"
                aria-label="Dismiss update notice"
                onClick={() => setUpdateDismissed(true)}
                className="p-1 rounded-md text-[#6B7280] dark:text-[#9CA3AF] hover:text-[#111827] dark:hover:text-[#F3F4F6] transition-colors"
              >
                <X className="w-3.5 h-3.5" />
              </button>
            </div>
          </div>
        ) : null}

        <div className="flex-1 min-h-0 overflow-hidden">
          {nav === "sync" ? (
            <SyncView
              config={config}
              state={state}
              handshake={handshake}
              snapshot={snapshot}
              events={events}
              lastSummary={lastSummary}
              errorBanner={errorBanner}
              onConnect={handleConnect}
              onDisconnect={handleDisconnect}
              onTogglePause={handleTogglePause}
              onAbortJob={handleAbortJob}
              onToggleWatch={handleToggleWatch}
            />
          ) : nav === "sources" ? (
            <SourcesView
              bridge={bridge}
              config={config}
              sources={sources}
              onSourcesUpdated={(nextSources, nextConfig) => {
                setSources(nextSources);
                if (nextConfig) setConfig(nextConfig);
              }}
            />
          ) : nav === "library" ? (
            <LibraryView bridge={bridge} vaultDir={config.vault_dir} />
          ) : (
            <SettingsView
              bridge={bridge}
              config={config}
              version={boot.version}
              registrationString={registrationString}
              snapshot={snapshot}
              updateInfo={updateInfo}
              installingUpdate={installingUpdate}
              updateNotice={updateNotice}
              onUpdateInfoChange={(next) => {
                setUpdateInfo(next);
                if (next?.update_available) setUpdateDismissed(false);
              }}
              onInstallUpdate={handleInstallUpdate}
              onConfigSaved={(nextConfig, nextSources) => {
                setConfig(nextConfig);
                setSources(nextSources);
                setThemePref(nextConfig.theme);
              }}
              onResetPairing={handleResetPairing}
              onDisconnectRemote={bridge.mode === "remote" ? handleDisconnectRemote : undefined}
            />
          )}
        </div>
      </main>
    </div>
  );
}

export default App;
