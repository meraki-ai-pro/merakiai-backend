-- 033: Structured courses (client request, 2026-12-29). Requires 010, 018.
--
-- An instructor chooses how a course runs:
--   free-flowing (is_structured = false) — every existing course, unchanged;
--   structured — the course is split into modules, and knowledge files and
--     assessments can be placed in one.
--
-- Modules are never locked or dated: students open any of them at any time.
-- module_id is NULL for anything that belongs to the course as a whole, so no
-- backfill. Deleting a module keeps its files, assessments and chats; they go
-- back to the course as a whole.
--
-- The API checks that a module belongs to the same course as the row pointing
-- at it. Idempotent.

BEGIN;

ALTER TABLE public.courses
  ADD COLUMN IF NOT EXISTS is_structured boolean NOT NULL DEFAULT false;

CREATE TABLE IF NOT EXISTS public.course_modules (
  id         uuid        PRIMARY KEY DEFAULT gen_random_uuid(),
  course_id  text        NOT NULL REFERENCES public.courses(id) ON DELETE CASCADE,
  title      text        NOT NULL CHECK (length(btrim(title)) BETWEEN 1 AND 200),
  position   integer     NOT NULL,
  created_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS course_modules_course_idx
  ON public.course_modules (course_id, position);

ALTER TABLE public.course_modules ENABLE ROW LEVEL SECURITY;
-- No policies: API service role only.

ALTER TABLE public.documents
  ADD COLUMN IF NOT EXISTS module_id uuid REFERENCES public.course_modules(id) ON DELETE SET NULL;
ALTER TABLE public.assessments
  ADD COLUMN IF NOT EXISTS module_id uuid REFERENCES public.course_modules(id) ON DELETE SET NULL;
ALTER TABLE public.sessions
  ADD COLUMN IF NOT EXISTS module_id uuid REFERENCES public.course_modules(id) ON DELETE SET NULL;

-- So deleting a module does not scan these tables.
CREATE INDEX IF NOT EXISTS documents_module_idx   ON public.documents (module_id)   WHERE module_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS assessments_module_idx ON public.assessments (module_id) WHERE module_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS sessions_module_idx    ON public.sessions (module_id)    WHERE module_id IS NOT NULL;

COMMIT;
