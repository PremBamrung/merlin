import { useState, type ReactNode } from "react";
import {
  Brain,
  Cpu,
  Layers,
  MessageSquare,
  Minus,
  Plus,
  RefreshCw,
  RotateCcw,
  Server,
  SlidersHorizontal,
  X,
} from "lucide-react";
import { useSettings, useSettingsModels, useUpdateSettings } from "@/hooks/useSettings";
import { useLlmStatus, useProbeLlm, useSetLlmMode } from "@/hooks/useLlmSource";
import { describeSource } from "@/lib/llmSource";
import type {
  AppSettings,
  ConcurrencyLimits,
  LlmStatus,
  ModelOption,
  SettingItem,
  SettingsPatch,
  ThinkingProfiles,
} from "@/lib/api/endpoints";
import { PanelSlot } from "@/components/layout/panel";
import { PanelButton, PanelSection } from "@/components/layout/PanelParts";
import { Skeleton } from "@/components/ui/skeleton";
import { ErrorState } from "@/components/common/ErrorState";
import { cn } from "@/lib/utils";

/**
 * Settings: the runtime-tunable knobs (merlin.core.tunables). Each knob's
 * default is its .env value; a change here saves at once, overrides it from the
 * next request, and Reset drops the override. Secrets and infrastructure
 * (keys, URLs, provider) stay in .env — they aren't here on purpose.
 */

type SectionId = AppSettings["sections"][number]["id"];

const SECTIONS: Record<SectionId, { title: string; sub: string; icon: typeof Brain }> = {
  source: {
    title: "Model source",
    sub: "Local runs ingest and chat on your own machine's model. When it stops answering, the cloud takes over until it's back. The switch is also on the left rail, above Settings.",
    icon: Server,
  },
  thinking: {
    title: "Thinking",
    sub: "How hard the model reasons before it answers. Higher is slower: on Gemini Flash, each step at medium took about 4s longer than at low.",
    icon: Brain,
  },
  chat: {
    title: "Chat",
    sub: "How library chat searches before it answers.",
    icon: MessageSquare,
  },
  models: {
    title: "Models",
    sub: "Which of your LiteLLM proxy's models each job uses.",
    icon: Cpu,
  },
  profiles: {
    title: "Per-model profiles",
    sub: "Settings tied to one model. While it's the ingest or chat model, its thinking levels replace the ones above (“—” keeps the Thinking section's level), and a chat level also locks both chat composers. The cap limits how many of its requests run at once; the rest wait their turn.",
    icon: SlidersHorizontal,
  },
  grouping: {
    title: "Grouping",
    sub: "How alike items must be (cosine similarity of their embeddings) to count as takes on one subject. Higher is stricter. Tuned for Jina v5: change the embedding model and these need re-tuning.",
    icon: Layers,
  },
};

const KNOBS: Record<string, { label: string; hint: string }> = {
  local_cooldown_seconds: {
    label: "Fallback time (s)",
    hint: "How long to stay on the cloud after the local model stops answering. A background check every 30 s switches back sooner when it answers again.",
  },
  summarize_thinking: {
    label: "Summaries",
    hint: "Writing an item's summary when it's added or re-summarised.",
  },
  classify_thinking: {
    label: "Tags & topics",
    hint: "Tagging each item and filing it under topics, after its summary.",
  },
  discover_thinking: {
    label: "Topic discovery",
    hint: "Grouping the library into proposed new topics.",
  },
  search_step_thinking: {
    label: "Chat: choosing searches",
    hint: "Library chat's first step each turn. The answer itself uses the composer's level, and this never raises it.",
  },
  chat_max_requests: {
    label: "Search budget",
    hint: "Model steps a library-chat turn may take before it has to answer with what it found.",
  },
  chat_model: { label: "Chat model", hint: "Library chat and the Reader's chat." },
  ingest_model: {
    label: "Ingest model",
    hint: "Summaries, tags & topics, and topic discovery.",
  },
  group_threshold: {
    label: "Group",
    hint: "How close items must be to form a group: the home page's “Compare N takes” chip.",
  },
  related_threshold: {
    label: "Related",
    hint: "The Reader's Related panel: other authors' items at least this close.",
  },
  group_min_items: {
    label: "Smallest group",
    hint: "Items a group needs, from at least two authors, before the home page suggests it.",
  },
};

const LEVEL_LABEL: Record<string, string> = {
  minimal: "Minimal",
  low: "Low",
  medium: "Medium",
  high: "High",
};

export default function SettingsRoute() {
  const settings = useSettings();
  const models = useSettingsModels(!!settings.data && settings.data.provider === "litellm");
  const update = useUpdateSettings();
  const llm = useLlmStatus();

  const save = (key: string, value: SettingsPatch[string]) => update.mutate({ [key]: value });

  const renderSection = (section: AppSettings["sections"][number]) => (
    <Section key={section.id} id={section.id}>
      {section.id === "thinking" && !settings.data!.thinking_supported && (
        <Note>
          Thinking levels only apply on the LiteLLM provider (now:{" "}
          {settings.data!.provider}).
        </Note>
      )}
      {section.id === "models" && models.data && !models.data.available && (
        <Note>
          Couldn't list the proxy's models
          {settings.data!.provider !== "litellm" && " (the provider isn't LiteLLM)"}, so
          models can't be changed here right now.
        </Note>
      )}
      {section.id === "source" && <SourcePanel status={llm.data} />}
      {section.id === "profiles" ? (
        <ProfilesEditor
          page={settings.data!}
          section={section}
          models={models.data?.available ? models.data.models : null}
          localModel={llm.data?.local.configured ? llm.data.local.model : null}
          onSave={(patch) => update.mutate(patch)}
        />
      ) : (
        section.settings.map((item) => (
          <Row key={item.key} item={item} onReset={() => save(item.key, null)}>
            {item.kind === "thinking" ? (
              <LevelControl
                item={item}
                disabled={!settings.data!.thinking_supported}
                onChange={(v) => save(item.key, v)}
              />
            ) : item.kind === "int" || item.kind === "float" ? (
              <NumberControl item={item} onChange={(v) => save(item.key, v)} />
            ) : (
              <ModelControl
                item={item}
                models={models.data?.available ? models.data.models : null}
                loading={models.isLoading}
                onChange={(v) => save(item.key, v)}
              />
            )}
          </Row>
        ))
      )}
    </Section>
  );

  return (
    <div className="space-y-5">
      <PanelSlot title="Settings">
        <PanelSection title="Sections">
          {(Object.keys(SECTIONS) as SectionId[]).map((id) => (
            <PanelButton
              key={id}
              label={SECTIONS[id].title}
              icon={SECTIONS[id].icon}
              onClick={() =>
                document.getElementById(`settings-${id}`)?.scrollIntoView({ behavior: "smooth" })
              }
            />
          ))}
        </PanelSection>
      </PanelSlot>

      <div className="flex flex-wrap items-end gap-x-4 gap-y-1">
        <h1 className="font-display text-[26px] font-semibold leading-9 tracking-[-0.03em] md:text-[30px]">
          Settings
        </h1>
        <span className="pb-[7px] font-mono text-[12px] text-fg-subtle">
          saves as you change · applies from the next request
        </span>
      </div>

      {settings.error ? (
        <ErrorState error={settings.error as Error} onRetry={() => settings.refetch()} />
      ) : !settings.data ? (
        <div className="grid gap-4 min-[1280px]:grid-cols-2 min-[1900px]:grid-cols-3">
          {[0, 1, 2].map((i) => (
            <Skeleton key={i} className="h-72 rounded-[12px]" />
          ))}
        </div>
      ) : (
        <div className="grid items-start gap-4 min-[1280px]:grid-cols-2 min-[1900px]:grid-cols-3">
          {/* Model source spans the top: it decides which model everything
              below applies to. */}
          <div className="min-[1280px]:col-span-2 min-[1900px]:col-span-3">
            {settings.data.sections.filter((s) => s.id === "source").map(renderSection)}
          </div>
          {/* Thinking (the tall one) on its own; Chat + Models stack beside it at
              two columns, and become columns of their own at three. */}
          {settings.data.sections
            .filter((s) => s.id === "thinking")
            .map(renderSection)}
          <div className="flex flex-col gap-4 min-[1900px]:contents">
            {settings.data.sections
              .filter((s) => s.id !== "thinking" && s.id !== "source")
              .map(renderSection)}
          </div>
        </div>
      )}
    </div>
  );
}

function Section({ id, children }: { id: SectionId; children: ReactNode }) {
  const meta = SECTIONS[id];
  return (
    <section
      id={`settings-${id}`}
      aria-labelledby={`settings-${id}-title`}
      className="scroll-mt-4 rounded-[12px] border border-border bg-surface"
    >
      <header className="border-b border-border px-5 pb-4 pt-4">
        <h2
          id={`settings-${id}-title`}
          className="flex items-center gap-2 font-display text-[17px] font-semibold tracking-[-0.01em]"
        >
          <meta.icon className="size-4 text-fg-subtle" strokeWidth={1.75} />
          {meta.title}
        </h2>
        <p className="mt-1 text-[13.5px] leading-5 text-fg-muted">{meta.sub}</p>
      </header>
      <div className="divide-y divide-border">{children}</div>
    </section>
  );
}

function Note({ children }: { children: ReactNode }) {
  return (
    <p className="bg-surface-2 px-5 py-2.5 text-[13px] leading-5 text-fg-muted">{children}</p>
  );
}

function Row({
  item,
  onReset,
  children,
}: {
  item: SettingItem;
  onReset: () => void;
  children: ReactNode;
}) {
  const meta = KNOBS[item.key] ?? { label: item.key, hint: "" };
  const def = item.kind === "thinking" ? LEVEL_LABEL[String(item.default)] : item.default;
  return (
    <div className="flex flex-col gap-3 px-5 py-4 sm:flex-row sm:items-center sm:gap-6">
      <div className="min-w-0 flex-1">
        <p id={`knob-${item.key}`} className="text-[14px] font-medium text-fg">
          {meta.label}
        </p>
        {meta.hint && <p className="mt-0.5 text-[13px] leading-5 text-fg-muted">{meta.hint}</p>}
        <p className="mt-1.5 flex flex-wrap items-center gap-x-2 font-mono text-[11.5px] text-fg-subtle">
          <span className="whitespace-nowrap">
            default {def === "" || def == null ? "model's own" : String(def)}
            {!item.overridden && !item.profile && " · in use"}
          </span>
          {item.overridden && (
            <button
              onClick={onReset}
              className="inline-flex items-center gap-1 rounded text-ui-link hover:underline"
              aria-label={`Reset ${meta.label} to default`}
            >
              <RotateCcw className="size-3" /> reset
            </button>
          )}
        </p>
        {item.profile && (
          <p className="mt-1 flex flex-wrap gap-x-1.5 font-mono text-[11.5px] text-fg-muted">
            <span className="whitespace-nowrap">
              in use: {LEVEL_LABEL[item.profile.level] ?? item.profile.level}
            </span>
            <span className="whitespace-nowrap">
              · <span className="text-fg">{item.profile.model}</span> profile
            </span>
          </p>
        )}
      </div>
      <div className={cn("shrink-0", item.profile && "opacity-60")}>{children}</div>
    </div>
  );
}

function LevelControl({
  item,
  disabled,
  onChange,
}: {
  item: SettingItem;
  disabled: boolean;
  onChange: (v: string) => void;
}) {
  return (
    <div
      role="radiogroup"
      aria-labelledby={`knob-${item.key}`}
      className={cn(
        "inline-flex rounded-[9px] border border-border bg-bg p-[3px]",
        disabled && "opacity-50",
      )}
    >
      {(item.options ?? []).map((level) => {
        const on = item.value === level;
        return (
          <button
            key={level}
            role="radio"
            aria-checked={on}
            disabled={disabled}
            onClick={() => !on && onChange(level)}
            className={cn(
              "h-[30px] rounded-[7px] px-3 text-[13px] transition-colors disabled:cursor-not-allowed",
              on ? "bg-surface-2 text-fg shadow-sm" : "text-fg-muted hover:text-fg",
            )}
          >
            {LEVEL_LABEL[level] ?? level}
          </button>
        );
      })}
    </div>
  );
}

function NumberControl({ item, onChange }: { item: SettingItem; onChange: (v: number) => void }) {
  const value = Number(item.value);
  const min = item.min ?? 1;
  const max = item.max ?? 999;
  // Whole numbers step by 1; thresholds (floats) by 0.01, shown to 2 places.
  const isFloat = item.kind === "float";
  const step = isFloat ? 0.01 : 1;
  const round = (n: number) => (isFloat ? Math.round(n * 100) / 100 : Math.round(n));
  const shown = isFloat ? value.toFixed(2) : String(value);
  // A local draft only while typing (null otherwise), so the field always
  // shows the saved value when it isn't being edited.
  const [draft, setDraft] = useState<string | null>(null);

  const commit = (n: number) => {
    setDraft(null);
    if (!Number.isFinite(n)) return;
    const clamped = Math.min(max, Math.max(min, round(n)));
    if (clamped !== value) onChange(clamped);
  };

  return (
    <div className="inline-flex items-center rounded-[9px] border border-border bg-bg p-[3px]">
      <StepButton label="Decrease" disabled={value <= min} onClick={() => commit(value - step)}>
        <Minus className="size-3.5" />
      </StepButton>
      <input
        type="number"
        inputMode={isFloat ? "decimal" : "numeric"}
        min={min}
        max={max}
        step={step}
        value={draft ?? shown}
        aria-labelledby={`knob-${item.key}`}
        onChange={(e) => setDraft(e.target.value)}
        onBlur={() => (draft === null || draft.trim() === "" ? setDraft(null) : commit(Number(draft)))}
        onKeyDown={(e) => {
          if (e.key === "Enter") (e.target as HTMLInputElement).blur();
          if (e.key === "Escape") setDraft(null);
        }}
        className="h-[30px] w-14 bg-transparent text-center font-mono text-[14px] tabular-nums text-fg outline-none [appearance:textfield] [&::-webkit-inner-spin-button]:appearance-none [&::-webkit-outer-spin-button]:appearance-none"
      />
      <StepButton label="Increase" disabled={value >= max} onClick={() => commit(value + step)}>
        <Plus className="size-3.5" />
      </StepButton>
    </div>
  );
}

function StepButton({
  label,
  disabled,
  onClick,
  children,
}: {
  label: string;
  disabled: boolean;
  onClick: () => void;
  children: ReactNode;
}) {
  return (
    <button
      aria-label={label}
      disabled={disabled}
      onClick={onClick}
      className="grid size-[30px] place-items-center rounded-[7px] text-fg-muted transition-colors hover:bg-surface-2 hover:text-fg disabled:opacity-40 disabled:hover:bg-transparent"
    >
      {children}
    </button>
  );
}

function contextLabel(window?: number | null): string {
  if (!window) return "";
  return window >= 1_000_000
    ? ` · ${+(window / 1_000_000).toFixed(1)}M context`
    : ` · ${Math.round(window / 1000)}k context`;
}

function ModelControl({
  item,
  models,
  loading,
  onChange,
}: {
  item: SettingItem;
  models: ModelOption[] | null;
  loading: boolean;
  onChange: (v: string) => void;
}) {
  const current = String(item.value ?? "");
  // Keep the current value selectable even if the proxy no longer lists it.
  const options: ModelOption[] = models
    ? models.some((m) => m.id === current)
      ? models
      : [{ id: current, context_window: null }, ...models]
    : [{ id: current, context_window: null }];

  return (
    <select
      value={current}
      disabled={!models || loading}
      aria-labelledby={`knob-${item.key}`}
      onChange={(e) => e.target.value !== current && onChange(e.target.value)}
      className="h-[38px] w-full min-w-0 rounded-[9px] border border-border bg-bg px-3 font-mono text-[13px] text-fg outline-none transition-colors hover:border-border-strong focus:border-ui-focus-border disabled:opacity-60 sm:w-72"
    >
      {options.map((m) => (
        <option key={m.id} value={m.id}>
          {m.id}
          {contextLabel(m.context_window)}
        </option>
      ))}
    </select>
  );
}

const TASKS: Record<string, { label: string; group: "ingest" | "chat" }> = {
  summarize: { label: "Summaries", group: "ingest" },
  classify: { label: "Tags & topics", group: "ingest" },
  discover: { label: "Topic discovery", group: "ingest" },
  search_step: { label: "Choosing searches", group: "chat" },
  chat: { label: "Answers (locks the composers)", group: "chat" },
};

const CAPS = [1, 2, 3, 4, 6, 8, 16];

/**
 * The per-model maps (model_thinking + model_max_concurrency) as one block per
 * model. Every change saves the whole map. A just-added model lives only here
 * until it gets a level or a cap (the server drops empty profiles).
 */
function ProfilesEditor({
  page,
  section,
  models,
  localModel,
  onSave,
}: {
  page: AppSettings;
  section: AppSettings["sections"][number];
  models: ModelOption[] | null;
  localModel: string | null | undefined;
  onSave: (patch: SettingsPatch) => void;
}) {
  const knob = (key: string) => section.settings.find((s) => s.key === key);
  const profilesItem = knob("model_thinking");
  const limitsItem = knob("model_max_concurrency");
  const profiles = (profilesItem?.value ?? {}) as ThinkingProfiles;
  const limits = (limitsItem?.value ?? {}) as ConcurrencyLimits;
  const valueOf = (key: string) =>
    String(page.sections.flatMap((s) => s.settings).find((s) => s.key === key)?.value ?? "");
  const ingestModel = valueOf("ingest_model");
  const chatModel = valueOf("chat_model");
  const tasks = page.profile_tasks?.length ? page.profile_tasks : Object.keys(TASKS);
  const levels = profilesItem?.options ?? ["minimal", "low", "medium", "high"];

  const [pending, setPending] = useState<string[]>([]);
  const [adding, setAdding] = useState("");
  const names = [...new Set([...Object.keys(profiles), ...Object.keys(limits), ...pending])];
  // The local model isn't one of the proxy's, but it takes a profile too.
  const choices: ModelOption[] = [
    ...(localModel ? [{ id: localModel, context_window: null }] : []),
    ...(models ?? []).filter((m) => m.id !== localModel),
  ];
  const addable = choices.filter((m) => !names.includes(m.id));
  const overridden = [profilesItem, limitsItem].filter((i): i is SettingItem => !!i?.overridden);

  const setLevel = (model: string, task: string, level: string) => {
    const next: ThinkingProfiles = { ...profiles, [model]: { ...(profiles[model] ?? {}) } };
    if (level) next[model][task] = level;
    else delete next[model][task];
    if (!Object.keys(next[model]).length) delete next[model];
    onSave({ model_thinking: next });
  };
  const setCap = (model: string, cap: number | null) => {
    const next: ConcurrencyLimits = { ...limits };
    if (cap) next[model] = cap;
    else delete next[model];
    onSave({ model_max_concurrency: next });
  };
  const remove = (model: string) => {
    setPending((p) => p.filter((m) => m !== model));
    const patch: SettingsPatch = {};
    if (model in profiles) {
      const next = { ...profiles };
      delete next[model];
      patch.model_thinking = next;
    }
    if (model in limits) {
      const next = { ...limits };
      delete next[model];
      patch.model_max_concurrency = next;
    }
    if (Object.keys(patch).length) onSave(patch);
  };

  return (
    <>
      {!page.thinking_supported && (
        <Note>
          Thinking levels only apply on the LiteLLM provider (now: {page.provider}). Caps still
          apply.
        </Note>
      )}
      {names.length === 0 && (
        <p className="px-5 py-4 text-[13px] leading-5 text-fg-muted">
          No profiles yet. Add one for a model that needs its own levels, such as a local model
          that thinks differently from the cloud default.
        </p>
      )}
      {names.map((model) => (
        <div key={model} className="px-5 py-4">
          <div className="flex flex-wrap items-center gap-2">
            <p className="min-w-0 truncate font-mono text-[13.5px] font-medium text-fg">{model}</p>
            {model === localModel && <Badge>local model</Badge>}
            {model === ingestModel && <Badge>ingest model</Badge>}
            {model === chatModel && <Badge>chat model</Badge>}
            <span className="flex-1" />
            <button
              onClick={() => remove(model)}
              className="inline-flex items-center gap-1 rounded text-[12px] text-fg-subtle hover:text-fg"
              aria-label={`Remove the ${model} profile`}
            >
              <X className="size-3.5" /> remove
            </button>
          </div>
          {(["ingest", "chat"] as const).map((group) => (
            <div key={group} className="mt-3">
              <p className="eyebrow mb-1.5">
                {group === "ingest" ? "As ingest model" : "As chat model"}
              </p>
              <div className="space-y-2">
                {tasks
                  .filter((t) => (TASKS[t]?.group ?? "ingest") === group)
                  .map((task) => (
                    <div
                      key={task}
                      className="flex flex-col gap-1.5 sm:flex-row sm:items-center sm:gap-4"
                    >
                      <p
                        id={`profile-${model}-${task}`}
                        className="min-w-0 flex-1 text-[13px] text-fg-muted"
                      >
                        {TASKS[task]?.label ?? task}
                      </p>
                      <Segmented
                        labelledBy={`profile-${model}-${task}`}
                        options={["", ...levels]}
                        value={profiles[model]?.[task] ?? ""}
                        disabled={!page.thinking_supported}
                        onChange={(v) => setLevel(model, task, v)}
                      />
                    </div>
                  ))}
              </div>
            </div>
          ))}
          <div className="mt-3 flex flex-col gap-1.5 sm:flex-row sm:items-center sm:gap-4">
            <p id={`profile-${model}-cap`} className="min-w-0 flex-1 text-[13px] text-fg-muted">
              Requests at once
            </p>
            <select
              aria-labelledby={`profile-${model}-cap`}
              value={limits[model] ?? 0}
              onChange={(e) => setCap(model, Number(e.target.value) || null)}
              className="h-[32px] w-full rounded-[9px] border border-border bg-bg px-2.5 font-mono text-[13px] text-fg outline-none transition-colors hover:border-border-strong focus:border-ui-focus-border sm:w-40"
            >
              <option value={0}>no cap</option>
              {[...new Set([...CAPS, limits[model] ?? 1])]
                .sort((a, b) => a - b)
                .map((n) => (
                  <option key={n} value={n}>
                    {n} at a time
                  </option>
                ))}
            </select>
          </div>
        </div>
      ))}
      <div className="flex flex-col gap-2 px-5 py-4 sm:flex-row sm:items-center">
        <select
          aria-label="Model to add a profile for"
          value={adding}
          disabled={!addable.length}
          onChange={(e) => setAdding(e.target.value)}
          className="h-[38px] w-full min-w-0 rounded-[9px] border border-border bg-bg px-3 font-mono text-[13px] text-fg outline-none transition-colors hover:border-border-strong focus:border-ui-focus-border disabled:opacity-60 sm:w-72"
        >
          <option value="">
            {!choices.length
              ? "Proxy models unavailable"
              : addable.length
                ? "Pick a model…"
                : "Every model has a profile"}
          </option>
          {addable.map((m) => (
            <option key={m.id} value={m.id}>
              {m.id}
              {m.id === localModel ? " (local)" : ""}
            </option>
          ))}
        </select>
        <button
          disabled={!adding}
          onClick={() => {
            setPending((p) => [...p, adding]);
            setAdding("");
          }}
          className="inline-flex h-[38px] items-center justify-center gap-1.5 rounded-[9px] border border-border px-3.5 text-[13px] text-fg transition-colors hover:border-border-strong disabled:opacity-50"
        >
          <Plus className="size-3.5" /> Add profile
        </button>
      </div>
      <p className="flex flex-wrap items-center gap-x-2 px-5 py-3 font-mono text-[11.5px] text-fg-subtle">
        {overridden.length ? (
          <>
            <span>saved here, over MODEL_THINKING / MODEL_MAX_CONCURRENCY in .env</span>
            <button
              onClick={() => onSave(Object.fromEntries(overridden.map((i) => [i.key, null])))}
              className="inline-flex items-center gap-1 rounded text-ui-link hover:underline"
            >
              <RotateCcw className="size-3" /> reset to .env
            </button>
          </>
        ) : (
          <span>from .env (MODEL_THINKING / MODEL_MAX_CONCURRENCY) · in use</span>
        )}
      </p>
    </>
  );
}

/**
 * Local/Cloud for the Settings page (the rail has a one-click version): the
 * mode, where calls go right now, and the local endpoint's last check.
 */
function SourcePanel({ status }: { status: LlmStatus | undefined }) {
  const setMode = useSetLlmMode();
  const probe = useProbeLlm();
  if (!status) return <Skeleton className="m-5 h-16 rounded-[9px]" />;
  const { local } = status;
  const checked = local.last_checked
    ? new Date(local.last_checked).toLocaleTimeString([], { hour: "numeric", minute: "2-digit" })
    : null;

  return (
    <>
      {!local.configured && (
        <Note>
          No local model is configured. Set LOCAL_LLM_BASE_URL and LOCAL_LLM_MODEL in .env to use
          one.
        </Note>
      )}
      <div className="flex flex-col gap-3 px-5 py-4 sm:flex-row sm:items-center sm:gap-6">
        <div className="min-w-0 flex-1">
          <p id="knob-llm_mode" className="text-[14px] font-medium text-fg">
            Use
          </p>
          <p className="mt-0.5 flex items-start gap-2 text-[13px] leading-5 text-fg-muted">
            <span
              aria-hidden
              className={cn(
                "mt-[7px] size-2 shrink-0 rounded-full",
                status.active === "local"
                  ? "bg-success"
                  : status.active === "fallback"
                    ? "bg-fail"
                    : "bg-fg-subtle",
              )}
            />
            <span role="status">{describeSource(status)}</span>
          </p>
        </div>
        <div
          role="radiogroup"
          aria-labelledby="knob-llm_mode"
          className="inline-flex shrink-0 self-start rounded-[9px] border border-border bg-bg p-[3px] sm:self-auto"
        >
          {(["cloud", "local"] as const).map((mode) => {
            const on = status.mode === mode;
            return (
              <button
                key={mode}
                role="radio"
                aria-checked={on}
                disabled={(mode === "local" && !local.configured) || setMode.isPending}
                onClick={() => !on && setMode.mutate(mode)}
                className={cn(
                  "h-[30px] rounded-[7px] px-3.5 text-[13px] transition-colors disabled:cursor-not-allowed disabled:opacity-50",
                  on ? "bg-surface-2 text-fg shadow-sm" : "text-fg-muted hover:text-fg",
                )}
              >
                {mode === "cloud" ? "Cloud" : "Local"}
              </button>
            );
          })}
        </div>
      </div>
      {local.configured && (
        <div className="flex flex-col gap-2 px-5 py-3 sm:flex-row sm:items-center sm:gap-6">
          <p className="flex min-w-0 flex-1 flex-wrap gap-x-2 gap-y-0.5 font-mono text-[11.5px] text-fg-subtle">
            <span className="text-fg-muted">{local.model}</span>
            <span className="break-all">· {local.base_url}</span>
            {local.context_window ? <span>· {contextLabel(local.context_window).slice(3)}</span> : null}
            <span className="whitespace-nowrap">
              ·{" "}
              {local.reachable === null
                ? "not checked yet"
                : `${local.reachable ? "reachable" : "unreachable"}${checked ? ` at ${checked}` : ""}`}
            </span>
            {local.error && <span className="basis-full break-words text-fail">{local.error}</span>}
          </p>
          <button
            onClick={() => probe.mutate()}
            disabled={probe.isPending}
            className="inline-flex h-[32px] shrink-0 items-center justify-center gap-1.5 self-start rounded-[9px] border border-border px-3 text-[12.5px] text-fg transition-colors hover:border-border-strong disabled:opacity-50 sm:self-auto"
          >
            <RefreshCw className={cn("size-3.5", probe.isPending && "animate-spin")} /> Check now
          </button>
        </div>
      )}
    </>
  );
}

function Badge({ children }: { children: ReactNode }) {
  return (
    <span className="rounded-full border border-border bg-surface-2 px-2 py-px text-[11.5px] text-fg-muted">
      {children}
    </span>
  );
}

function Segmented({
  labelledBy,
  options,
  value,
  disabled,
  onChange,
}: {
  labelledBy: string;
  options: string[];
  value: string;
  disabled: boolean;
  onChange: (v: string) => void;
}) {
  return (
    <div
      role="radiogroup"
      aria-labelledby={labelledBy}
      className={cn(
        "inline-flex self-start rounded-[9px] border border-border bg-bg p-[3px]",
        disabled && "opacity-50",
      )}
    >
      {options.map((level) => {
        const on = value === level;
        return (
          <button
            key={level || "none"}
            role="radio"
            aria-checked={on}
            disabled={disabled}
            title={level ? undefined : "Use the Thinking section's level"}
            aria-label={level ? undefined : "Use the Thinking section's level"}
            onClick={() => !on && onChange(level)}
            className={cn(
              "h-[28px] rounded-[7px] px-2.5 text-[12.5px] transition-colors disabled:cursor-not-allowed",
              on ? "bg-surface-2 text-fg shadow-sm" : "text-fg-muted hover:text-fg",
            )}
          >
            {level ? (LEVEL_LABEL[level] ?? level) : "—"}
          </button>
        );
      })}
    </div>
  );
}
