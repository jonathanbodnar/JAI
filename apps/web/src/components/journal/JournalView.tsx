"use client";
import { useCallback, useEffect, useRef, useState } from "react";
import useSWR, { useSWRConfig } from "swr";
import { api } from "@/lib/api";
import { useRealtimeRevalidate } from "@/lib/realtime";
import { cn } from "@/lib/cn";
import {
  BookOpen,
  Plus,
  Trash2,
  Loader2,
  Check,
  Brain,
  AlertCircle,
  PenLine,
} from "lucide-react";

type EntrySummary = {
  id: string;
  title?: string | null;
  snippet?: string | null;
  tags?: string[];
  mood?: string | null;
  word_count?: number;
  index_status?: "idle" | "indexing" | "indexed" | "failed";
  indexed_at?: string | null;
  updated_at: string;
};

type EntryFull = EntrySummary & { body?: string | null };

type SaveState = "idle" | "saving" | "saved";

export function JournalView() {
  const { mutate } = useSWRConfig();
  const { data: entries, isLoading } = useSWR<EntrySummary[]>("/journal", (k: string) => api(k));
  useRealtimeRevalidate("journal_entries", "/journal");

  const [selectedId, setSelectedId] = useState<string | null>(null);

  // Auto-select the newest entry on first load (desktop only feel).
  useEffect(() => {
    if (!selectedId && entries && entries.length > 0) {
      setSelectedId(entries[0].id);
    }
  }, [entries, selectedId]);

  const refreshList = useCallback(() => mutate("/journal"), [mutate]);

  const createEntry = useCallback(async () => {
    const created = await api<EntryFull>("/journal", {
      method: "POST",
      body: JSON.stringify({ title: "", body: "" }),
    });
    await refreshList();
    setSelectedId(created.id);
  }, [refreshList]);

  return (
    <div className="flex h-full bg-[#131314] text-[#ececef] select-none">
      {/* Entry list */}
      <aside
        className={cn(
          "flex flex-col border-r border-[#2d2f31] bg-[#171819] shrink-0 w-full md:w-[300px]",
          selectedId ? "hidden md:flex" : "flex",
        )}
      >
        <header className="header-safe-pt px-4 pb-3 flex items-center justify-between gap-2 border-b border-[#2d2f31]">
          <div className="flex items-center gap-2.5">
            <div className="flex items-center justify-center w-8 h-8 rounded-xl bg-gradient-to-tr from-[#6366f1] to-[#8b5cf6] shadow-[0_0_15px_rgba(99,102,241,0.3)]">
              <BookOpen size={17} className="text-white" />
            </div>
            <h1 className="text-base font-bold tracking-tight text-white">Journal</h1>
          </div>
          <button
            onClick={() => void createEntry()}
            className="h-9 w-9 rounded-full flex items-center justify-center bg-[#2d2f31] hover:bg-[#3c3d3f] text-[#e3e3e3] transition-colors"
            title="New entry"
            aria-label="New entry"
          >
            <Plus size={17} />
          </button>
        </header>

        <div className="flex-1 overflow-y-auto py-2">
          {isLoading && (
            <div className="flex justify-center py-10">
              <Loader2 size={20} className="animate-spin text-[#8e918f]" />
            </div>
          )}

          {!isLoading && (entries || []).length === 0 && (
            <div className="flex flex-col items-center gap-3 px-6 py-14 text-center">
              <PenLine size={30} className="text-[#3c3d3f]" />
              <p className="text-sm font-semibold text-zinc-300">Start journaling</p>
              <p className="text-xs text-[#8e918f] leading-normal">
                Long-form reflection that quietly teaches JAI your beliefs, goals, and how you think.
              </p>
              <button
                onClick={() => void createEntry()}
                className="mt-1 text-xs font-semibold px-3.5 py-2 rounded-lg bg-[var(--accent)]/10 hover:bg-[var(--accent)]/20 text-[var(--accent)] transition-all"
              >
                New entry
              </button>
            </div>
          )}

          <ul className="space-y-0.5 px-2">
            {(entries || []).map((e) => (
              <li key={e.id}>
                <button
                  onClick={() => setSelectedId(e.id)}
                  className={cn(
                    "w-full text-left rounded-xl px-3 py-2.5 transition-colors group",
                    selectedId === e.id ? "bg-[#2d2f31]" : "hover:bg-[#1e1f20]",
                  )}
                >
                  <div className="flex items-center gap-2">
                    <span className="flex-1 truncate text-[13.5px] font-semibold text-zinc-200">
                      {e.title?.trim() || "Untitled entry"}
                    </span>
                    <StatusDot status={e.index_status} />
                  </div>
                  <p className="mt-0.5 truncate text-[12px] text-[#8e918f]">
                    {e.snippet?.trim() || "Empty"}
                  </p>
                  <p className="mt-1 text-[10.5px] uppercase tracking-wide text-[#5f6163]">
                    {relTime(e.updated_at)}
                    {e.word_count ? ` · ${e.word_count} words` : ""}
                  </p>
                </button>
              </li>
            ))}
          </ul>
        </div>
      </aside>

      {/* Editor */}
      <section className={cn("flex-1 min-w-0", selectedId ? "flex" : "hidden md:flex")}>
        {selectedId ? (
          <Editor
            key={selectedId}
            entryId={selectedId}
            onDeleted={() => {
              setSelectedId(null);
              void refreshList();
            }}
            onBack={() => setSelectedId(null)}
            onMetaChange={refreshList}
          />
        ) : (
          <div className="flex flex-1 flex-col items-center justify-center gap-3 text-center text-[#8e918f]">
            <BookOpen size={34} className="text-[#3c3d3f]" />
            <p className="text-sm font-medium text-zinc-400">Select an entry or start a new one</p>
          </div>
        )}
      </section>
    </div>
  );
}

function StatusDot({ status }: { status?: string }) {
  if (status === "indexed")
    return <span title="Synced to memory" className="h-1.5 w-1.5 rounded-full bg-emerald-400 shrink-0" />;
  if (status === "indexing")
    return <Loader2 size={11} className="animate-spin text-[var(--accent)] shrink-0" />;
  if (status === "failed")
    return <span title="Sync failed" className="h-1.5 w-1.5 rounded-full bg-red-400 shrink-0" />;
  return <span title="Unsynced edits" className="h-1.5 w-1.5 rounded-full bg-[#5f6163] shrink-0" />;
}

function Editor({
  entryId,
  onDeleted,
  onBack,
  onMetaChange,
}: {
  entryId: string;
  onDeleted: () => void;
  onBack: () => void;
  onMetaChange: () => void;
}) {
  const { data: entry } = useSWR<EntryFull>(`/journal/${entryId}`, (k: string) => api(k));
  const [title, setTitle] = useState("");
  const [body, setBody] = useState("");
  const [save, setSave] = useState<SaveState>("idle");
  const [sync, setSync] = useState<string>("idle");
  const [hydrated, setHydrated] = useState(false);

  const saveTimer = useRef<ReturnType<typeof setTimeout> | null>(null);
  const syncTimer = useRef<ReturnType<typeof setTimeout> | null>(null);
  const bodyRef = useRef<HTMLTextAreaElement>(null);

  // Hydrate local state once when the entry loads.
  useEffect(() => {
    if (entry && !hydrated) {
      setTitle(entry.title || "");
      setBody(entry.body || "");
      setSync(entry.index_status || "idle");
      setHydrated(true);
    }
  }, [entry, hydrated]);

  // Reflect server-driven sync status (realtime) when we're not mid-edit.
  useEffect(() => {
    if (entry?.index_status && save === "idle") {
      setSync(entry.index_status);
    }
  }, [entry?.index_status, save]);

  const autosize = useCallback(() => {
    const el = bodyRef.current;
    if (el) {
      el.style.height = "auto";
      el.style.height = `${el.scrollHeight}px`;
    }
  }, []);

  useEffect(() => {
    autosize();
  }, [body, autosize, hydrated]);

  const triggerSync = useCallback(async () => {
    try {
      setSync("indexing");
      await api(`/journal/${entryId}/sync`, { method: "POST" });
      onMetaChange();
    } catch {
      setSync("failed");
    }
  }, [entryId, onMetaChange]);

  const persist = useCallback(
    (nextTitle: string, nextBody: string) => {
      if (saveTimer.current) clearTimeout(saveTimer.current);
      if (syncTimer.current) clearTimeout(syncTimer.current);
      setSave("saving");
      saveTimer.current = setTimeout(async () => {
        try {
          await api(`/journal/${entryId}`, {
            method: "PATCH",
            body: JSON.stringify({ title: nextTitle, body: nextBody }),
          });
          setSave("saved");
          onMetaChange();
          setTimeout(() => setSave("idle"), 1500);
          // Once writing settles, push the entry into memory/graph.
          syncTimer.current = setTimeout(() => void triggerSync(), 2500);
        } catch {
          setSave("idle");
        }
      }, 800);
    },
    [entryId, onMetaChange, triggerSync],
  );

  const onTitle = (v: string) => {
    setTitle(v);
    persist(v, body);
  };
  const onBody = (v: string) => {
    setBody(v);
    persist(title, v);
  };

  useEffect(() => {
    return () => {
      if (saveTimer.current) clearTimeout(saveTimer.current);
      if (syncTimer.current) clearTimeout(syncTimer.current);
    };
  }, []);

  const remove = async () => {
    if (!confirm("Delete this journal entry? This also removes it from JAI's memory.")) return;
    await api(`/journal/${entryId}`, { method: "DELETE" });
    onDeleted();
  };

  return (
    <div className="flex flex-col h-full w-full">
      {/* Toolbar */}
      <header className="header-safe-pt px-4 md:px-6 pb-3 flex items-center gap-3 border-b border-[#2d2f31] bg-[#131314]/80 backdrop-blur-xl">
        <button
          onClick={onBack}
          className="md:hidden text-[13px] text-[#8e918f] hover:text-white transition-colors"
        >
          ‹ Entries
        </button>
        <div className="flex-1" />
        <SyncBadge save={save} sync={sync} onSyncNow={() => void triggerSync()} />
        <button
          onClick={() => void remove()}
          className="p-2 rounded-lg text-[#8e918f] hover:text-red-400 hover:bg-red-500/10 transition-colors"
          title="Delete entry"
          aria-label="Delete entry"
        >
          <Trash2 size={16} />
        </button>
      </header>

      {/* Doc canvas */}
      <div className="flex-1 overflow-y-auto">
        <div className="mx-auto max-w-3xl px-6 md:px-10 py-8 md:py-12 pb-32">
          <input
            value={title}
            onChange={(e) => onTitle(e.target.value)}
            placeholder="Untitled entry"
            className="w-full bg-transparent outline-none text-[30px] md:text-[34px] font-bold tracking-tight text-white placeholder-[#3c3d3f] leading-tight"
          />
          <div className="mt-1.5 mb-6 text-[12px] text-[#5f6163]">
            {entry ? `Last edited ${relTime(entry.updated_at)}` : ""}
          </div>
          <textarea
            ref={bodyRef}
            value={body}
            onChange={(e) => onBody(e.target.value)}
            onInput={autosize}
            placeholder="Write freely. Whatever you put here — beliefs, goals, what you're working through — becomes part of how JAI understands you."
            className="w-full bg-transparent outline-none resize-none text-[16.5px] leading-[1.85] text-[#dadce0] placeholder-[#5f6163] font-normal min-h-[50vh] selection:bg-[var(--accent)]/30"
          />
        </div>
      </div>
    </div>
  );
}

function SyncBadge({
  save,
  sync,
  onSyncNow,
}: {
  save: SaveState;
  sync: string;
  onSyncNow: () => void;
}) {
  if (save === "saving") {
    return (
      <span className="flex items-center gap-1.5 text-[12px] text-[#8e918f]">
        <Loader2 size={12} className="animate-spin" /> Saving…
      </span>
    );
  }
  if (sync === "indexing") {
    return (
      <span className="flex items-center gap-1.5 text-[12px] text-[var(--accent)]">
        <Brain size={12} className="animate-pulse" /> Learning…
      </span>
    );
  }
  if (sync === "indexed") {
    return (
      <span className="flex items-center gap-1.5 text-[12px] text-emerald-400/90">
        <Check size={12} /> In memory
      </span>
    );
  }
  if (sync === "failed") {
    return (
      <button
        onClick={onSyncNow}
        className="flex items-center gap-1.5 text-[12px] text-red-400 hover:text-red-300"
        title="Retry sync"
      >
        <AlertCircle size={12} /> Sync failed · retry
      </button>
    );
  }
  return (
    <button
      onClick={onSyncNow}
      className="flex items-center gap-1.5 text-[12px] text-[#8e918f] hover:text-white transition-colors"
      title="Sync to memory now"
    >
      <Brain size={12} /> Sync to memory
    </button>
  );
}

function relTime(iso?: string | null): string {
  if (!iso) return "";
  const then = new Date(iso).getTime();
  if (Number.isNaN(then)) return "";
  const diff = Date.now() - then;
  const m = Math.floor(diff / 60000);
  if (m < 1) return "just now";
  if (m < 60) return `${m}m ago`;
  const h = Math.floor(m / 60);
  if (h < 24) return `${h}h ago`;
  const d = Math.floor(h / 24);
  if (d < 7) return `${d}d ago`;
  return new Date(iso).toLocaleDateString(undefined, { month: "short", day: "numeric" });
}
