import { Context, InlineKeyboard } from "grammy";
import { Env } from "../../types";
import { getSyncSettings, setSetting } from "../../db/queries";
import { ackToast, menuHeader, renderOrEdit } from "../ui";

const REMOVAL_CYCLE = ["archive", "delete", "keep"] as const;
const FUSE_CYCLE = [50, 30, 70, 0] as const;
const CHANGELOG_CYCLE = ["backend", "both", "silent"] as const;
const REORDER_CYCLE = [50, 25, 100, 0] as const;

const REMOVAL_DESC: Record<string, string> = {
  archive: "Closes the Frontend topic while keeping uploaded tracks intact.",
  delete: "Deletes the Frontend topic when a playlist disappears from export.",
  keep: "Leaves the Frontend topic open and untouched.",
};

const CHANGELOG_DESC: Record<string, string> = {
  backend: "Posts sync reports to <code>#ops-logs</code> and keeps Frontend General silent.",
  both: "Posts sync reports to both <code>#ops-logs</code> and Frontend General.",
  silent: "Suppresses automated changelog messages.",
};

function cap(s: string): string {
  return s.charAt(0).toUpperCase() + s.slice(1);
}

export async function renderSettingsMenu(ctx: Context, env: Env): Promise<void> {
  const s = await getSyncSettings(env.DB);
  const fuseLabel = s.massRemovalFuse === 0 ? "Off" : `${s.massRemovalFuse}%`;
  const reorderLabel = s.reorderGuard === 0 ? "Off" : `> ${s.reorderGuard} tracks`;

  const html = [
    ...menuHeader(["Melora Settings"]),
    `<b>Removed Playlists</b> · <code>${cap(s.removalPolicy)}</code>`,
    `<i>${REMOVAL_DESC[s.removalPolicy]}</i>`,
    "",
    `<b>Mass-Removal Fuse</b> · <code>${fuseLabel}</code>`,
    "<i>Pauses deletions if a playlist drops beyond this threshold in one run.</i>",
    "",
    `<b>Changelog Output</b> · <code>${cap(s.changelogOutput)}</code>`,
    `<i>${CHANGELOG_DESC[s.changelogOutput]}</i>`,
    "",
    `<b>Rename Check</b> · <code>${s.renameCheck ? "Enabled" : "Disabled"}</code>`,
    "<i>Prompts when a missing and new CSV share 75%+ track overlap.</i>",
    "",
    `<b>Reorder Guard</b> · <code>${reorderLabel}</code>`,
    "<i>Prompts before mid-playlist reorders that republish many tracks.</i>",
  ].join("\n");

  const kb = new InlineKeyboard()
    .text(`Removed Playlists: ${cap(s.removalPolicy)}`, "set:rem")
    .row()
    .text(`Mass-Removal Fuse: ${fuseLabel}`, "set:fuse")
    .row()
    .text(`Changelog Output: ${cap(s.changelogOutput)}`, "set:log")
    .row()
    .text(`Rename Check: ${s.renameCheck ? "On" : "Off"}`, "set:ren")
    .text(`Reorder Guard: ${s.reorderGuard === 0 ? "Off" : s.reorderGuard}`, "set:reo")
    .row()
    .text("Close", "ui:close");

  await renderOrEdit(ctx, html, kb);
}

export async function handleSettingsCallback(
  ctx: Context,
  env: Env,
  parts: string[]
): Promise<void> {
  const s = await getSyncSettings(env.DB);
  const field = parts[1];

  if (field === "rem") {
    const next = REMOVAL_CYCLE[(REMOVAL_CYCLE.indexOf(s.removalPolicy) + 1) % REMOVAL_CYCLE.length]!;
    await setSetting(env.DB, "removal_policy", next);
    await ackToast(ctx, `Removed playlists: ${cap(next)}`);
  } else if (field === "fuse") {
    const idx = FUSE_CYCLE.indexOf(s.massRemovalFuse as (typeof FUSE_CYCLE)[number]);
    const next = FUSE_CYCLE[(idx + 1) % FUSE_CYCLE.length]!;
    await setSetting(env.DB, "mass_removal_fuse", String(next));
    await ackToast(ctx, `Mass-removal fuse: ${next === 0 ? "Off" : `${next}%`}`);
  } else if (field === "log") {
    const next = CHANGELOG_CYCLE[(CHANGELOG_CYCLE.indexOf(s.changelogOutput) + 1) % CHANGELOG_CYCLE.length]!;
    await setSetting(env.DB, "changelog_output", next);
    await ackToast(ctx, `Changelog: ${cap(next)}`);
  } else if (field === "ren") {
    const next = !s.renameCheck;
    await setSetting(env.DB, "rename_check", next ? "1" : "0");
    await ackToast(ctx, `Rename check: ${next ? "On" : "Off"}`);
  } else if (field === "reo") {
    const idx = REORDER_CYCLE.indexOf(s.reorderGuard as (typeof REORDER_CYCLE)[number]);
    const next = REORDER_CYCLE[(idx + 1) % REORDER_CYCLE.length]!;
    await setSetting(env.DB, "reorder_guard", String(next));
    await ackToast(ctx, `Reorder guard: ${next === 0 ? "Off" : `>${next}`}`);
  }

  await renderSettingsMenu(ctx, env);
}
