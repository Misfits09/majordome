import type { StateCreator } from "zustand";
import type {
  AgentPersonaConfig,
  PermissionMode,
  SessionData,
} from "../../types/mission";
import { fetchDefaultAgent } from "../default-agent";
import { fetchPatiently } from "../fetchPatiently";
import { DEFAULT_AGENTS, usableDefaultAgent } from "./helpers";
import type { MissionStore, AgentsSlice } from "./types";

export const createAgentsSlice: StateCreator<MissionStore, [], [], AgentsSlice> = (set, get) => ({
  activeAgent: DEFAULT_AGENTS[0],
  availableAgents: DEFAULT_AGENTS,
  agentsLoaded: false,
  inferenceMode: "agent",
  // Nothing until the server names its default: a model written here was sent for agents that
  // have none, over the organization's default and whichever provider it has a key for.
  selectedModel: "",
  permissionMode: "",
  selectedSandboxId: (() => {
    try { return localStorage.getItem("majordome_selected_sandbox_id") || ""; } catch { return ""; }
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
    const currentSession = get().session;
    const updatedModel = agent.model || get().selectedModel;
    const modeUpdate = agent.default_permission_mode ? { permissionMode: agent.default_permission_mode } : {};
    set({
      activeAgent: agent,
      inferenceMode: "agent",
      selectedModel: updatedModel,
      ...modeUpdate,
    });
    if (currentSession) {
      const metadata = {
        ...(currentSession.metadata || {}),
        agent_id: agent.id,
        inference_mode: "agent",
        selected_model: updatedModel,
        ...(agent.default_permission_mode ? { permission_mode: agent.default_permission_mode } : {}),
      };
      const updatedSession: SessionData = {
        ...currentSession,
        agent_id: agent.id,
        inference_mode: "agent",
        selected_model: updatedModel,
        metadata,
      };
      set({ session: updatedSession });
      if (!currentSession.is_draft && currentSession.session_id !== "draft") {
        fetch(`/v1/sessions/${currentSession.session_id}`, {
          method: "PATCH",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ agent_id: agent.id, metadata: updatedSession.metadata }),
        }).catch(() => {});
      }
    }
  },
  setSelectedSandboxId: (id: string) => {
    set({ selectedSandboxId: id });
    try { localStorage.setItem("majordome_selected_sandbox_id", id); } catch {}
  },
  setPermissionMode: (mode: PermissionMode) => {
    const currentSession = get().session;
    set({ permissionMode: mode });
    if (!currentSession) return;
    const metadata = { ...(currentSession.metadata || {}), permission_mode: mode };
    set({ session: { ...currentSession, metadata } });
    if (!currentSession.is_draft && currentSession.session_id !== "draft") {
      fetch(`/v1/sessions/${currentSession.session_id}`, {
        method: "PATCH",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ metadata: { permission_mode: mode } }),
      }).catch(() => {});
    }
  },
  selectDirectModel: (modelId: string) => {
    const currentSession = get().session;
    set({
      inferenceMode: "direct",
      selectedModel: modelId,
    });
    if (currentSession) {
      const updatedSession: SessionData = {
        ...currentSession,
        inference_mode: "direct",
        selected_model: modelId,
        metadata: {
          ...(currentSession.metadata || {}),
          inference_mode: "direct",
          selected_model: modelId,
        },
      };
      set({ session: updatedSession });
      if (!currentSession.is_draft && currentSession.session_id !== "draft") {
        fetch(`/v1/sessions/${currentSession.session_id}`, {
          method: "PATCH",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ metadata: updatedSession.metadata }),
        }).catch(() => {});
      }
    }
  },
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
});
