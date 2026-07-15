import { supabase } from "./supabase";

const BASE = (import.meta as any).env?.VITE_API_URL ?? "http://localhost:8000";

export interface ProcessingStatus {
  workspaceId: string;
  status: "processing" | "done" | "error";
  stage: "uploading" | "transcribing" | "analyzing" | "structuring" | "done";
  error?: string;
}

async function getUserId(): Promise<string | null> {
  const { data } = await supabase.auth.getUser();
  return data.user?.id ?? null;
}

async function authHeaders(): Promise<Record<string, string>> {
  const uid = await getUserId();
  return uid ? { "x-user-id": uid } : {};
}

export async function uploadVideo(file: File): Promise<string> {
  const form = new FormData();
  form.append("file", file);
  const headers = await authHeaders();
  const res = await fetch(`${BASE}/api/workspaces/upload`, {
    method: "POST",
    headers,
    body: form,
  });
  if (!res.ok) throw new Error(`Upload failed: ${res.status} ${await res.text()}`);
  return (await res.json()).workspaceId as string;
}

export async function submitUrl(url: string): Promise<string> {
  const headers = await authHeaders();
  const res = await fetch(`${BASE}/api/workspaces/url`, {
    method: "POST",
    headers: { "Content-Type": "application/json", ...headers },
    body: JSON.stringify({ url }),
  });
  if (!res.ok) throw new Error(`URL submit failed: ${res.status} ${await res.text()}`);
  return (await res.json()).workspaceId as string;
}

export async function getStatus(wsId: string): Promise<ProcessingStatus> {
  const res = await fetch(`${BASE}/api/workspaces/${wsId}/status`);
  if (!res.ok) throw new Error(`Status check failed: ${res.status}`);
  return res.json();
}

export async function getWorkspace(wsId: string): Promise<import("./types").VideoWorkspace> {
  const res = await fetch(`${BASE}/api/workspaces/${wsId}`);
  if (!res.ok) throw new Error(`Workspace fetch failed: ${res.status} ${await res.text()}`);
  return res.json();
}

export async function getDueCards(limit = 30): Promise<{ total_due: number; total_new: number; cards: import("./types").DueCard[] }> {
  const headers = await authHeaders();
  const res = await fetch(`${BASE}/api/review/due?limit=${limit}`, { headers });
  if (!res.ok) throw new Error(`Fetching due cards failed: ${res.status}`);
  return res.json();
}

export async function getReviewStats(): Promise<import("./types").ReviewStats> {
  const headers = await authHeaders();
  const res = await fetch(`${BASE}/api/review/stats`, { headers });
  if (!res.ok) throw new Error(`Fetching review stats failed: ${res.status}`);
  return res.json();
}

export async function submitCardReview(
  workspaceId: string,
  cardId: string,
  rating: import("./types").ReviewRating,
): Promise<{ nextReviewAt: string; intervalDays: number; easeFactor: number }> {
  const headers = await authHeaders();
  const res = await fetch(`${BASE}/api/review/${workspaceId}/${cardId}`, {
    method: "POST",
    headers: { "Content-Type": "application/json", ...headers },
    body: JSON.stringify({ rating }),
  });
  if (!res.ok) throw new Error(`Submitting review failed: ${res.status}`);
  return res.json();
}

export async function pollUntilDone(
  wsId: string,
  onStage: (stage: ProcessingStatus["stage"]) => void,
  intervalMs = 2500,
): Promise<import("./types").VideoWorkspace> {
  return new Promise((resolve, reject) => {
    const iv = setInterval(async () => {
      try {
        const status = await getStatus(wsId);
        onStage(status.stage);
        if (status.status === "done") {
          clearInterval(iv);
          resolve(await getWorkspace(wsId));
        } else if (status.status === "error") {
          clearInterval(iv);
          reject(new Error(status.error ?? "Processing failed"));
        }
      } catch (err) {
        clearInterval(iv);
        reject(err);
      }
    }, intervalMs);
  });
}
