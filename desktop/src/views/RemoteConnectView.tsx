import { AlertCircle, ArrowRight, ChevronDown, ChevronRight, Server, Terminal } from "lucide-react";
import { useState } from "react";
import type { NodeBridge } from "../lib/bridge";
import type { BootstrapPayload } from "../types/node";

interface RemoteConnectViewProps {
  bridge: NodeBridge;
  platform: "desktop" | "android" | "ios" | "browser";
  initialError?: string;
  onConnected: (payload: BootstrapPayload) => void;
}

export function RemoteConnectView({
  bridge,
  platform,
  initialError = "",
  onConnected,
}: RemoteConnectViewProps) {
  const saved = bridge.getSavedRemoteConn();
  const [url, setUrl] = useState(saved?.url || "http://127.0.0.1:8765");
  const [token, setToken] = useState(saved?.token || "");
  const [connecting, setConnecting] = useState(false);
  const [error, setError] = useState(initialError);
  const [showCommands, setShowCommands] = useState(false);

  const isMobile = platform === "android" || platform === "ios";

  const handleSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    setError("");
    setConnecting(true);
    try {
      const payload = await bridge.connectRemoteNode(url, token);
      onConnected(payload);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Could not connect to Melora Node");
    } finally {
      setConnecting(false);
    }
  };

  return (
    <div className="h-full w-full overflow-y-auto bg-[#FAFAFA] dark:bg-[#0D0F12] px-5 py-8 sm:p-10 flex items-center justify-center">
      <div className="w-full max-w-[460px] rounded-xl border border-[#E5E7EB] dark:border-[#232832] bg-[#FFFFFF] dark:bg-[#14171D] p-6 sm:p-7">
        <div className="flex items-center gap-3">
          <div className="w-10 h-10 rounded-lg bg-[#0F172A] border border-[#1E293B] flex items-center justify-center shrink-0">
            <svg width="22" height="22" viewBox="0 0 24 24" fill="none" aria-hidden="true">
              <path
                d="M4.5 18V6.5L12 14.5L19.5 6.5V18"
                stroke="#F8FAFC"
                strokeWidth="2.4"
                strokeLinecap="square"
                strokeLinejoin="miter"
              />
              <path
                d="M9 6.5L12 10L15 6.5"
                stroke="#F59E0B"
                strokeWidth="2.4"
                strokeLinecap="square"
                strokeLinejoin="miter"
              />
            </svg>
          </div>
          <div className="min-w-0">
            <h1 className="font-display text-[17px] font-semibold tracking-[-0.015em] text-[#111827] dark:text-[#F3F4F6]">
              Connect to Melora Node
            </h1>
            <p className="text-[12.5px] text-[#6B7280] dark:text-[#9CA3AF]">
              {isMobile
                ? "Control a Termux node on this phone or your desktop node on LAN."
                : "Local sidecar did not auto-start. Connect to a running node manually."}
            </p>
          </div>
        </div>

        <form onSubmit={handleSubmit} className="mt-6 space-y-4">
          {error ? (
            <div className="flex items-start gap-2.5 px-3.5 py-3 rounded-lg border border-[#DC2626]/30 bg-[#FEF2F2] dark:bg-[#2A1416] text-[12.5px] text-[#B91C1C] dark:text-[#FCA5A5]">
              <AlertCircle className="w-4 h-4 shrink-0 mt-0.5" />
              <span>{error}</span>
            </div>
          ) : null}

          <div>
            <div className="flex items-center justify-between mb-1.5">
              <label
                htmlFor="remote-node-url"
                className="text-[12px] font-medium text-[#374151] dark:text-[#D1D5DB]"
              >
                Node Address
              </label>
              <button
                type="button"
                onClick={() => setUrl("http://127.0.0.1:8765")}
                className="text-[11.5px] font-medium text-[#D97706] dark:text-[#F59E0B] hover:underline"
              >
                Use Termux Local
              </button>
            </div>
            <input
              id="remote-node-url"
              type="url"
              required
              value={url}
              onChange={(e) => setUrl(e.target.value)}
              placeholder="http://192.168.1.25:8765"
              className="w-full h-10 px-3 rounded-md font-mono-num text-[13px] bg-[#FAFAFA] dark:bg-[#0D0F12] border border-[#E5E7EB] dark:border-[#2A303C] text-[#111827] dark:text-[#F3F4F6] focus:outline-none focus:border-[#F59E0B]"
            />
          </div>

          <div>
            <label
              htmlFor="remote-node-token"
              className="block text-[12px] font-medium text-[#374151] dark:text-[#D1D5DB] mb-1.5"
            >
              Bearer Token
            </label>
            <input
              id="remote-node-token"
              type="password"
              required
              value={token}
              onChange={(e) => setToken(e.target.value)}
              placeholder="Paste token from melora-node sidecar"
              autoComplete="off"
              className="w-full h-10 px-3 rounded-md font-mono-num text-[13px] bg-[#FAFAFA] dark:bg-[#0D0F12] border border-[#E5E7EB] dark:border-[#2A303C] text-[#111827] dark:text-[#F3F4F6] focus:outline-none focus:border-[#F59E0B]"
            />
          </div>

          <button
            type="submit"
            disabled={connecting || !url.trim() || !token.trim()}
            className="w-full h-10 px-4 rounded-md text-[13.5px] font-medium bg-[#F59E0B] text-[#0F172A] hover:bg-[#D97706] disabled:opacity-50 transition-colors inline-flex items-center justify-center gap-2"
          >
            <Server className="w-4 h-4" />
            <span>{connecting ? "Connecting..." : "Connect to Node"}</span>
            {!connecting ? <ArrowRight className="w-4 h-4" /> : null}
          </button>
        </form>

        <div className="mt-5 pt-4 border-t border-[#E5E7EB] dark:border-[#232832]">
          <button
            type="button"
            onClick={() => setShowCommands((v) => !v)}
            className="w-full flex items-center justify-between text-left text-[12.5px] font-medium text-[#374151] dark:text-[#D1D5DB]"
          >
            <span className="inline-flex items-center gap-1.5">
              <Terminal className="w-3.5 h-3.5 text-[#6B7280]" />
              How to start a connectable node
            </span>
            {showCommands ? (
              <ChevronDown className="w-4 h-4 text-[#6B7280]" />
            ) : (
              <ChevronRight className="w-4 h-4 text-[#6B7280]" />
            )}
          </button>

          {showCommands ? (
            <div className="mt-3 space-y-2.5 text-[12px] text-[#6B7280] dark:text-[#9CA3AF]">
              <div>
                <div className="font-medium text-[#374151] dark:text-[#D1D5DB] mb-1">
                  On Termux (same Android phone)
                </div>
                <pre className="p-2.5 rounded-md bg-[#FAFAFA] dark:bg-[#0D0F12] border border-[#E5E7EB] dark:border-[#232832] font-mono-num text-[11px] overflow-x-auto text-[#111827] dark:text-[#E5E7EB]">
                  melora-node sidecar --port 8765 --emit-token
                </pre>
              </div>
              <div>
                <div className="font-medium text-[#374151] dark:text-[#D1D5DB] mb-1">
                  On Windows / Linux PC (LAN access)
                </div>
                <pre className="p-2.5 rounded-md bg-[#FAFAFA] dark:bg-[#0D0F12] border border-[#E5E7EB] dark:border-[#232832] font-mono-num text-[11px] overflow-x-auto text-[#111827] dark:text-[#E5E7EB]">
                  melora-node sidecar --host 0.0.0.0 --port 8765 --allow-remote --emit-token
                </pre>
              </div>
            </div>
          ) : null}
        </div>
      </div>
    </div>
  );
}
