import { Activity, Disc3, FolderKanban, Moon, Settings, Sun } from "lucide-react";
import type { NavSection, NodeLifecycleState } from "../types/node";

interface SidebarProps {
  active: NavSection;
  onSelect: (section: NavSection) => void;
  state: NodeLifecycleState;
  version: string;
  isDark: boolean;
  onToggleTheme: () => void;
}

const NAV_ITEMS: { id: NavSection; label: string; icon: typeof Activity }[] = [
  { id: "sync", label: "Sync", icon: Activity },
  { id: "sources", label: "Sources", icon: Disc3 },
  { id: "library", label: "Library", icon: FolderKanban },
  { id: "settings", label: "Settings", icon: Settings },
];

function stateLabel(state: NodeLifecycleState): { text: string; tone: string } {
  switch (state) {
    case "connected":
      return { text: "Connected", tone: "text-[#16A34A] dark:text-[#22C55E]" };
    case "handshake":
      return { text: "Awaiting Approval", tone: "text-[#D97706] dark:text-[#F59E0B]" };
    case "stopping":
      return { text: "Disconnecting", tone: "text-[#6B7280] dark:text-[#9CA3AF]" };
    default:
      return { text: "Idle", tone: "text-[#6B7280] dark:text-[#9CA3AF]" };
  }
}

export function Sidebar({
  active,
  onSelect,
  state,
  version,
  isDark,
  onToggleTheme,
}: SidebarProps) {
  const status = stateLabel(state);

  return (
    <aside className="w-[224px] shrink-0 h-full flex flex-col justify-between border-r border-[#E5E7EB] dark:border-[#232832] bg-[#FFFFFF] dark:bg-[#14171D] select-none">
      <div>
        <div className="h-14 px-5 flex items-center gap-2.5 border-b border-[#E5E7EB] dark:border-[#232832]">
          <svg
            width="18"
            height="18"
            viewBox="0 0 24 24"
            fill="none"
            aria-hidden="true"
            className="text-[#111827] dark:text-[#F3F4F6] shrink-0"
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
          <span className="font-display text-[15px] font-semibold tracking-[-0.02em] text-[#111827] dark:text-[#F3F4F6]">
            Melora
          </span>
        </div>

        <nav aria-label="Primary navigation" className="p-3 space-y-1">
          {NAV_ITEMS.map((item) => {
            const Icon = item.icon;
            const isActive = active === item.id;
            return (
              <button
                key={item.id}
                type="button"
                onClick={() => onSelect(item.id)}
                className={`w-full flex items-center gap-2.5 px-3 py-2 rounded-md text-[13.5px] font-medium whitespace-nowrap transition-colors ${
                  isActive
                    ? "bg-[#F3F4F6] dark:bg-[#1E232D] text-[#111827] dark:text-[#F3F4F6]"
                    : "text-[#6B7280] dark:text-[#9CA3AF] hover:text-[#111827] dark:hover:text-[#F3F4F6] hover:bg-[#FAFAFA] dark:hover:bg-[#181C24]"
                }`}
              >
                <Icon className="w-4 h-4 shrink-0" strokeWidth={1.75} />
                <span>{item.label}</span>
              </button>
            );
          })}
        </nav>
      </div>

      <div className="px-4 py-3.5 border-t border-[#E5E7EB] dark:border-[#232832] flex items-center justify-between gap-2">
        <div className="min-w-0">
          <div className={`text-[12px] font-medium truncate ${status.tone}`}>{status.text}</div>
          <div className="font-mono-num text-[11px] text-[#9CA3AF] dark:text-[#6B7280]">
            v{version}
          </div>
        </div>
        <button
          type="button"
          onClick={onToggleTheme}
          title={isDark ? "Switch to light theme" : "Switch to dark theme"}
          aria-label={isDark ? "Switch to light theme" : "Switch to dark theme"}
          className="p-1.5 rounded-md text-[#6B7280] dark:text-[#9CA3AF] hover:text-[#111827] dark:hover:text-[#F3F4F6] hover:bg-[#F3F4F6] dark:hover:bg-[#1E232D] transition-colors shrink-0"
        >
          {isDark ? <Sun className="w-4 h-4" /> : <Moon className="w-4 h-4" />}
        </button>
      </div>
    </aside>
  );
}
