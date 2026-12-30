import { SANDBOX_KEY } from "../browser-data";
import type { StateCreator } from "zustand";
import type {
  AgentPersonaConfig,
  PermissionMode,
  SessionData,
} from "../../types/mission";
import { fetchDefaultAgent } from "../default-agent";
import { fetchPatiently } from "../fetchPatiently";
import { detailOf } from "../responseDetail";
import { DEFAULT_AGENTS, usableDefaultAgent } from "./helpers";
import type { MissionStore, AgentsSlice } from "./types";

/** The choice being saved, if any (see `choicesSaved`). */
let saving: Promise<unknown> = Promise.resolve();

/** Resolves once the choices made so far are saved, or refused and taken back. */
export async function choicesSaved(): Promise<void> {
  await saving;
}

type Changes = { agent_id?: string; metadata: Record<string, unknown> };

/**
 * Saves a choice of the open conversation: what changed and nothing else, for the owner alone may
 * change the supervision mode. Choices are saved one after the other, in the order they were made.
 * Null when it is saved, else why not.
 */
function saveChoice(session: SessionData, changes: Changes): Promise<string | null> {
  const save = async () => {
    const res = await fetch(`/v1/sessions/${session.session_id}`, {
      method: "PATCH",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(changes),
      signal: AbortSignal.timeout(8000),
    }).catch(() => null);
    if (res?.ok) return null;
    return res ? detailOf(res, `the server answered with an error (${res.status}).`) : "the server could not be reached.";
  };
  const saved = saving.then(save);
  saving = saved;
  return saved;
}

export const createAgentsSlice: StateCreator<MissionStore, [], [], AgentsSlice> = (set, get) => {
  type Shown = Partial<Pick<MissionStore, "activeAgent" | "inferenceMode" | "selectedModel" | "permissionMode">>;

  type Kept = { session: SessionData | null; values: Required<Shown> };
  /** While choices are being saved: the latest one, and what the server is known to hold. */
  const saved = new Map<string, { ticket: symbol; kept: Kept }>();

  /** Shows a choice at once, saves it, and takes it back with the reason when it is refused. */
  const choose = async (what: string, shown: Shown, changes: Changes): Promise<void> => {
    const asShown = () => {
      const { session, activeAgent, inferenceMode, selectedModel, permissionMode } = get();
      return { session, values: { activeAgent, inferenceMode, selectedModel, permissionMode } };
    };
    const { session, values } = asShown();
    const adopt = (values: Shown, { agent_id, metadata }: Changes) =>
      set((state) => ({
        ...values,
        session: state.session && {
          ...state.session,
          ...(agent_id ? { agent_id } : {}),
          ...("inference_mode" in metadata ? { inference_mode: metadata.inference_mode as SessionData["inference_mode"] } : {}),
          ...("selected_model" in metadata ? { selected_model: metadata.selected_model as string } : {}),
          metadata: { ...(state.session.metadata || {}), ...metadata },
        },
      }));
    adopt(shown, changes);
    if (!session || session.is_draft || session.session_id === "draft") return;
    // An agent and a model replace each other.
    const group = `${session.session_id}:${what === "model" ? "agent" : what}`;
    const ticket = Symbol();
    saved.set(group, { ticket, kept: saved.get(group)?.kept ?? { session, values } });
    const chosen = asShown();
    const problem = await saveChoice(session, changes);
    const standing = saved.get(group);
    if (standing?.ticket !== ticket) {
      // A later choice is on screen: it stands, and falls back to this one if this one was saved.
      if (problem === null && standing) standing.kept = chosen;
      return;
    }
    saved.delete(group);
    if (problem === null || get().session?.session_id !== session.session_id) return;
    const { kept } = standing;
    const before = kept.session ?? session;
    const keys = Object.keys(shown) as (keyof Shown)[];
    adopt(Object.fromEntries(keys.map((key) => [key, kept.values[key]])), {
      ...(changes.agent_id ? { agent_id: before.agent_id || kept.values.activeAgent.id } : {}),
      metadata: Object.fromEntries(Object.keys(changes.metadata).map((key) => [key, before.metadata?.[key]])),
    });
    set({ attachmentError: `The ${what} was not changed: ${problem}` });
  };

  return {
  activeAgent: DEFAULT_AGENTS[0],
  availableAgents: DEFAULT_AGENTS,
  agentsLoaded: false,
  inferenceMode: "agent",
  // Nothing until the server names its default: a model written here was sent for agents that
  // have none, over the organization's default and whichever provider it has a key for.
  selectedModel: "",
  permissionMode: "",
  selectedSandboxId: (() => {
    try { return localStorage.getItem(SANDBOX_KEY) || ""; } catch { return ""; }
  })(),
  modelsLoaded: false,
  defaultAgentId: "",
  availableModels: [
    { id: "openrouter/deepseek/deepseek-v4.1-flash", name: "DeepSeek V4.1 Flash", context_window: 1048576, provider: "DeepSeek" },
    { id: "anthropic/claude-3.5-sonnet", name: "Claude 3.5 Sonnet", context_window: 200000, provider: "Anthropic" },
    { id: "anthropic/claude-3.7-sonnet", name: "Claude 3.7 Sonnet", context_window: 200000, provider: "Anthropic" },
    { id: "openai/gpt-4o", name: "GPT-4o Omnimodel", context_window: 128000, provider: "OpenAI" },
    { id: "openai/gpt-4o-mini", name: "GPT-4o Mini", context_window: 128000, provider: "OpenAI" },
  ],
  setActiveAgent: (activeAgent) => {
    set({
      activeAgent,
      inferenceMode: "agent",
      selectedModel: activeAgent.model || get().selectedModel,
    });
  },
  setAvailableAgents: (availableAgents) => set({ availableAgents, agentsLoaded: true }),
  agentDraft: null,
  agentDraftSaved: null,
  openAgentDraft: (draft) => set({ agentDraft: draft, agentDraftSaved: draft }),
  patchAgentDraft: (changes) => {
    const current = get().agentDraft;
    if (current) set({ agentDraft: { ...current, ...changes } });
  },
  setInferenceMode: (inferenceMode) => set({ inferenceMode }),
  selectAgent: (agent: AgentPersonaConfig) => {
    const selectedModel = agent.model || get().selectedModel;
    void choose(
      "agent",
      { activeAgent: agent, inferenceMode: "agent", selectedModel },
      { agent_id: agent.id, metadata: { agent_id: agent.id, inference_mode: "agent", selected_model: selectedModel } }
    );
    // On its own: someone who may choose the agent may not be the one who sets the supervision.
    if (agent.default_permission_mode) get().setPermissionMode(agent.default_permission_mode);
  },
  setSelectedSandboxId: (id: string) => {
    set({ selectedSandboxId: id });
    try { localStorage.setItem(SANDBOX_KEY, id); } catch {}
  },
  // Without a choice of its own, the session follows the organization's default.
  setPermissionMode: (mode: PermissionMode | "") =>
    void choose("supervision mode", { permissionMode: mode }, { metadata: { permission_mode: mode || null } }),
  adoptPermissionMode: (mode) =>
    set((state) => ({
      permissionMode: mode,
      session: state.session && { ...state.session, metadata: { ...(state.session.metadata || {}), permission_mode: mode } },
    })),
  setReasoningEffort: (effort) =>
    void choose("reasoning effort", {}, { metadata: { reasoning_effort: effort ?? null } }),
  selectDirectModel: (modelId: string) =>
    void choose(
      "model",
      { inferenceMode: "direct", selectedModel: modelId },
      { metadata: { inference_mode: "direct", selected_model: modelId } }
    ),
  fetchAgents: async () => {
    try {
      const [res, defaultAgent] = await Promise.all([
        fetchPatiently("/v1/agents"),
        fetchDefaultAgent(AbortSignal.timeout(15_000)),
      ]);
      const knownDefault = get().defaultAgentId;
      // Not read this time: what was known stands.
      const defaultAgentId = defaultAgent ? (defaultAgent.agent_id ?? "") : knownDefault;
      set({ defaultAgentId });
      if (res.ok) {
        const data = await res.json();
        if (Array.isArray(data) && data.length > 0) {
          set({ availableAgents: data, agentsLoaded: true });
          // The open session's agent wins: it may have been restored before the list arrived,
          // when only the defaults were known. A new session opened before the member's default
          // was known takes it now; one whose agent was already picked keeps that choice.
          const session = get().session;
          const freshDefault =
            session?.is_draft && defaultAgentId !== knownDefault ? usableDefaultAgent(data, defaultAgentId) : undefined;
          const wanted =
            freshDefault?.id ||
            session?.agent_id ||
            (session?.metadata?.agent_id as string | undefined) ||
            get().activeAgent.id;
          const matching = data.find((a: AgentPersonaConfig) => a.id === wanted && a.enabled !== false);
          if (matching) {
            const draft = get().session;
            set({ activeAgent: matching, ...(draft?.is_draft ? { session: { ...draft, agent_id: matching.id } } : {}) });
          } else {
            const firstActive = data.find((a: AgentPersonaConfig) => a.enabled !== false);
            if (firstActive) {
              set({ activeAgent: firstActive });
            }
          }
        }
      }
    } catch {
      // Maintain defaults
    }
    return get().agentsLoaded;
  },
  fetchModels: async () => {
    try {
      const res = await fetchPatiently("/v1/models");
      if (res.ok) {
        const data = await res.json();
        if (data.models && Array.isArray(data.models) && data.models.length > 0) {
          set({ availableModels: data.models, modelsLoaded: true });
          if (data.default_model && !get().selectedModel) {
            set({ selectedModel: data.default_model });
          }
        }
      }
    } catch {
      // Maintain default models
    }
  },
  setSelectedModel: (selectedModel) => set({ selectedModel }),
  setAvailableModels: (availableModels) => set({ availableModels }),
};
};
