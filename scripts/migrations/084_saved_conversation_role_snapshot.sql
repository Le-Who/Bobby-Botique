ALTER TABLE public.conversations ADD COLUMN IF NOT EXISTS role_snapshot JSONB;
