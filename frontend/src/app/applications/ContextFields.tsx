"use client";
import { useQuery } from "@tanstack/react-query";
import { Toggle } from "@/components/ui";
import { applicationsApi } from "@/lib/api/resources";
import type { ApplicationContext, ContextDefaults } from "@/lib/api/types";

/** The Context section as typed: numbers stay strings until sent, so a field can be cleared while editing. */
export interface ContextValue {
  usablePercent: string;
  passagesShare: string;
  historyShare: string;
  attachmentsShare: string;
  minPassages: string;
  historyMode: ApplicationContext["history_mode"];
  followUpRewrite: boolean;
}

const SHARES = [
  ["passagesShare", "Passages", "passages"],
  ["historyShare", "History", "history"],
  ["attachmentsShare", "Attachments", "Attachments"],
] as const;

export const SPLIT_ERROR = "Passages, history and Attachments must each be 0–100 and add up to 100.";
const MIN_PASSAGES_ERROR = "Minimum passages must be a whole number, 0 or more.";

export const useContextDefaults = () => useQuery({ queryKey: ["context-defaults"], queryFn: applicationsApi.contextDefaults, staleTime: Infinity });

export function contextValue(context: ApplicationContext): ContextValue {
  return {
    usablePercent: String(Math.round(context.usable_fraction * 1000) / 10),
    passagesShare: String(context.passages_share),
    historyShare: String(context.history_share),
    attachmentsShare: String(context.attachments_share),
    minPassages: String(context.min_passages),
    historyMode: context.history_mode,
    followUpRewrite: context.follow_up_rewrite,
  };
}

function asContext(value: ContextValue): ApplicationContext {
  return {
    usable_fraction: Number(value.usablePercent) / 100,
    passages_share: Number(value.passagesShare),
    history_share: Number(value.historyShare),
    attachments_share: Number(value.attachmentsShare),
    min_passages: Number(value.minPassages),
    history_mode: value.historyMode,
    follow_up_rewrite: value.followUpRewrite,
  };
}

/** Only the settings that differ from ``base``, so the rest keep following the operator's defaults; undefined if none. */
export function contextChanges(value: ContextValue | null, base: ApplicationContext | undefined): Partial<ApplicationContext> | undefined {
  if (!value || !base) return undefined;
  const next = asContext(value);
  const changed = (Object.keys(next) as (keyof ApplicationContext)[]).filter((key) => next[key] !== base[key]);
  return changed.length ? Object.fromEntries(changed.map((key) => [key, next[key]])) : undefined;
}

const wholeNumber = (s: string) => s.trim() !== "" && Number.isInteger(Number(s)) && Number(s) >= 0;

function splitError(value: ContextValue): string | null {
  const shares = SHARES.map(([key]) => value[key]);
  const valid = shares.every((s) => wholeNumber(s) && Number(s) <= 100);
  return valid && shares.reduce((sum, s) => sum + Number(s), 0) === 100 ? null : SPLIT_ERROR;
}

function minPassagesError(value: ContextValue): string | null {
  return wholeNumber(value.minPassages) ? null : MIN_PASSAGES_ERROR;
}

/** Whether the settings cannot be saved as typed. Caps are the API's to enforce, so its message names the limit. */
export function contextInvalid(value: ContextValue | null): boolean {
  return !!value && !!(splitError(value) || minPassagesError(value));
}

/** Tokens the way people say them: 983, 4.8K, 154K (K = 1024). */
export function tokens(count: number): string {
  if (count < 1024) return String(Math.round(count));
  const k = count / 1024;
  return `${k < 10 ? String(Number(k.toFixed(1))) : Math.round(k)}K`;
}

function budgetPreview(window: number, value: ContextValue): string {
  const usable = window * (Number(value.usablePercent) / 100);
  const parts = SHARES.map(([key, , noun]) => `${tokens((usable * Number(value[key])) / 100)} ${noun}`);
  return `${tokens(window)} window → ${tokens(usable)} usable → ${parts.join(" / ")}`;
}

/**
 * How the Application shares its model's Context window. ``window`` is the model configuration's, or null for the
 * operator's default.
 */
export function ContextFields({
  value,
  onChange,
  window,
  defaults,
}: {
  value: ContextValue;
  onChange: (patch: Partial<ContextValue>) => void;
  window: number | null;
  defaults: ContextDefaults | undefined;
}) {
  const shown = window ?? defaults?.default_window;
  const error = splitError(value);
  const minError = minPassagesError(value);
  return (
    <div className="space-y-4">
      <p className="text-sm text-muted">
        {shown ? (
          <>
            The model reads <strong className="font-mono text-fg">{tokens(shown)}</strong> tokens at once
            {window ? " (its Context window)" : " (your operator's default; set the model's Context window to change it)"}.
          </>
        ) : (
          "The model's Context window is set with the model."
        )}
      </p>

      <div className="grid grid-cols-1 gap-4 sm:grid-cols-2">
        <div>
          <label className="label" htmlFor="ctx-usable">
            Usable share of the window (%)
          </label>
          <input id="ctx-usable" className="input font-mono" type="number" step="any" inputMode="decimal" value={value.usablePercent} onChange={(e) => onChange({ usablePercent: e.target.value })} />
          <p className="mt-1.5 text-xs text-muted">
            A fuller prompt is slower and harder for the model to use well.
            {defaults && ` At most ${Math.round(defaults.max_usable_fraction * 100)}%.`}
          </p>
        </div>
        <div>
          <label className="label" htmlFor="ctx-min-passages">
            Minimum passages
          </label>
          <input
            id="ctx-min-passages"
            className="input font-mono"
            type="number"
            step={1}
            inputMode="numeric"
            aria-invalid={!!minError}
            aria-describedby={minError ? "ctx-min-passages-error" : undefined}
            value={value.minPassages}
            onChange={(e) => onChange({ minPassages: e.target.value })}
          />
          {minError ? (
            <p id="ctx-min-passages-error" role="alert" className="mt-1.5 text-xs text-danger">
              {minError}
            </p>
          ) : (
            <p className="mt-1.5 text-xs text-muted">
              Always kept, however tight the budget.{defaults && ` At most ${defaults.max_passages}.`}
            </p>
          )}
        </div>
      </div>

      <fieldset>
        <legend className="label">Split of what is left after the system prompt and question</legend>
        <div className="grid grid-cols-3 gap-4">
          {SHARES.map(([key, label]) => (
            <div key={key}>
              <label className="text-xs text-muted" htmlFor={`ctx-${key}`}>
                {label} (%)
              </label>
              <input
                id={`ctx-${key}`}
                className="input font-mono"
                type="number"
                step={1}
                inputMode="numeric"
                aria-invalid={!!error}
                aria-describedby={error ? "ctx-split-error" : undefined}
                value={value[key]}
                onChange={(e) => onChange({ [key]: e.target.value })}
              />
            </div>
          ))}
        </div>
        {error ? (
          <p id="ctx-split-error" role="alert" className="mt-1.5 text-xs text-danger">
            {error}
          </p>
        ) : (
          <p className="mt-1.5 text-xs text-muted">A share one category does not use goes to the others.</p>
        )}
      </fieldset>

      <div>
        <label className="label" htmlFor="ctx-history-mode">
          History handling
        </label>
        <select id="ctx-history-mode" className="input" value={value.historyMode} onChange={(e) => onChange({ historyMode: e.target.value as ContextValue["historyMode"] })}>
          <option value="summary">Newest turns, with older ones summarised</option>
          <option value="window">Newest turns only</option>
        </select>
        <p className="mt-1.5 text-xs text-muted">A summary keeps the gist of a long Conversation; it is stored with the Conversation and deleted with it.</p>
      </div>

      <Toggle
        checked={value.followUpRewrite}
        onChange={(followUpRewrite) => onChange({ followUpRewrite })}
        label="Rewrite follow-up questions"
        description="Turns “and next year?” into a standalone question before searching. One extra model call per follow-up."
      />

      {shown && !error && Number(value.usablePercent) > 0 && (
        <p data-testid="context-preview" aria-live="polite" className="rounded-control bg-sunken px-3 py-2 font-mono text-xs text-fg">
          {budgetPreview(shown, value)}
        </p>
      )}
    </div>
  );
}
