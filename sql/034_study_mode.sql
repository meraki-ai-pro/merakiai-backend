-- 034: Study mode and Self-Tests (dissertation study, 2026-12-30). Requires 033.
--
-- A course in study mode offers Self-Test instead of Review: five multiple-
-- choice questions at a time, five times, with the level following the score.
-- Every existing course keeps study_mode = false and is unchanged.
--
-- Questions are written in advance and shared by everyone. One attempt per
-- student per module, enforced here. A set is marked by one UPDATE of its row,
-- so a retried submit cannot count twice or be saved by halves.
--
-- Attempts deliberately do NOT cascade from courses or course_modules: this is
-- study data, so deleting either is refused while attempts exist.
--
-- Additive and idempotent.

BEGIN;

-- Give up rather than hold up every page that reads courses. If this times
-- out, nothing has changed: run the file again.
SET LOCAL lock_timeout = '5s';

ALTER TABLE public.courses
  ADD COLUMN IF NOT EXISTS study_mode boolean NOT NULL DEFAULT false;
ALTER TABLE public.course_modules
  ADD COLUMN IF NOT EXISTS self_test_open boolean NOT NULL DEFAULT false;

CREATE TABLE IF NOT EXISTS public.self_test_questions (
  id             uuid        PRIMARY KEY DEFAULT gen_random_uuid(),
  module_id      uuid        NOT NULL REFERENCES public.course_modules(id) ON DELETE CASCADE,
  difficulty     text        NOT NULL CHECK (difficulty IN ('basic', 'intermediate', 'advanced')),
  position       integer     NOT NULL,
  prompt         text        NOT NULL,
  options        jsonb       NOT NULL,  -- four distinct strings
  correct_answer text        NOT NULL,  -- the exact text of one option
  explanation    text,                  -- for the instructor's check only
  created_at     timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS self_test_questions_module_idx
  ON public.self_test_questions (module_id, difficulty, position);

CREATE TABLE IF NOT EXISTS public.self_test_attempts (
  id           uuid        PRIMARY KEY DEFAULT gen_random_uuid(),
  course_id    text        NOT NULL REFERENCES public.courses(id),
  module_id    uuid        NOT NULL REFERENCES public.course_modules(id),
  student_id   uuid        NOT NULL REFERENCES public.users(id) ON DELETE CASCADE,
  started_at   timestamptz NOT NULL DEFAULT now(),
  completed_at timestamptz,
  score        integer,
  UNIQUE (module_id, student_id)
);
CREATE INDEX IF NOT EXISTS self_test_attempts_course_idx
  ON public.self_test_attempts (course_id, started_at);
CREATE INDEX IF NOT EXISTS self_test_attempts_student_idx
  ON public.self_test_attempts (student_id);

CREATE TABLE IF NOT EXISTS public.self_test_sets (
  attempt_id   uuid        NOT NULL REFERENCES public.self_test_attempts(id) ON DELETE CASCADE,
  set_no       smallint    NOT NULL CHECK (set_no BETWEEN 1 AND 5),
  difficulty   text        NOT NULL CHECK (difficulty IN ('basic', 'intermediate', 'advanced')),
  question_ids uuid[]      NOT NULL,
  served_at    timestamptz NOT NULL DEFAULT now(),
  submitted_at timestamptz,
  score        smallint,
  answers      jsonb,      -- [{question_id, choice, correct, seconds}]
  PRIMARY KEY (attempt_id, set_no)
);

-- No policies: API service role only. The questions carry their answers.
ALTER TABLE public.self_test_questions ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.self_test_attempts  ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.self_test_sets      ENABLE ROW LEVEL SECURITY;

COMMIT;
