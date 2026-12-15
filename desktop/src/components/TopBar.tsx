import type { ReactNode } from "react";

interface TopBarProps {
  title: string;
  subtitle?: string;
  action?: ReactNode;
}

export function TopBar({ title, subtitle, action }: TopBarProps) {
  return (
    <header className="h-14 shrink-0 px-8 border-b border-[#E5E7EB] dark:border-[#232832] bg-[#FFFFFF] dark:bg-[#14171D] flex items-center justify-between gap-4">
      <div className="flex items-baseline gap-3 min-w-0">
        <h1 className="font-display text-[17px] font-semibold tracking-[-0.02em] text-[#111827] dark:text-[#F3F4F6] whitespace-nowrap">
          {title}
        </h1>
        {subtitle ? (
          <span className="text-[12.5px] text-[#6B7280] dark:text-[#9CA3AF] truncate">
            {subtitle}
          </span>
        ) : null}
      </div>
      {action ? <div className="shrink-0 flex items-center gap-2">{action}</div> : null}
    </header>
  );
}
