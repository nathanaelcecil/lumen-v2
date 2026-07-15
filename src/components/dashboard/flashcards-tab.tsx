import * as React from "react";
import { motion, AnimatePresence } from "framer-motion";
import { ChevronLeft, ChevronRight, RotateCw, Layers, CheckCircle2, Sparkles } from "lucide-react";
import type { VideoWorkspace, DueCard, ReviewRating } from "@/lib/types";
import { Button } from "@/components/ui/button";
import { EmptyState } from "@/components/dashboard/empty-state";
import { getDueCards, submitCardReview } from "@/lib/api";
import { cn } from "@/lib/utils";

const RATING_CONFIG: { rating: ReviewRating; label: string; hint: string; className: string }[] = [
  { rating: "again", label: "Again", hint: "< 1 day", className: "border-red-500/30 text-red-500 hover:bg-red-500/10" },
  { rating: "hard", label: "Hard", hint: "few days", className: "border-amber-500/30 text-amber-500 hover:bg-amber-500/10" },
  { rating: "good", label: "Good", hint: "~1 week", className: "border-accent-cyan/30 text-accent-cyan hover:bg-accent-cyan/10" },
  { rating: "easy", label: "Easy", hint: "weeks", className: "border-emerald-500/30 text-emerald-500 hover:bg-emerald-500/10" },
];

export function FlashcardsTab({ workspace }: { workspace: VideoWorkspace }) {
  const cards = workspace.flashcards;

  const [loadingQueue, setLoadingQueue] = React.useState(true);
  const [queue, setQueue] = React.useState<DueCard[]>([]);
  const [flipped, setFlipped] = React.useState(false);
  const [browseMode, setBrowseMode] = React.useState(false);
  const [browseIndex, setBrowseIndex] = React.useState(0);
  const [reviewedCount, setReviewedCount] = React.useState(0);

  React.useEffect(() => {
    let cancelled = false;
    setLoadingQueue(true);
    getDueCards(200)
      .then((res) => {
        if (cancelled) return;
        setQueue(res.cards.filter((c) => c.workspaceId === workspace.id));
      })
      .catch(() => {
        if (!cancelled) setQueue([]);
      })
      .finally(() => {
        if (!cancelled) setLoadingQueue(false);
      });
    return () => {
      cancelled = true;
    };
  }, [workspace.id]);

  if (cards.length === 0) {
    return (
      <EmptyState
        icon={Layers}
        accent="cyan"
        title="No flashcards yet"
        description="Lumen will turn the key claims of your video into spaced-repetition-ready flashcards."
      />
    );
  }

  async function rate(rating: ReviewRating) {
    const current = queue[0];
    if (!current) return;
    setFlipped(false);
    // optimistic: drop the card from the queue immediately, sync in background
    setQueue((q) => q.slice(1));
    setReviewedCount((c) => c + 1);
    try {
      await submitCardReview(current.workspaceId, current.cardId, rating);
    } catch {
      // non-fatal — the card will simply reappear next time due cards are fetched
    }
  }

  // ---- Review mode: cards due now, rated Again/Hard/Good/Easy ----
  if (!browseMode) {
    if (loadingQueue) {
      return <div className="py-16 text-center text-sm text-ink-faint">Loading your review queue…</div>;
    }

    if (queue.length === 0) {
      return (
        <div className="flex flex-col items-center gap-4 py-14 text-center">
          <div className="flex h-14 w-14 items-center justify-center rounded-full bg-emerald-500/10 text-emerald-500">
            <CheckCircle2 className="h-7 w-7" />
          </div>
          <div>
            <p className="font-display text-lg font-semibold">All caught up</p>
            <p className="mt-1 max-w-sm text-sm text-ink-faint">
              {reviewedCount > 0
                ? `Nice work — you reviewed ${reviewedCount} card${reviewedCount === 1 ? "" : "s"}. Come back later for your next scheduled review.`
                : "Nothing is due for review right now. Cards resurface here on a spaced schedule as you rate them."}
            </p>
          </div>
          <Button variant="outline" onClick={() => { setBrowseMode(true); setBrowseIndex(0); setFlipped(false); }}>
            Browse all {cards.length} cards instead
          </Button>
        </div>
      );
    }

    const current = queue[0];
    return (
      <div className="flex flex-col items-center">
        <div className="mb-5 flex items-center gap-2 text-xs text-ink-faint">
          <Sparkles className="h-3.5 w-3.5 text-accent-cyan" />
          {queue.length} card{queue.length === 1 ? "" : "s"} due for review
        </div>

        <div className="relative mt-2 h-64 w-full max-w-md [perspective:1200px]">
          <AnimatePresence mode="wait">
            <motion.div
              key={current.cardId}
              initial={{ opacity: 0, x: 24 }}
              animate={{ opacity: 1, x: 0 }}
              exit={{ opacity: 0, x: -24 }}
              transition={{ duration: 0.25 }}
              className="absolute inset-0 cursor-pointer"
              onClick={() => setFlipped((f) => !f)}
            >
              <motion.div
                animate={{ rotateY: flipped ? 180 : 0 }}
                transition={{ duration: 0.5, ease: [0.16, 1, 0.3, 1] }}
                className="relative h-full w-full [transform-style:preserve-3d]"
              >
                <div className="absolute inset-0 flex flex-col items-center justify-center gap-4 rounded-2xl border border-line bg-surface p-8 text-center shadow-sm [backface-visibility:hidden]">
                  <span className="text-xs uppercase tracking-wide text-ink-faint">Question</span>
                  <p className="font-display text-lg leading-snug">{current.front}</p>
                  <span className="absolute bottom-4 flex items-center gap-1.5 text-xs text-ink-faint">
                    <RotateCw className="h-3 w-3" /> Tap to flip
                  </span>
                </div>
                <div
                  className="absolute inset-0 flex flex-col items-center justify-center gap-4 rounded-2xl border border-accent-cyan/30 bg-accent-cyan/[0.06] p-8 text-center shadow-sm [backface-visibility:hidden]"
                  style={{ transform: "rotateY(180deg)" }}
                >
                  <span className="text-xs uppercase tracking-wide text-accent-cyan">Answer</span>
                  <p className="text-base leading-relaxed text-ink">{current.back}</p>
                </div>
              </motion.div>
            </motion.div>
          </AnimatePresence>
        </div>

        <div className="mt-8 flex min-h-10 items-center gap-2">
          {flipped ? (
            RATING_CONFIG.map((r) => (
              <Button
                key={r.rating}
                variant="outline"
                onClick={() => rate(r.rating)}
                className={cn("flex h-14 w-20 flex-col gap-0.5 text-xs", r.className)}
              >
                <span className="font-semibold">{r.label}</span>
                <span className="text-[10px] opacity-70">{r.hint}</span>
              </Button>
            ))
          ) : (
            <p className="text-xs text-ink-faint">Flip the card, then rate how well you knew it</p>
          )}
        </div>

        <button
          onClick={() => { setBrowseMode(true); setBrowseIndex(0); setFlipped(false); }}
          className="mt-6 text-xs text-ink-faint underline-offset-2 hover:text-ink hover:underline"
        >
          Browse all cards instead
        </button>
      </div>
    );
  }

  // ---- Browse mode: freely flip through every card, no scheduling ----
  const card = cards[Math.min(browseIndex, cards.length - 1)];

  function go(dir: 1 | -1) {
    setFlipped(false);
    setBrowseIndex((i) => (i + dir + cards.length) % cards.length);
  }

  return (
    <div className="flex flex-col items-center">
      <div className="mb-5 flex items-center gap-2 text-xs text-ink-faint">
        Card {browseIndex + 1} of {cards.length}
      </div>

      <div className="h-2 w-40 overflow-hidden rounded-full bg-surface">
        <motion.div
          className="h-full bg-accent-cyan"
          animate={{ width: `${((browseIndex + 1) / cards.length) * 100}%` }}
          transition={{ duration: 0.4, ease: [0.16, 1, 0.3, 1] }}
        />
      </div>

      <div className="relative mt-8 h-64 w-full max-w-md [perspective:1200px]">
        <AnimatePresence mode="wait">
          <motion.div
            key={card.id}
            initial={{ opacity: 0, x: 24 }}
            animate={{ opacity: 1, x: 0 }}
            exit={{ opacity: 0, x: -24 }}
            transition={{ duration: 0.25 }}
            className="absolute inset-0 cursor-pointer"
            onClick={() => setFlipped((f) => !f)}
          >
            <motion.div
              animate={{ rotateY: flipped ? 180 : 0 }}
              transition={{ duration: 0.5, ease: [0.16, 1, 0.3, 1] }}
              className="relative h-full w-full [transform-style:preserve-3d]"
            >
              <div className="absolute inset-0 flex flex-col items-center justify-center gap-4 rounded-2xl border border-line bg-surface p-8 text-center shadow-sm [backface-visibility:hidden]">
                <span className="text-xs uppercase tracking-wide text-ink-faint">Question</span>
                <p className="font-display text-lg leading-snug">{card.front}</p>
                <span className="absolute bottom-4 flex items-center gap-1.5 text-xs text-ink-faint">
                  <RotateCw className="h-3 w-3" /> Tap to flip
                </span>
              </div>
              <div
                className="absolute inset-0 flex flex-col items-center justify-center gap-4 rounded-2xl border border-accent-cyan/30 bg-accent-cyan/[0.06] p-8 text-center shadow-sm [backface-visibility:hidden]"
                style={{ transform: "rotateY(180deg)" }}
              >
                <span className="text-xs uppercase tracking-wide text-accent-cyan">Answer</span>
                <p className="text-base leading-relaxed text-ink">{card.back}</p>
              </div>
            </motion.div>
          </motion.div>
        </AnimatePresence>
      </div>

      <div className="mt-8 flex items-center gap-3">
        <Button variant="outline" size="icon" onClick={() => go(-1)} aria-label="Previous card">
          <ChevronLeft className="h-4 w-4" />
        </Button>
        <Button variant="outline" onClick={() => setFlipped((f) => !f)} className="w-28">
          Flip
        </Button>
        <Button variant="outline" size="icon" onClick={() => go(1)} aria-label="Next card">
          <ChevronRight className="h-4 w-4" />
        </Button>
      </div>

      <button
        onClick={() => setBrowseMode(false)}
        className="mt-6 text-xs text-ink-faint underline-offset-2 hover:text-ink hover:underline"
      >
        Back to scheduled review
      </button>
    </div>
  );
}
