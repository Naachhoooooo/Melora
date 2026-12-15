import { Check, Copy, KeyRound, ShieldCheck } from "lucide-react";
import { useState } from "react";
import type { NodeBridge } from "../lib/bridge";
import type { NodeConfig } from "../types/node";

interface OnboardingViewProps {
  bridge: NodeBridge;
  defaultDeviceName: string;
  onPaired: (result: {
    config: NodeConfig;
    public_key: string;
    registration_string: string;
  }) => void;
}

export function OnboardingView({
  bridge,
  defaultDeviceName,
  onPaired,
}: OnboardingViewProps) {
  const [workerUrl, setWorkerUrl] = useState("https://");
  const [deviceName, setDeviceName] = useState(defaultDeviceName || "my-workstation");
  const [checking, setChecking] = useState(false);
  const [healthState, setHealthState] = useState<{ ok: boolean; message: string } | null>(null);
  const [pairing, setPairing] = useState(false);
  const [error, setError] = useState("");
  const [pairedResult, setPairedResult] = useState<{
    config: NodeConfig;
    public_key: string;
    registration_string: string;
  } | null>(null);
  const [copied, setCopied] = useState(false);

  const handleTestHealth = async () => {
    setError("");
    setChecking(true);
    try {
      const res = await bridge.checkHealth(workerUrl);
      setHealthState(res);
    } catch (err) {
      setHealthState({
        ok: false,
        message: err instanceof Error ? err.message : "Could not reach Worker URL",
      });
    } finally {
      setChecking(false);
    }
  };

  const handleGenerateKey = async () => {
    setError("");
    setPairing(true);
    try {
      const res = await bridge.pairInit(workerUrl, deviceName);
      setPairedResult({
        config: res.config,
        public_key: res.public_key,
        registration_string: res.registration_string,
      });
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to initialize Ed25519 keypair");
    } finally {
      setPairing(false);
    }
  };

  const handleCopyKey = async () => {
    if (!pairedResult) return;
    try {
      await navigator.clipboard.writeText(pairedResult.registration_string);
      setCopied(true);
      window.setTimeout(() => setCopied(false), 1800);
    } catch {
      setError("Could not access clipboard. Select and copy the key manually.");
    }
  };

  return (
    <div className="min-h-full w-full flex items-center justify-center p-8 bg-[#FAFAFA] dark:bg-[#0D0F12]">
      <div className="w-full max-w-[520px] bg-[#FFFFFF] dark:bg-[#14171D] border border-[#E5E7EB] dark:border-[#232832] rounded-xl p-8">
        <div className="flex items-center gap-2.5 mb-6">
          <svg
            width="20"
            height="20"
            viewBox="0 0 24 24"
            fill="none"
            aria-hidden="true"
            className="text-[#111827] dark:text-[#F3F4F6]"
          >
            <rect
              x="2.5"
              y="2.5"
              width="19"
              height="19"
              rx="4"
              stroke="currentColor"
              strokeWidth="1.75"
            />
            <path
              d="M7.5 15.5V8.5L12 12.75L16.5 8.5V15.5"
              stroke="currentColor"
              strokeWidth="1.75"
              strokeLinecap="round"
              strokeLinejoin="round"
            />
          </svg>
          <span className="font-display text-[16px] font-semibold tracking-[-0.02em] text-[#111827] dark:text-[#F3F4F6]">
            Melora Node v3.0
          </span>
        </div>

        {!pairedResult ? (
          <>
            <h1 className="font-display text-[22px] font-semibold tracking-[-0.02em] text-[#111827] dark:text-[#F3F4F6]">
              Pair with your Cloudflare Worker
            </h1>
            <p className="mt-2 text-[13.5px] leading-relaxed text-[#6B7280] dark:text-[#9CA3AF]">
              Enter your Worker URL to generate a hardware-backed Ed25519 key in your OS Keyring.
              Lossless FLAC acquisition and local vault indexing work automatically with zero setup.
            </p>

            <div className="mt-6 space-y-4">
              <div>
                <label
                  htmlFor="worker-url"
                  className="block text-[12px] font-medium text-[#374151] dark:text-[#D1D5DB] mb-1.5"
                >
                  Cloudflare Worker URL
                </label>
                <div className="flex gap-2">
                  <input
                    id="worker-url"
                    type="url"
                    value={workerUrl}
                    onChange={(e) => {
                      setWorkerUrl(e.target.value);
                      setHealthState(null);
                    }}
                    placeholder="https://melora-worker.yourname.workers.dev"
                    className="flex-1 min-w-0 h-9 px-3 rounded-md text-[13.5px] bg-[#FAFAFA] dark:bg-[#0D0F12] border border-[#E5E7EB] dark:border-[#2A303C] text-[#111827] dark:text-[#F3F4F6] focus:outline-none focus:border-[#111827] dark:focus:border-[#F3F4F6]"
                  />
                  <button
                    type="button"
                    onClick={handleTestHealth}
                    disabled={checking}
                    className="h-9 px-3.5 rounded-md text-[13px] font-medium whitespace-nowrap border border-[#E5E7EB] dark:border-[#2A303C] text-[#111827] dark:text-[#F3F4F6] hover:bg-[#F3F4F6] dark:hover:bg-[#1E232D] disabled:opacity-50 transition-colors"
                  >
                    {checking ? "Testing..." : "Test"}
                  </button>
                </div>
                {healthState ? (
                  <p
                    className={`mt-1.5 text-[12px] ${
                      healthState.ok
                        ? "text-[#16A34A] dark:text-[#22C55E]"
                        : "text-[#DC2626] dark:text-[#EF4444]"
                    }`}
                  >
                    {healthState.message}
                  </p>
                ) : null}
              </div>

              <div>
                <label
                  htmlFor="device-name"
                  className="block text-[12px] font-medium text-[#374151] dark:text-[#D1D5DB] mb-1.5"
                >
                  Device Name
                </label>
                <input
                  id="device-name"
                  type="text"
                  value={deviceName}
                  onChange={(e) => setDeviceName(e.target.value)}
                  placeholder="studio-macbook"
                  className="w-full h-9 px-3 rounded-md text-[13.5px] bg-[#FAFAFA] dark:bg-[#0D0F12] border border-[#E5E7EB] dark:border-[#2A303C] text-[#111827] dark:text-[#F3F4F6] focus:outline-none focus:border-[#111827] dark:focus:border-[#F3F4F6]"
                />
              </div>

              {error ? (
                <p className="text-[12.5px] text-[#DC2626] dark:text-[#EF4444]">{error}</p>
              ) : null}

              <div className="pt-2 flex items-center justify-between gap-4 border-t border-[#E5E7EB] dark:border-[#232832]">
                <span className="text-[12px] text-[#6B7280] dark:text-[#9CA3AF] flex items-center gap-1.5">
                  <ShieldCheck className="w-3.5 h-3.5 shrink-0" />
                  Private key stays in OS Keyring
                </span>
                <button
                  type="button"
                  onClick={handleGenerateKey}
                  disabled={pairing || !workerUrl.trim()}
                  className="h-9 px-4 rounded-md text-[13px] font-medium whitespace-nowrap bg-[#111827] text-white dark:bg-[#F3F4F6] dark:text-[#0D0F12] hover:opacity-90 disabled:opacity-50 transition-opacity inline-flex items-center gap-2"
                >
                  <KeyRound className="w-3.5 h-3.5" />
                  {pairing ? "Generating Key..." : "Generate Key & Pair"}
                </button>
              </div>
            </div>
          </>
        ) : (
          <>
            <h1 className="font-display text-[22px] font-semibold tracking-[-0.02em] text-[#111827] dark:text-[#F3F4F6]">
              Register Public Key in Telegram
            </h1>
            <p className="mt-2 text-[13.5px] leading-relaxed text-[#6B7280] dark:text-[#9CA3AF]">
              Open your Telegram bot, run{" "}
              <span className="font-mono-num text-[#111827] dark:text-[#F3F4F6]">/server</span>,
              choose <strong className="font-medium text-[#111827] dark:text-[#F3F4F6]">Manage Public Keys</strong>, and paste the line below.
            </p>

            <div className="mt-5 p-3.5 rounded-lg bg-[#FAFAFA] dark:bg-[#0D0F12] border border-[#E5E7EB] dark:border-[#232832]">
              <div className="font-mono-num text-[12px] leading-relaxed break-all text-[#111827] dark:text-[#F3F4F6] select-all">
                {pairedResult.registration_string}
              </div>
            </div>

            {error ? (
              <p className="mt-2 text-[12.5px] text-[#DC2626] dark:text-[#EF4444]">{error}</p>
            ) : null}

            <div className="mt-6 pt-4 border-t border-[#E5E7EB] dark:border-[#232832] flex items-center justify-between gap-3">
              <button
                type="button"
                onClick={handleCopyKey}
                className="h-9 px-3.5 rounded-md text-[13px] font-medium whitespace-nowrap border border-[#E5E7EB] dark:border-[#2A303C] text-[#111827] dark:text-[#F3F4F6] hover:bg-[#F3F4F6] dark:hover:bg-[#1E232D] inline-flex items-center gap-2 transition-colors"
              >
                {copied ? <Check className="w-3.5 h-3.5 text-[#16A34A]" /> : <Copy className="w-3.5 h-3.5" />}
                {copied ? "Copied" : "Copy Public Key"}
              </button>

              <button
                type="button"
                onClick={() => onPaired(pairedResult)}
                className="h-9 px-4 rounded-md text-[13px] font-medium whitespace-nowrap bg-[#111827] text-white dark:bg-[#F3F4F6] dark:text-[#0D0F12] hover:opacity-90 transition-opacity"
              >
                Continue to Sync
              </button>
            </div>
          </>
        )}
      </div>
    </div>
  );
}
