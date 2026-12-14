import { Context, InlineKeyboard } from "grammy";
import { Env } from "../../types";
import { getSyncSettings, setSetting } from "../../db/queries";
import { ackToast, menuHeader, renderOrEdit } from "../ui";

const REMOVAL_CYCLE = ["archive", "delete", "keep"] as const;
const FUSE_CYCLE = [50, 30, 70, 0] as const;
const CHANGELOG_CYCLE = ["backend", "both", "silent"] as const;
const PICKER_CYCLE = ["linked", "all"] as const;
const METADATA_CYCLE = ["standard", "rich"] as const;
const REORDER_CYCLE = [50, 25, 100, 0] as const;

const REMOVAL_DESC: Record<string, string> = {
  archive: "Closes the Frontend topic while preserving all uploaded audio intact.",
  delete: "Deletes the Frontend topic and local playlist folder when removed from export.",
  keep: "Leaves the Frontend topic open and untouched when omitted from an export.",
};

const CHANGELOG_DESC: Record<string, string> = {
  backend: "Posts engineering reports to <code>#ops-logs</code> and keeps Frontend General quiet.",
  both: "Posts telemetry to <code>#ops-logs</code> and clean + / - release cards to Frontend General.",
  silent: "Suppresses automated sync reports across both groups.",
};

const PICKER_DESC: Record<string, string> = {
  linked: "Pre-selects only currently linked active playlists when importing a ZIP.",
  all: "Pre-selects every non-ignored CSV in the Archive Picker.",
};

const METADATA_DESC: Record<string, string> = {
  standard: "Embeds Title, Artist, Album, Year, ISRC, Spotify URI & HD cover art.",
  rich: "Also embeds Label, cleaned Copyrights, Genre (Album -> Artist fallback) & BPM from CSV.",
};

function cap(s: string): string {
  return s.charAt(0).toUpperCase() + s.slice(1);
}

export async function renderSettingsMenu(ctx: Context, env: Env): Promise<void> {
  const s = await getSyncSettings(env.DB);
  const fuseLabel = s.massRemovalFuse === 0 ? "Off" : `${s.massRemovalFuse}%`;
  const reorderLabel = s.reorderGuard === 0 ? "Off" : `> ${s.reorderGuard} tracks`;
  const pickerLabel = s.pickerDefault === "linked" ? "Linked Only" : "All Visible";
  const metaLabel = s.audioMetadata === "rich" ? "Rich" : "Standard";

  const html = [
    ...menuHeader(
      ["Melora Settings"],
      "<i>Sync policies, safety guards, archive routing &amp; audio container tagging.</i>"
    ),
    `<b>Removed Playlists</b> · <code>${cap(s.removalPolicy)}</code>`,
    `<i>${REMOVAL_DESC[s.removalPolicy]}</i>`,
    "",
    `<b>Mass-Removal Fuse</b> · <code>${fuseLabel}</code>`,
    "<i>Pauses sync and requests confirmation if a playlist loses more than this share in one run.</i>",
    "",
    `<b>Changelog Output</b> · <code>${cap(s.changelogOutput)}</code>`,
    `<i>${CHANGELOG_DESC[s.changelogOutput]}</i>`,
    "",
    `<b>Picker Default</b> · <code>${pickerLabel}</code>`,
    `<i>${PICKER_DESC[s.pickerDefault]}</i>`,
    "",
    `<b>Audio Metadata</b> · <code>${metaLabel}</code>`,
    `<i>${METADATA_DESC[s.audioMetadata]}</i>`,
    "",
    `<b>Rename Check</b> · <code>${s.renameCheck ? "Enabled" : "Disabled"}</code>`,
    "<i>Prompts when a missing and new CSV share 75%+ track overlap to avoid recreating topics.</i>",
    "",
    `<b>Reorder Guard</b> · <code>${reorderLabel}</code>`,
    "<i>Prompts before mid-playlist reorders that require republishing many tracks.</i>",
  ].join("\n");

  const kb = new InlineKeyboard()
    .text(`Removed Playlists: ${cap(s.removalPolicy)}`, "set:rem")
    .row()
    .text(`Mass-Removal Fuse: ${fuseLabel}`, "set:fuse")
    .text(`Changelog: ${cap(s.changelogOutput)}`, "set:log")
    .row()
    .text(`Picker: ${pickerLabel}`, "set:pck")
    .text(`Metadata: ${metaLabel}`, "set:meta")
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
    const next =
      CHANGELOG_CYCLE[(CHANGELOG_CYCLE.indexOf(s.changelogOutput) + 1) % CHANGELOG_CYCLE.length]!;
    await setSetting(env.DB, "changelog_output", next);
    await ackToast(ctx, `Changelog: ${cap(next)}`);
  } else if (field === "pck") {
    const next = PICKER_CYCLE[(PICKER_CYCLE.indexOf(s.pickerDefault) + 1) % PICKER_CYCLE.length]!;
    await setSetting(env.DB, "picker_default", next);
    await ackToast(ctx, `Picker default: ${next === "linked" ? "Linked Only" : "All Visible"}`);
  } else if (field === "meta") {
    const next =
      METADATA_CYCLE[(METADATA_CYCLE.indexOf(s.audioMetadata) + 1) % METADATA_CYCLE.length]!;
    await setSetting(env.DB, "audio_metadata", next);
    await ackToast(ctx, `Audio metadata: ${cap(next)}`);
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
