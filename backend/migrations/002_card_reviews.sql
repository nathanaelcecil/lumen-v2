-- Phase 1: Spaced repetition state for flashcards (and, later, quiz questions).
-- Run this in the Supabase SQL editor.

create table if not exists card_reviews (
  id               uuid primary key default gen_random_uuid(),
  user_id          text,                      -- matches workspaces.user_id (nullable = anonymous/local use)
  workspace_id     text not null references workspaces(id) on delete cascade,
  card_id          text not null,             -- e.g. "f1", matches FlashCard.id inside workspace JSON
  card_type        text not null default 'flashcard',

  -- SM-2 state
  ease_factor      real not null default 2.5,
  interval_days    integer not null default 0,
  repetitions      integer not null default 0,

  next_review_at   timestamptz not null default now(),
  last_reviewed_at timestamptz,
  created_at       timestamptz not null default now(),

  unique (user_id, workspace_id, card_id, card_type)
);

create index if not exists idx_card_reviews_due
  on card_reviews (user_id, next_review_at);

create index if not exists idx_card_reviews_workspace
  on card_reviews (workspace_id);
