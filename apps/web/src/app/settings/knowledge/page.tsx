"use client";

import { useConfirm } from "../../../components/ui/ConfirmDialog";
import { SettingsPage } from "../../../components/settings/SettingsPage";

import { Field, Input } from "../../../components/ui/Field";
import React, { useState, useEffect } from "react";
import { KnowledgeBaseConfig } from "../../../types/mission";
import {
  Database,
  Search,
  UploadCloud,
  CheckCircle2,
  AlertCircle,
  Trash2,
  Pencil,
} from "lucide-react";
import { ResourceBrowser } from "../../../components/settings/resources/ResourceBrowser";
import { Badge } from "../../../components/ui/Badge";
import { KnowledgeIngestDialog } from "../../../components/settings/KnowledgeIngestDialog";
import { OwnerBadge, OwnerSelect, useMoveConfirmation } from "../../../components/settings/Owner";
import { useOwnedSections } from "../../../lib/useOwnedSections";
import { canManageOwner, ownerFields, ownerKey, ownerLabel, type OwnerKey } from "../../../lib/ownership";
import { getJson, useLoad } from "../../../lib/useLoad";
import { isComposing } from "../../../lib/composing";

interface ChunkResult {
  id: string;
  score: number;
  title: string;
  content: string;
}

const listKnowledgeBases = () => getJson<KnowledgeBaseConfig[]>("/v1/knowledge/bases");
const NONE: KnowledgeBaseConfig[] = [];

export default function KnowledgeSettingsPage() {
  const [confirm, confirmDialog] = useConfirm();
  const [confirmMove, moveDialog] = useMoveConfirmation();

  const { data, error: loadError, reload: fetchKnowledgeBases, setData: setKnowledgeBases } = useLoad(listKnowledgeBases);
  const knowledgeBases = data ?? NONE;
  const [selectedKbId, setSelectedKbId] = useState<string>("");
  const [searchQuery, setSearchQuery] = useState("");
  const [searchResults, setSearchResults] = useState<ChunkResult[]>([]);
  const [isSearching, setIsSearching] = useState(false);

  // Modal states
  const [showCreateModal, setShowCreateModal] = useState(false);
  const [createOwner, setCreateOwner] = useState<OwnerKey>("me");
  const [newKbName, setNewKbName] = useState("");
  const [newKbDesc, setNewKbDesc] = useState("");
  // The collection the modal edits (its name, description and owner); null when it creates one.
  const [editingKb, setEditingKb] = useState<KnowledgeBaseConfig | null>(null);

  const [showIngestModal, setShowIngestModal] = useState(false);

  const [successBanner, setSuccessBanner] = useState<string | null>(null);
  const [errorBanner, setErrorBanner] = useState<string | null>(null);

  useEffect(() => {
    if (data?.length && !selectedKbId) setSelectedKbId(data[0].id);
  }, [data, selectedKbId]);

  const sections = useOwnedSections(knowledgeBases);
  const { access, teams } = sections;
  const createLabel = createOwner === "org" ? "Organization" : createOwner === "me" ? "Personal" : `Team ${ownerLabel(createOwner, teams)}`;

  const handleOpenCreateModal = (owner: OwnerKey) => {
    setEditingKb(null);
    setCreateOwner(owner);
    setNewKbName("");
    setNewKbDesc("");
    setShowCreateModal(true);
  };

  const handleOpenEditModal = (kb: KnowledgeBaseConfig, e: React.MouseEvent) => {
    e.stopPropagation();
    setEditingKb(kb);
    setCreateOwner(ownerKey(kb));
    setNewKbName(kb.name);
    setNewKbDesc(kb.description ?? "");
    setShowCreateModal(true);
  };

  const handleUpdateKb = async (kb: KnowledgeBaseConfig) => {
    if (!(await confirmMove(newKbName.trim(), ownerKey(kb), createOwner, { kind: "knowledge_base", id: kb.id }))) return;
    setErrorBanner(null);
    const res = await fetch(`/v1/knowledge/bases/${encodeURIComponent(kb.id)}`, {
      method: "PATCH",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ name: newKbName.trim(), description: newKbDesc.trim(), ...ownerFields(createOwner) }),
    });
    if (!res.ok) {
      const err = await res.json().catch(() => ({}));
      setErrorBanner(typeof err.detail === "string" ? err.detail : "Failed to update knowledge base");
      return;
    }
    const updated: KnowledgeBaseConfig = await res.json();
    setKnowledgeBases((prev) => prev.map((k) => (k.id === updated.id ? updated : k)));
    setShowCreateModal(false);
    setEditingKb(null);
    setSuccessBanner(`Updated knowledge base '${updated.name}'`);
    setTimeout(() => setSuccessBanner(null), 3500);
  };

  const handleCreateKb = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!newKbName.trim()) return;
    if (editingKb) {
      await handleUpdateKb(editingKb);
      return;
    }
    setErrorBanner(null);
    try {
      const res = await fetch("/v1/knowledge/bases", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          name: newKbName.trim(),
          description: newKbDesc.trim() || undefined,
          ...ownerFields(createOwner),
          embedding_model: "text-embedding-3-small",
          hybrid_search: true,
        }),
      });
      if (!res.ok) {
        const err = await res.json().catch(() => ({}));
        throw new Error(err.detail || "Failed to create knowledge base");
      }
      const created = await res.json();
      setKnowledgeBases((prev) => [...prev, created]);
      setSelectedKbId(created.id);
      setShowCreateModal(false);
      setSuccessBanner(`Created vector knowledge base '${created.name}' (${createLabel.toLowerCase()})`);
      setTimeout(() => setSuccessBanner(null), 3500);
    } catch (err: unknown) {
      const msg = err instanceof Error ? err.message : "Error creating knowledge base";
      setErrorBanner(msg);
      setTimeout(() => setErrorBanner(null), 6000);
    }
  };

  const handleDeleteKb = async (id: string, name: string, e: React.MouseEvent) => {
    e.stopPropagation();
    if (!(await confirm({ title: `Delete the knowledge base “${name}”?`, message: "Its documents and their index are deleted. This cannot be undone.", confirmLabel: "Delete", tone: "danger" }))) {
      return;
    }
    try {
      const res = await fetch(`/v1/knowledge/bases/${id}`, { method: "DELETE" });
      if (res.ok) {
        setKnowledgeBases((prev) => prev.filter((k) => k.id !== id));
        if (selectedKbId === id) {
          const remaining = knowledgeBases.filter((k) => k.id !== id);
          setSelectedKbId(remaining[0]?.id || "");
        }
        setSuccessBanner("Knowledge base removed");
        setTimeout(() => setSuccessBanner(null), 3000);
      } else {
        const err = await res.json().catch(() => ({}));
        setErrorBanner(err.detail || "Failed to delete knowledge base");
      }
    } catch {
      setErrorBanner("Failed to delete knowledge base");
    }
  };

  const handleQuery = async () => {
    if (!searchQuery.trim() || !selectedKbId) return;
    setIsSearching(true);
    setErrorBanner(null);
    try {
      const res = await fetch(`/v1/knowledge/bases/${selectedKbId}/query`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ query: searchQuery.trim(), limit: 4 }),
      });
      if (res.ok) {
        const data = await res.json();
        setSearchResults(data.results || []);
      } else {
        const err = await res.json().catch(() => ({}));
        throw new Error(err.detail || "Search query failed");
      }
    } catch (err: unknown) {
      const msg = err instanceof Error ? err.message : "Vector query failed";
      setErrorBanner(msg);
    } finally {
      setIsSearching(false);
    }
  };

  const currentKb = knowledgeBases.find((k) => k.id === selectedKbId);

  return (
    <SettingsPage
      section="Build"
      wide
      title="Knowledge bases"
      icon={<Database className="h-5 w-5" aria-hidden="true" />}
      description="Personal and organization vector collections, document ingestion, and hybrid dense-sparse retrieval."
    >
      {confirmDialog}
      {moveDialog}
      {errorBanner && (
        <div className="flex items-center gap-2 p-3.5 rounded-xl bg-rose-950/60 border border-rose-800/60 text-rose-400 text-xs">
          <AlertCircle className="w-4 h-4 shrink-0" />
          <span>{errorBanner}</span>
        </div>
      )}

      {successBanner && (
        <div role="status" data-testid="knowledge-added" className="flex items-center gap-2 p-3.5 rounded-xl border border-emerald-600/50 bg-emerald-50 text-emerald-800 dark:border-emerald-800/60 dark:bg-emerald-950/60 dark:text-emerald-400 text-xs">
          <CheckCircle2 className="w-4 h-4 shrink-0" aria-hidden="true" />
          <span className="min-w-0 break-words">{successBanner}</span>
        </div>
      )}

      <ResourceBrowser<KnowledgeBaseConfig>
        status={data !== null ? undefined : loadError ? "failed" : "loading"}
        onRetry={() => void fetchKnowledgeBases()}
        noun={{ one: "knowledge base", many: "knowledge bases" }}
        items={knowledgeBases}
        idOf={(kb) => kb.id}
        rowOf={(kb) => ({
          title: kb.name,
          subtitle: kb.description,
          badges: (
            <Badge tone="neutral" shape="tag" title={`${kb.documents_count ?? 0} documents`}>
              {kb.documents_count ?? 0} docs
            </Badge>
          ),
        })}
        selectedId={selectedKbId || null}
        onSelect={(kb) => {
          setSelectedKbId(kb.id);
          setSearchResults([]);
        }}
        testIdPrefix="kb"
        create={{
          label: "New collection",
          onClick: () => handleOpenCreateModal(sections.startOwner ?? "me"),
          disabled: sections.creatable.length === 0,
        }}
        detail={
          <div className="space-y-4">
          {currentKb ? (
            <div className="space-y-4">
              <div className="flex items-center justify-between border-b border-border/60 pb-3">
                <div>
                  <div className="flex items-center gap-2">
                    <h2 className="text-sm font-semibold text-foreground">
                      {currentKb.name}
                    </h2>
                    <OwnerBadge owned={currentKb} />
                  </div>
                  <p className="text-xs text-muted-foreground mt-0.5">
                    {currentKb.description || "Vector knowledge repository for RAG context injection."}
                  </p>
                </div>

                {/* Adding documents changes the collection: those who manage its owner do it. */}
                {canManageOwner(access, teams, ownerKey(currentKb)) && (
                <span className="flex shrink-0 items-center gap-1">
                <button
                  type="button"
                  onClick={(e) => handleOpenEditModal(currentKb, e)}
                  data-testid={`kb-edit-${currentKb.id}`}
                  aria-label={`Edit ${currentKb.name}`}
                  className="p-1.5 rounded-lg hover:bg-surface-elevated text-neutral-500 hover:text-brand transition-colors"
                >
                  <Pencil className="w-3.5 h-3.5" aria-hidden="true" />
                </button>
                <button
                  type="button"
                  onClick={(e) => handleDeleteKb(currentKb.id, currentKb.name, e)}
                  aria-label={`Delete ${currentKb.name}`}
                  className="p-1.5 rounded-lg hover:bg-rose-950/40 text-neutral-500 hover:text-rose-400 transition-colors"
                >
                  <Trash2 className="w-3.5 h-3.5" aria-hidden="true" />
                </button>
                <button
                  type="button"
                  onClick={() => setShowIngestModal(true)}
                  className="flex items-center gap-1.5 px-3 py-1.5 rounded-lg border border-cyan/40 bg-cyan/10 hover:bg-cyan/20 text-cyan text-xs font-semibold transition-all cursor-pointer"
                >
                  <UploadCloud className="w-3.5 h-3.5" />
                  <span>Ingest document</span>
                </button>
                </span>
                )}
              </div>

              {/* Live Search & Hybrid Test */}
              <div className="space-y-3">
                <div className="text-[11px] text-muted-foreground font-semibold">
                  Test Retrieval & Similarity Search:
                </div>
                <div className="flex gap-2">
                  <div className="relative flex-1">
                    <Search className="w-3.5 h-3.5 absolute left-3 top-2.5 text-neutral-500" />
                    <input
                      type="text"
                      placeholder="Enter query to test cosine similarity search..."
                      value={searchQuery}
                      onChange={(e) => setSearchQuery(e.target.value)}
                      onKeyDown={(e) => e.key === "Enter" && !isComposing(e) && handleQuery()}
                      className="w-full pl-9 pr-3 py-1.5 rounded-lg border border-border bg-void text-xs text-foreground focus:outline-none focus:border-cyan"
                    />
                  </div>
                  <button
                    type="button"
                    onClick={handleQuery}
                    disabled={isSearching || !searchQuery.trim()}
                    className="px-3 py-1.5 rounded-lg border border-border bg-surface-elevated hover:bg-surface-elevated/80 text-xs text-neutral-300 transition-all cursor-pointer disabled:opacity-50"
                  >
                    {isSearching ? "SEARCHING..." : "SEARCH"}
                  </button>
                </div>

                {searchResults.length > 0 && (
                  <div className="space-y-2 pt-2">
                    <div className="text-[11px] text-muted-foreground font-semibold">
                      Matching Vector Chunks ({searchResults.length}):
                    </div>
                    {searchResults.map((res) => (
                      <div
                        key={res.id}
                        className="p-3 rounded-lg border border-border/80 bg-surface text-xs space-y-1"
                      >
                        <div className="flex items-center justify-between">
                          <span className="font-semibold text-brand">{res.title}</span>
                          <span className="text-[11px] text-cyan">
                            Score: {(res.score * 100).toFixed(1)}%
                          </span>
                        </div>
                        <p className="text-[12px] text-neutral-300 whitespace-pre-wrap leading-relaxed">
                          {res.content}
                        </p>
                      </div>
                    ))}
                  </div>
                )}
              </div>
            </div>
          ) : (
            <div className="p-8 rounded-lg border border-dashed border-border text-center text-xs text-muted-foreground">
              Select or create a knowledge collection to view details and ingest documents.
            </div>
          )}
          </div>
        }
      />

      {/* Modal: Create Collection */}
      {showCreateModal && (
        <div className="fixed inset-0 bg-black/60 backdrop-blur-sm z-50 flex items-center justify-center p-4">
          <div className="w-full max-w-md p-5 rounded-lg border border-border bg-surface space-y-4 shadow-2xl">
            <div className="flex items-center justify-between border-b border-border/60 pb-2">
              <span className="text-xs font-bold text-cyan">
                {editingKb ? `Edit ${editingKb.name}` : `Create ${createLabel} Knowledge Base`}
              </span>
              <button
                type="button"
                onClick={() => setShowCreateModal(false)}
                className="text-neutral-400 hover:text-white text-xs cursor-pointer"
              >
                ✕
              </button>
            </div>

            <form onSubmit={handleCreateKb} className="space-y-3">
              <OwnerSelect testId="knowledge-owner" value={createOwner} options={sections.creatable} onChange={setCreateOwner} />
              {editingKb && (
                <p className="text-[12px] text-neutral-600 dark:text-neutral-400">
                  Another owner moves the collection with its documents.
                </p>
              )}
              <Field label="Collection Name *">
                {(control) => (
                  <Input {...control}
                    placeholder="e.g. Architecture RFCs"
                    value={newKbName}
                    onChange={(e) => setNewKbName(e.target.value)}
                    required
                  />
                )}
              </Field>

              <Field label="Description">
                {(control) => (
                  <Input {...control}
                    placeholder="Summary of indexed documents"
                    value={newKbDesc}
                    onChange={(e) => setNewKbDesc(e.target.value)}
                  />
                )}
              </Field>

              <div className="flex justify-end gap-2 pt-2 border-t border-border/60">
                <button
                  type="button"
                  onClick={() => setShowCreateModal(false)}
                  className="px-3 py-1.5 rounded-lg border border-border text-xs text-neutral-400 hover:text-white cursor-pointer"
                >
                  CANCEL
                </button>
                <button
                  type="submit"
                  data-testid="kb-submit"
                  className="px-4 py-1.5 rounded-lg border border-cyan/40 bg-cyan text-slate-950 hover:bg-cyan/90 text-xs font-semibold transition-all cursor-pointer"
                >
                  {editingKb ? "SAVE COLLECTION" : "CREATE COLLECTION"}
                </button>
              </div>
            </form>
          </div>
        </div>
      )}

      {showIngestModal && currentKb && (
        <KnowledgeIngestDialog
          kbId={currentKb.id}
          kbName={currentKb.name}
          onClose={() => setShowIngestModal(false)}
          onIngested={(title, chunks, notices) => {
            setKnowledgeBases((prev) =>
              prev.map((k) => (k.id === currentKb.id ? { ...k, documents_count: (k.documents_count || 0) + 1 } : k)),
            );
            setShowIngestModal(false);
            const added = `Added '${title}' as ${chunks} chunk${chunks === 1 ? "" : "s"}`;
            setSuccessBanner([added, ...notices].join(". "));
            // What was left out stays until the person leaves: it is not only a confirmation.
            if (!notices.length) setTimeout(() => setSuccessBanner(null), 3500);
          }}
        />
      )}
    </SettingsPage>
  );
}
