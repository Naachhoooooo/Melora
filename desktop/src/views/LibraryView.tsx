import { FolderOpen, RefreshCw, Search } from "lucide-react";
import { useEffect, useState } from "react";
import { TopBar } from "../components/TopBar";
import type { NodeBridge } from "../lib/bridge";
import type { LibraryPayload } from "../types/node";

interface LibraryViewProps {
  bridge: NodeBridge;
  vaultDir: string;
}

function formatSize(bytes: number): string {
  if (bytes <= 0) return "0 B";
  if (bytes >= 1024 * 1024 * 1024) return `${(bytes / (1024 * 1024 * 1024)).toFixed(2)} GB`;
  if (bytes >= 1024 * 1024) return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
  return `${Math.round(bytes / 1024)} KB`;
}

function formatSpec(bits: number, sampleRate: number): string {
  const khz = sampleRate > 0 ? `${(sampleRate / 1000).toFixed(sampleRate % 1000 === 0 ? 0 : 1)} kHz` : "";
  if (bits > 0 && khz) return `${bits}-bit · ${khz}`;
  return khz || "-";
}

export function LibraryView({ bridge, vaultDir }: LibraryViewProps) {
  const [search, setSearch] = useState("");
  const [fmt, setFmt] = useState<"all" | "flac" | "m4a">("all");
  const [data, setData] = useState<LibraryPayload | null>(null);
  const [loading, setLoading] = useState(true);
  const [rescanning, setRescanning] = useState(false);
  const [notice, setNotice] = useState("");

  useEffect(() => {
    let active = true;
    const timer = window.setTimeout(async () => {
      setLoading(true);
      try {
        const res = await bridge.getLibrary(search, fmt);
        if (active) setData(res);
      } catch {
        // Ignore transient read error
      } finally {
        if (active) setLoading(false);
      }
    }, 120);
    return () => {
      active = false;
      window.clearTimeout(timer);
    };
  }, [bridge, search, fmt]);

  const handleRescan = async () => {
    setNotice("");
    setRescanning(true);
    try {
      const res = await bridge.rescanLibrary();
      setData(res);
      setNotice(`Indexed ${res.scanned} tracks in local vault`);
    } catch (err) {
      setNotice(err instanceof Error ? err.message : "Vault rescan failed");
    } finally {
      setRescanning(false);
    }
  };

  const handleOpenFolder = async () => {
    const opened = await bridge.openPath(data?.vault_dir || vaultDir);
    if (!opened) {
      setNotice(`Local vault path: ${data?.vault_dir || vaultDir}`);
    }
  };

  const stats = data?.stats ?? {
    total_tracks: 0,
    flac_tracks: 0,
    m4a_tracks: 0,
    total_bytes: 0,
  };

  return (
    <div className="flex flex-col h-full min-h-0">
      <TopBar
        title="Library"
        subtitle={data?.vault_dir || vaultDir}
        action={
          <button
            type="button"
            onClick={handleRescan}
            disabled={rescanning}
            className="h-8 px-3.5 rounded-md text-[13px] font-medium whitespace-nowrap bg-[#111827] text-white dark:bg-[#F3F4F6] dark:text-[#0D0F12] hover:opacity-90 disabled:opacity-50 inline-flex items-center gap-1.5 transition-opacity"
          >
            <RefreshCw className={`w-3.5 h-3.5 ${rescanning ? "animate-spin" : ""}`} />
            {rescanning ? "Rescanning..." : "Rescan Vault"}
          </button>
        }
      />

      <div className="flex-1 overflow-y-auto px-8 py-6">
        <div className="max-w-[920px] space-y-6">
          {/* Vault Summary Strip */}
          <section className="rounded-lg border border-[#E5E7EB] dark:border-[#232832] bg-[#FFFFFF] dark:bg-[#14171D] grid grid-cols-2 sm:grid-cols-4 divide-y sm:divide-y-0 sm:divide-x divide-[#E5E7EB] dark:divide-[#232832]">
            <div className="px-5 py-4">
              <div className="text-[12px] font-medium text-[#6B7280] dark:text-[#9CA3AF]">
                Total Tracks
              </div>
              <div className="mt-1 font-mono-num text-[22px] font-semibold tracking-[-0.02em] text-[#111827] dark:text-[#F3F4F6]">
                {stats.total_tracks}
              </div>
            </div>
            <div className="px-5 py-4">
              <div className="text-[12px] font-medium text-[#6B7280] dark:text-[#9CA3AF]">
                FLAC Masters
              </div>
              <div className="mt-1 font-mono-num text-[22px] font-semibold tracking-[-0.02em] text-[#16A34A] dark:text-[#22C55E]">
                {stats.flac_tracks}
              </div>
            </div>
            <div className="px-5 py-4">
              <div className="text-[12px] font-medium text-[#6B7280] dark:text-[#9CA3AF]">
                M4A / Fallback
              </div>
              <div className="mt-1 font-mono-num text-[22px] font-semibold tracking-[-0.02em] text-[#111827] dark:text-[#F3F4F6]">
                {stats.m4a_tracks}
              </div>
            </div>
            <div className="px-5 py-4">
              <div className="text-[12px] font-medium text-[#6B7280] dark:text-[#9CA3AF]">
                Storage Used
              </div>
              <div className="mt-1 font-mono-num text-[22px] font-semibold tracking-[-0.02em] text-[#111827] dark:text-[#F3F4F6]">
                {formatSize(stats.total_bytes)}
              </div>
            </div>
          </section>

          {notice ? (
            <div className="text-[12.5px] text-[#6B7280] dark:text-[#9CA3AF]">{notice}</div>
          ) : null}

          {/* Toolbar: Search + Segmented Format Filter + Open Folder */}
          <div className="flex flex-wrap items-center justify-between gap-3">
            <div className="relative flex-1 min-w-[220px]">
              <Search className="w-4 h-4 text-[#9CA3AF] absolute left-3 top-1/2 -translate-y-1/2 pointer-events-none" />
              <input
                type="search"
                value={search}
                onChange={(e) => setSearch(e.target.value)}
                placeholder="Filter by title, artist, album, or ISRC..."
                className="w-full h-9 pl-9 pr-3 rounded-md text-[13px] bg-[#FFFFFF] dark:bg-[#14171D] border border-[#E5E7EB] dark:border-[#2A303C] text-[#111827] dark:text-[#F3F4F6] focus:outline-none focus:border-[#111827] dark:focus:border-[#F3F4F6]"
              />
            </div>

            <div className="flex items-center gap-2">
              <div className="inline-flex rounded-md border border-[#E5E7EB] dark:border-[#2A303C] bg-[#FFFFFF] dark:bg-[#14171D] p-0.5">
                {(["all", "flac", "m4a"] as const).map((option) => (
                  <button
                    key={option}
                    type="button"
                    onClick={() => setFmt(option)}
                    className={`h-7 px-3 rounded text-[12px] font-medium uppercase tracking-wide transition-colors ${
                      fmt === option
                        ? "bg-[#111827] text-white dark:bg-[#F3F4F6] dark:text-[#0D0F12]"
                        : "text-[#6B7280] dark:text-[#9CA3AF] hover:text-[#111827] dark:hover:text-[#F3F4F6]"
                    }`}
                  >
                    {option === "all" ? "All" : option}
                  </button>
                ))}
              </div>

              <button
                type="button"
                onClick={handleOpenFolder}
                className="h-9 px-3 rounded-md text-[12.5px] font-medium whitespace-nowrap border border-[#E5E7EB] dark:border-[#2A303C] bg-[#FFFFFF] dark:bg-[#14171D] text-[#111827] dark:text-[#F3F4F6] hover:bg-[#F3F4F6] dark:hover:bg-[#1E232D] inline-flex items-center gap-1.5 transition-colors"
              >
                <FolderOpen className="w-3.5 h-3.5" />
                Open Folder
              </button>
            </div>
          </div>

          {/* Compact Track Table */}
          <div className="rounded-lg border border-[#E5E7EB] dark:border-[#232832] bg-[#FFFFFF] dark:bg-[#14171D] overflow-hidden">
            {loading && !data ? (
              <div className="p-8 text-[13px] text-[#6B7280] dark:text-[#9CA3AF]">
                Loading vault index...
              </div>
            ) : !data || data.tracks.length === 0 ? (
              <div className="p-10 text-center">
                <div className="text-[14px] font-medium text-[#111827] dark:text-[#F3F4F6]">
                  {search || fmt !== "all"
                    ? "No tracks match your filter"
                    : "Your local FLAC vault is empty"}
                </div>
                <p className="mt-1 text-[13px] text-[#6B7280] dark:text-[#9CA3AF]">
                  {search || fmt !== "all"
                    ? "Clear the search query or format filter to see all archived masters."
                    : "Verified lossless tracks downloaded during Sync are automatically saved here."}
                </p>
              </div>
            ) : (
              <table className="w-full text-left border-collapse">
                <thead>
                  <tr className="border-b border-[#E5E7EB] dark:border-[#232832] text-[12px] font-medium text-[#6B7280] dark:text-[#9CA3AF]">
                    <th className="py-2.5 px-4 font-medium">Track</th>
                    <th className="py-2.5 px-4 font-medium">Album</th>
                    <th className="py-2.5 px-4 font-medium">Format</th>
                    <th className="py-2.5 px-4 font-medium">Audio Spec</th>
                    <th className="py-2.5 px-4 font-medium text-right">Size</th>
                  </tr>
                </thead>
                <tbody className="divide-y divide-[#F3F4F6] dark:divide-[#1D222B] text-[13px]">
                  {data.tracks.map((track) => (
                    <tr
                      key={`${track.spotify_uri}-${track.file_path}`}
                      className="h-[44px] hover:bg-[#FAFAFA] dark:hover:bg-[#181C24] transition-colors"
                    >
                      <td className="px-4 py-2 max-w-[280px]">
                        <div className="font-medium text-[#111827] dark:text-[#F3F4F6] truncate">
                          {track.title}
                        </div>
                        <div className="text-[12px] text-[#6B7280] dark:text-[#9CA3AF] truncate">
                          {track.artist}
                        </div>
                      </td>
                      <td className="px-4 py-2 max-w-[200px] text-[#6B7280] dark:text-[#9CA3AF] truncate">
                        {track.album || "-"}
                      </td>
                      <td className="px-4 py-2 font-mono-num text-[12px] whitespace-nowrap">
                        <span
                          className={
                            track.format === "flac"
                              ? "text-[#16A34A] dark:text-[#22C55E] font-medium"
                              : "text-[#6B7280] dark:text-[#9CA3AF]"
                          }
                        >
                          {track.codec || track.format.toUpperCase()}
                        </span>
                      </td>
                      <td className="px-4 py-2 font-mono-num text-[12px] text-[#6B7280] dark:text-[#9CA3AF] whitespace-nowrap">
                        {formatSpec(track.bits_per_sample, track.sample_rate)}
                      </td>
                      <td className="px-4 py-2 text-right font-mono-num text-[12.5px] text-[#374151] dark:text-[#D1D5DB] whitespace-nowrap">
                        {formatSize(track.file_size)}
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            )}
          </div>
        </div>
      </div>
    </div>
  );
}
