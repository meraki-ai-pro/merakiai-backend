-- 032: Extra time set on one assessment (after 010 and 022).
--
-- enrolments.extra_time_minutes stays the student's usual allowance. A row here
-- replaces it for a single assessment; no row means the usual allowance applies.
--
-- Its own table, not a column on assessments: students may read a published
-- assessment's row directly (assessments_student_select), which would show them
-- classmates' accommodations.
-- Idempotent.

BEGIN;

CREATE TABLE IF NOT EXISTS public.assessment_extra_time (
  assessment_id uuid NOT NULL REFERENCES public.assessments(id) ON DELETE CASCADE,
  student_id uuid NOT NULL REFERENCES public.users(id) ON DELETE CASCADE,
  extra_time_minutes integer NOT NULL CHECK (extra_time_minutes BETWEEN 0 AND 600),
  PRIMARY KEY (assessment_id, student_id)
);
CREATE INDEX IF NOT EXISTS assessment_extra_time_student_idx
  ON public.assessment_extra_time (student_id);
ALTER TABLE public.assessment_extra_time ENABLE ROW LEVEL SECURITY;
-- No policies: API service role only.

COMMIT;
