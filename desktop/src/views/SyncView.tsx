import {
  ChevronDown,
  ChevronRight,
  Download,
  Pause,
  Play,
  Square,
} from "lucide-react";
import { useMemo, useState } from "react";
import { TopBar } from "../components/TopBar";
import type {
  HandshakeInfo,
  LiveSnapshot,
  NodeConfig,
  NodeLifecycleState,
  RunEvent,
  SessionSummary,
} from "../types/node";

interface SyncViewProps {
  config: NodeConfig;
  state: NodeLifecycleState;
  handshake: HandshakeInfo | null;
  snapshot: LiveSnapshot;
  events: RunEvent[];
  lastSummary: SessionSummary | null;
  errorBanner: string;
  onConnect: (watchMode: boolean) => void;
  onDisconnect: () => void;
  onTogglePause: () => void;
  onAbortJob: () => void;
  onToggleWatch: () => void;
}

function formatBytes(bytes: number): string {
  if (bytes <= 0) return "0 B";
  if (bytes >= 1024 * 1024) return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
  if (bytes >= 1024) return `${(bytes / 1024).toFixed(0)} KB`;
  return `${bytes} B`;
}

function extractInitials(trackLabel: string): string {
  const clean = trackLabel.trim();
  if (!clean) return "ML";
  const parts = clean.split(/[\s—-]+/).filter(Boolean);
  if (parts.length >= 2) return `${parts[0][0]}${parts[1][0]}`.toUpperCase();
  return clean.slice(0, 2).toUpperCase();
}

function splitTrackLabel(label: string): { artist: string; title: string } {
  if (!label) return { artist: "", title: "" };
  const idx = label.indexOf(" — ");
  if (idx !== -1) {
    return {
      artist: label.slice(0, idx).trim(),
      title: label.slice(idx + 3).trim(),
    };
  }
  const dashIdx = label.indexOf(" - ");
  if (dashIdx !== -1) {
    return {
      artist: label.slice(0, dashIdx).trim(),
      title: label.slice(dashIdx + 3).trim(),
    };
  }
  return { artist: "", title: label };
}

export function SyncView({
  config,
  state,
  handshake,
  snapshot,
  events,
  lastSummary,
  errorBanner,
  onConnect,
  onDisconnect,
  onTogglePause,
  onAbortJob,
  onToggleWatch,
}: SyncViewProps) {
  const [activityOpen, setActivityOpen] = useState(false);
  const [logFilter, setLogFilter] = useState<"all" | "issues">("all");

  const isBusy = state === "connected" || state === "handshake" || state === "stopping";
  const hasActiveTrack = Boolean(snapshot.track_label && snapshot.job_id !== null);
  const { artist, title } = splitTrackLabel(snapshot.track_label);

  const filePercent = useMemo(() => {
    if (snapshot.file_total_bytes > 0) {
      return Math.min(
        100,
        Math.max(0, Math.round((snapshot.file_done_bytes / snapshot.file_total_bytes) * 100))
      );
    }
    if (snapshot.total > 0) {
      return Math.min(100, Math.max(0, Math.round((snapshot.done / snapshot.total) * 100)));
    }
    return 0;
  }, [snapshot.file_done_bytes, snapshot.file_total_bytes, snapshot.done, snapshot.total]);

  const filteredEvents = useMemo(() => {
    if (logFilter === "issues") {
      return events.filter((e) => e.kind === "WARN" || e.kind === "ERROR");
    }
    return events;
  }, [events, logFilter]);

  const latestEvent = events.length > 0 ? events[events.length - 1] : null;

  const handleExportLog = () => {
    const content = events
      .map((e) => `${e.timestamp}  ${e.kind.padEnd(5)}  ${e.message}`)
      .join("\n");
    const blob = new Blob([content], { type: "text/plain;charset=utf-8" });
    const url = URL.createObjectURL(blob);
    const link = document.createElement("a");
    link.href = url;
    link.download = `melora-node-activity-${new Date().toISOString().slice(0, 10)}.log`;
    link.click();
    URL.revokeObjectURL(url);
  };

  let workerHost = config.worker_url;
  try {
    workerHost = new URL(config.worker_url).host;
  } catch {
    // Keep raw URL
  }

  return (
    <div className="flex flex-col h-full min-h-0">
      <TopBar
        title="Sync"
        subtitle={`${config.device_name} · ${workerHost}`}
        action={
          isBusy ? (
            <button
              type="button"
              onClick={onDisconnect}
              disabled={state === "stopping"}
              className="h-8 px-3.5 rounded-md text-[13px] font-medium whitespace-nowrap border border-[#E5E7EB] dark:border-[#2A303C] text-[#111827] dark:text-[#F3F4F6] hover:bg-[#F3F4F6] dark:hover:bg-[#1E232D] disabled:opacity-50 transition-colors"
            >
              {state === "stopping" ? "Disconnecting..." : "Disconnect"}
            </button>
          ) : (
            <button
              type="button"
              onClick={() => onConnect(snapshot.watch_mode)}
              className="h-8 px-4 rounded-md text-[13px] font-medium whitespace-nowrap bg-[#111827] text-white dark:bg-[#F3F4F6] dark:text-[#0D0F12] hover:opacity-90 transition-opacity"
            >
              Connect
            </button>
          )
        }
      />

      <div className="flex-1 overflow-y-auto px-8 py-6">
        <div className="max-w-[920px] space-y-6">
          {errorBanner ? (
            <div className="px-4 py-3 rounded-lg border border-[#DC2626]/30 bg-[#FEF2F2] dark:bg-[#2A1416] text-[13px] text-[#B91C1C] dark:text-[#FCA5A5]">
              {errorBanner}
            </div>
          ) : null}

          {state === "handshake" && handshake ? (
            <div className="px-5 py-4 rounded-lg border border-[#D97706]/40 bg-[#FFFBEB] dark:bg-[#251E12] flex items-center justify-between gap-4">
              <div className="min-w-0">
                <div className="text-[13.5px] font-medium text-[#92400E] dark:text-[#FCD34D]">
                  Approve this session in Telegram DM
                </div>
                <div className="mt-0.5 text-[12.5px] text-[#78350F] dark:text-[#FDE68A]/80">
                  Session <span className="font-mono-num">{handshake.session_id}</span> · waiting
                  for owner tap ·{" "}
                  <span className="font-mono-num">{handshake.remaining_sec}s</span> remaining
                </div>
              </div>
              <button
                type="button"
                onClick={onDisconnect}
                className="h-8 px-3 rounded-md text-[12.5px] font-medium whitespace-nowrap border border-[#D97706]/40 text-[#92400E] dark:text-[#FCD34D] hover:bg-[#FEF3C7] dark:hover:bg-[#332714] transition-colors"
              >
                Cancel
              </button>
            </div>
          ) : null}

          {/* Dominant Now Processing Surface */}
          <section className="rounded-lg border border-[#E5E7EB] dark:border-[#232832] bg-[#FFFFFF] dark:bg-[#14171D] p-6">
            <div className="flex items-start gap-5">
              {/* Cover Artwork or Clean Monochrome Fallback */}
              <div className="w-20 h-20 rounded-lg shrink-0 overflow-hidden border border-[#E5E7EB] dark:border-[#232832] bg-[#F3F4F6] dark:bg-[#1B2029] flex items-center justify-center">
                {snapshot.track_cover_url ? (
                  <img
                    src={snapshot.track_cover_url}
                    alt={title || "Track artwork"}
                    className="w-full h-full object-cover"
                  />
                ) : (
                  <span className="font-display text-[18px] font-semibold tracking-[-0.02em] text-[#6B7280] dark:text-[#9CA3AF]">
                    {hasActiveTrack ? extractInitials(snapshot.track_label) : "ML"}
                  </span>
                )}
              </div>

              <div className="flex-1 min-w-0">
                <div className="flex items-center justify-between gap-4">
                  <div className="text-[12px] font-medium text-[#6B7280] dark:text-[#9CA3AF] truncate">
                    {snapshot.job_id !== null
                      ? `${snapshot.job_type.replace(/_/g, " ").replace(/\b\w/g, (c) => c.toUpperCase())} · ${snapshot.playlist_name || "Active Process"} (${snapshot.done} / ${snapshot.total || "?"})`
                      : snapshot.stage || "Idle"}
                  </div>
                  <div className="font-mono-num text-[12px] text-[#6B7280] dark:text-[#9CA3AF] whitespace-nowrap">
                    {hasActiveTrack
                      ? `${snapshot.file_phase !== "-" ? snapshot.file_phase + " · " : ""}${filePercent}%`
                      : state === "connected"
                        ? "Ready"
                        : "Standby"}
                  </div>
                </div>

                <h2 className="mt-1 font-display text-[20px] font-semibold tracking-[-0.02em] text-[#111827] dark:text-[#F3F4F6] truncate">
                  {hasActiveTrack
                    ? title
                    : state === "connected"
                      ? snapshot.stage || "Watching queue for playlists"
                      : "Ready to sync lossless playlists"}
                </h2>

                <div className="mt-1 text-[13.5px] text-[#6B7280] dark:text-[#9CA3AF] truncate">
                  {hasActiveTrack
                    ? [
                        artist,
                        snapshot.audio_spec || "FLAC 16-bit · 44.1 kHz",
                        snapshot.source_provider,
                      ]
                        .filter(Boolean)
                        .join(" · ")
                    : config.lossless_enabled
                      ? "Local FLAC vault archiving + 16-bit ALAC Telegram delivery enabled"
                      : "Standard audio mode enabled · YouTube Music fallback"}
                </div>

                {/* Single Clean Linear Progress Bar */}
                <div className="mt-4 h-1 w-full rounded-full bg-[#F3F4F6] dark:bg-[#1F2530] overflow-hidden">
                  <div
                    className={`h-full rounded-full transition-all duration-300 ${
                      snapshot.paused
                        ? "bg-[#D97706]"
                        : hasActiveTrack
                          ? "bg-[#111827] dark:bg-[#F3F4F6]"
                          : "bg-transparent"
                    }`}
                    style={{ width: `${hasActiveTrack ? filePercent : 0}%` }}
                  />
                </div>

                <div className="mt-2.5 flex items-center justify-between gap-4 text-[12px] text-[#6B7280] dark:text-[#9CA3AF]">
                  <span className="truncate">
                    {hasActiveTrack
                      ? snapshot.stage
                      : lastSummary && state === "idle"
                        ? `Last session closed in ${lastSummary.elapsed_sec}s · staging purged · RAM secrets zeroed`
                        : "Connect to approve an ephemeral session in Telegram DM."}
                  </span>
                  <span className="font-mono-num whitespace-nowrap">
                    {hasActiveTrack && snapshot.file_total_bytes > 0
                      ? `${formatBytes(snapshot.file_done_bytes)} / ${formatBytes(snapshot.file_total_bytes)} · ${snapshot.file_speed_label} · ETA ${snapshot.file_eta_label}`
                      : ""}
                  </span>
                </div>
              </div>
            </div>

            {/* Inline Workspace Controls */}
            <div className="mt-5 pt-4 border-t border-[#E5E7EB] dark:border-[#232832] flex flex-wrap items-center justify-between gap-4">
              <div className="flex items-center gap-4">
                <label className="inline-flex items-center gap-2 text-[13px] text-[#374151] dark:text-[#D1D5DB] cursor-pointer select-none">
                  <input
                    type="checkbox"
                    checked={snapshot.watch_mode}
                    onChange={onToggleWatch}
                    className="w-3.5 h-3.5 rounded accent-[#111827] dark:accent-[#F3F4F6]"
                  />
                  <span>Watch mode</span>
                </label>

                {snapshot.frontend_title !== "Unlinked" || snapshot.backend_title !== "Unlinked" ? (
                  <span className="text-[12.5px] text-[#6B7280] dark:text-[#9CA3AF] hidden sm:inline">
                    {snapshot.frontend_title} · {snapshot.backend_title}
                  </span>
                ) : null}
              </div>

              <div className="flex items-center gap-2">
                <button
                  type="button"
                  onClick={onTogglePause}
                  disabled={state !== "connected"}
                  className="h-8 px-3 rounded-md text-[12.5px] font-medium whitespace-nowrap border border-[#E5E7EB] dark:border-[#2A303C] text-[#111827] dark:text-[#F3F4F6] hover:bg-[#F3F4F6] dark:hover:bg-[#1E232D] disabled:opacity-40 inline-flex items-center gap-1.5 transition-colors"
                >
                  {snapshot.paused ? (
                    <>
                      <Play className="w-3.5 h-3.5" />
                      Resume
                    </>
                  ) : (
                    <>
                      <Pause className="w-3.5 h-3.5" />
                      Pause
                    </>
                  )}
                </button>
                <button
                  type="button"
                  onClick={onAbortJob}
                  disabled={state !== "connected" || snapshot.job_id === null}
                  className="h-8 px-3 rounded-md text-[12.5px] font-medium whitespace-nowrap border border-[#E5E7EB] dark:border-[#2A303C] text-[#DC2626] dark:text-[#F87171] hover:bg-[#FEF2F2] dark:hover:bg-[#2A1416] disabled:opacity-40 inline-flex items-center gap-1.5 transition-colors"
                >
                  <Square className="w-3 h-3" />
                  Abort Job
                </button>
              </div>
            </div>
          </section>

          {/* 4-Column Hairline Stat Strip (Zero Nested Boxes) */}
          <section className="rounded-lg border border-[#E5E7EB] dark:border-[#232832] bg-[#FFFFFF] dark:bg-[#14171D] grid grid-cols-2 sm:grid-cols-4 divide-y sm:divide-y-0 sm:divide-x divide-[#E5E7EB] dark:divide-[#232832]">
            <div className="px-5 py-4">
              <div className="text-[12px] font-medium text-[#6B7280] dark:text-[#9CA3AF]">
                Cached
              </div>
              <div className="mt-1 font-mono-num text-[22px] font-semibold tracking-[-0.02em] text-[#111827] dark:text-[#F3F4F6]">
                {snapshot.cached}
              </div>
            </div>
            <div className="px-5 py-4">
              <div className="text-[12px] font-medium text-[#6B7280] dark:text-[#9CA3AF]">
                Lossless FLAC
              </div>
              <div className="mt-1 font-mono-num text-[22px] font-semibold tracking-[-0.02em] text-[#16A34A] dark:text-[#22C55E]">
                {snapshot.lossless_count}
              </div>
            </div>
            <div className="px-5 py-4">
              <div className="text-[12px] font-medium text-[#6B7280] dark:text-[#9CA3AF]">
                Fallback AAC
              </div>
              <div className="mt-1 font-mono-num text-[22px] font-semibold tracking-[-0.02em] text-[#111827] dark:text-[#F3F4F6]">
                {snapshot.fallback_count}
              </div>
            </div>
            <div className="px-5 py-4">
              <div className="text-[12px] font-medium text-[#6B7280] dark:text-[#9CA3AF]">
                Failed
              </div>
              <div
                className={`mt-1 font-mono-num text-[22px] font-semibold tracking-[-0.02em] ${
                  snapshot.failed > 0
                    ? "text-[#DC2626] dark:text-[#F87171]"
                    : "text-[#111827] dark:text-[#F3F4F6]"
                }`}
              >
                {snapshot.failed}
              </div>
            </div>
          </section>

          {/* Collapsible Activity Drawer */}
          <section className="rounded-lg border border-[#E5E7EB] dark:border-[#232832] bg-[#FFFFFF] dark:bg-[#14171D]">
            <button
              type="button"
              onClick={() => setActivityOpen((o) => !o)}
              className="w-full px-5 py-3.5 flex items-center justify-between gap-4 text-left hover:bg-[#FAFAFA] dark:hover:bg-[#181C24] transition-colors rounded-lg"
            >
              <div className="flex items-center gap-2.5 min-w-0">
                {activityOpen ? (
                  <ChevronDown className="w-4 h-4 text-[#6B7280] shrink-0" />
                ) : (
                  <ChevronRight className="w-4 h-4 text-[#6B7280] shrink-0" />
                )}
                <span className="text-[13.5px] font-medium text-[#111827] dark:text-[#F3F4F6] whitespace-nowrap">
                  Activity
                </span>
                {!activityOpen && latestEvent ? (
                  <span className="text-[12.5px] text-[#6B7280] dark:text-[#9CA3AF] truncate">
                    · {latestEvent.message}
                  </span>
                ) : null}
              </div>
              <span className="font-mono-num text-[12px] text-[#6B7280] dark:text-[#9CA3AF] whitespace-nowrap">
                {events.length} {events.length === 1 ? "event" : "events"}
              </span>
            </button>

            {activityOpen ? (
              <div className="border-t border-[#E5E7EB] dark:border-[#232832]">
                <div className="px-5 py-2.5 flex items-center justify-between gap-3 border-b border-[#E5E7EB] dark:border-[#232832]">
                  <div className="flex items-center gap-1">
                    <button
                      type="button"
                      onClick={() => setLogFilter("all")}
                      className={`h-7 px-2.5 rounded text-[12px] font-medium transition-colors ${
                        logFilter === "all"
                          ? "bg-[#F3F4F6] dark:bg-[#1E232D] text-[#111827] dark:text-[#F3F4F6]"
                          : "text-[#6B7280] dark:text-[#9CA3AF] hover:text-[#111827] dark:hover:text-[#F3F4F6]"
                      }`}
                    >
                      All
                    </button>
                    <button
                      type="button"
                      onClick={() => setLogFilter("issues")}
                      className={`h-7 px-2.5 rounded text-[12px] font-medium transition-colors ${
                        logFilter === "issues"
                          ? "bg-[#F3F4F6] dark:bg-[#1E232D] text-[#111827] dark:text-[#F3F4F6]"
                          : "text-[#6B7280] dark:text-[#9CA3AF] hover:text-[#111827] dark:hover:text-[#F3F4F6]"
                      }`}
                    >
                      Warnings & Errors
                    </button>
                  </div>
                  <button
                    type="button"
                    onClick={handleExportLog}
                    disabled={events.length === 0}
                    className="h-7 px-2.5 rounded text-[12px] font-medium text-[#6B7280] dark:text-[#9CA3AF] hover:text-[#111827] dark:hover:text-[#F3F4F6] disabled:opacity-40 inline-flex items-center gap-1.5 transition-colors"
                  >
                    <Download className="w-3.5 h-3.5" />
                    Export Log
                  </button>
                </div>

                <div className="max-h-64 overflow-y-auto divide-y divide-[#F3F4F6] dark:divide-[#1D222B]">
                  {filteredEvents.length === 0 ? (
                    <div className="px-5 py-6 text-[13px] text-[#6B7280] dark:text-[#9CA3AF]">
                      No matching activity events yet.
                    </div>
                  ) : (
                    filteredEvents
                      .slice()
                      .reverse()
                      .map((ev, i) => (
                        <div
                          key={`${ev.timestamp}-${i}`}
                          className="px-5 py-2 flex items-baseline gap-3 text-[12.5px]"
                        >
                          <span className="font-mono-num text-[11.5px] text-[#9CA3AF] shrink-0">
                            {ev.timestamp}
                          </span>
                          <span
                            className={`font-mono-num text-[11px] font-medium w-11 shrink-0 ${
                              ev.kind === "ERROR"
                                ? "text-[#DC2626] dark:text-[#F87171]"
                                : ev.kind === "WARN"
                                  ? "text-[#D97706] dark:text-[#FBBF24]"
                                  : ev.kind === "OK"
                                    ? "text-[#16A34A] dark:text-[#22C55E]"
                                    : "text-[#6B7280] dark:text-[#9CA3AF]"
                            }`}
                          >
                            {ev.kind}
                          </span>
                          <span className="text-[#111827] dark:text-[#E5E7EB] break-words">
                            {ev.message}
                          </span>
                        </div>
                      ))
                  )}
                </div>
              </div>
            ) : null}
          </section>
        </div>
      </div>
    </div>
  );
}
