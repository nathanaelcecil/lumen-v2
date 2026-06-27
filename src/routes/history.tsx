import * as React from "react";
import { createFileRoute, useNavigate, Link } from "@tanstack/react-router";
import { motion } from "framer-motion";
import { History, BookOpen, FileText, Video, ArrowRight, Plus } from "lucide-react";
import { SiteNav } from "@/components/shared/site-nav";
import { onAuthChange, type User } from "@/lib/auth";

const BASE = (import.meta as any).env?.VITE_API_URL ?? "http://localhost:8000";

export const Route = createFileRoute("/history")({
  head: () => ({ meta: [{ title: "My Workspaces — Lumen" }] }),
  component: HistoryPage,
});

interface WorkspaceMeta {
  id: string;
  createdAt: string;
  title: string;
  thumbnail: string;
  source: string;
  status: string;
}

function sourceIcon(source: string) {
  if (!source) return <Video className="h-4 w-4" />;
  if (source.includes("youtube") || source.includes("youtu.be")) return <BookOpen className="h-4 w-4" />;
  if (source.endsWith(".pdf")) return <FileText className="h-4 w-4" />;
  return <Video className="h-4 w-4" />;
}

function timeAgo(dateStr: string) {
  const diff = Date.now() - new Date(dateStr).getTime();
  const mins = Math.floor(diff / 60000);
  if (mins < 60) return `${mins}m ago`;
  const hrs = Math.floor(mins / 60);
  if (hrs < 24) return `${hrs}h ago`;
  return `${Math.floor(hrs / 24)}d ago`;
}

function HistoryPage() {
  const navigate = useNavigate();
  const [user, setUser] = React.useState<User | null>(null);
  const [workspaces, setWorkspaces] = React.useState<WorkspaceMeta[]>([]);
  const [loading, setLoading] = React.useState(true);

  React.useEffect(() => {
    const unsub = onAuthChange((u) => {
      setUser(u);
      if (!u) navigate({ to: "/" });
    });
    return unsub;
  }, []);

  React.useEffect(() => {
    if (!user) return;
    async function load() {
      try {
        const res = await fetch(`${BASE}/api/workspaces`, {
          headers: { "x-user-id": user!.id },
        });
        const data = await res.json();
        setWorkspaces(data.filter((w: any) => w.status === "done"));
      } catch (err) {
        console.error(err);
      } finally {
        setLoading(false);
      }
    }
    load();
  }, [user]);

  async function openWorkspace(ws: WorkspaceMeta) {
    try {
      const res = await fetch(`${BASE}/api/workspaces/${ws.id}`);
      const data = await res.json();
      localStorage.setItem("lumen.workspace.v1", JSON.stringify(data));
      window.dispatchEvent(new Event("storage"));
      navigate({ to: "/dashboard" });
    } catch (err) {
      console.error(err);
    }
  }

  return (
    <div className="min-h-screen bg-canvas">
      <SiteNav />
      <main className="container py-10 max-w-4xl">
        <div className="flex items-center justify-between mb-8">
          <div className="flex items-center gap-3">
            <div className="flex h-10 w-10 items-center justify-center rounded-xl border border-line bg-surface">
              <History className="h-5 w-5 text-marker" />
            </div>
            <div>
              <h1 className="font-display text-xl font-semibold">My Workspaces</h1>
              <p className="text-[13px] text-ink-muted">{workspaces.length} saved workspace{workspaces.length !== 1 ? "s" : ""}</p>
            </div>
          </div>
          <Link
            to="/upload"
            className="flex items-center gap-2 rounded-lg bg-marker px-4 py-2 text-[13px] font-semibold text-marker-foreground hover:opacity-90 transition-opacity"
          >
            <Plus className="h-3.5 w-3.5" />
            New workspace
          </Link>
        </div>

        {loading ? (
          <div className="grid gap-3 sm:grid-cols-2">
            {[...Array(4)].map((_, i) => (
              <div key={i} className="h-24 rounded-xl border border-line bg-surface animate-pulse" />
            ))}
          </div>
        ) : workspaces.length === 0 ? (
          <div className="flex flex-col items-center justify-center py-20 text-center gap-4">
            <div className="flex h-14 w-14 items-center justify-center rounded-2xl border border-line bg-surface">
              <BookOpen className="h-6 w-6 text-ink-faint" />
            </div>
            <div>
              <p className="font-medium">No workspaces yet</p>
              <p className="text-[13px] text-ink-muted mt-1">Process a YouTube video or PDF to get started</p>
            </div>
            <Link
              to="/upload"
              className="flex items-center gap-2 rounded-lg bg-marker px-4 py-2 text-[13px] font-semibold text-marker-foreground hover:opacity-90 transition-opacity"
            >
              Get started
            </Link>
          </div>
        ) : (
          <div className="grid gap-3 sm:grid-cols-2">
            {workspaces.map((ws, i) => (
              <motion.button
                key={ws.id}
                initial={{ opacity: 0, y: 8 }}
                animate={{ opacity: 1, y: 0 }}
                transition={{ delay: i * 0.05 }}
                onClick={() => openWorkspace(ws)}
                className="flex items-center gap-3 rounded-xl border border-line bg-surface p-4 text-left hover:border-marker/30 hover:bg-marker/5 transition-all group"
              >
                {ws.thumbnail ? (
                  <img src={ws.thumbnail} alt="" className="h-14 w-20 rounded-lg object-cover shrink-0" />
                ) : (
                  <div className="flex h-14 w-20 shrink-0 items-center justify-center rounded-lg border border-line bg-canvas text-ink-faint">
                    {sourceIcon(ws.source)}
                  </div>
                )}
                <div className="flex-1 min-w-0">
                  <p className="font-medium text-[13px] truncate">{ws.title || "Untitled workspace"}</p>
                  <p className="text-[11px] text-ink-faint mt-0.5 truncate">{ws.source}</p>
                  <p className="text-[11px] text-ink-faint mt-0.5">{timeAgo(ws.createdAt)}</p>
                </div>
                <ArrowRight className="h-4 w-4 text-ink-faint group-hover:text-marker transition-colors shrink-0" />
              </motion.button>
            ))}
          </div>
        )}
      </main>
    </div>
  );
}
