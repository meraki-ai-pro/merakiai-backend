# Migrations

Apply in numeric order. The numbering is not cosmetic — later files call
functions and reference tables created by earlier ones, so running them out of
order fails with a missing-function error rather than doing something subtly
wrong.

```bash
for f in sql/0*.sql; do psql "$SUPABASE_DB_URL" -f "$f"; done
```

Every file is idempotent and wrapped in a transaction, so re-running the whole
set is safe.

| # | File | Adds |
|---|---|---|
| 001 | allow_application_mode_in_document_chunks | `'application'` in the `document_chunks.mode` check |
| 002 | add_profile_picture | `users.profile_picture_url` |
| 003 | add_lecturer_role_and_course_ownership | `lecturer` role, `courses.owner_id`, `owns_course()`, `is_admin()` |
| 004 | add_enrolments_and_invite_codes | `enrolments`, `invite_codes`, `redeem_invite_code()`, `is_enrolled()`, `touch_updated_at()` |
| 005 | backfill_enrolments_from_sessions | enrolments for accounts predating the table |
| 006 | add_mode_aware_publishable_documents | `documents.target_modes`, `is_published`, `storage_path` |
| 007 | add_conversation_sources_and_file_retention | `conversations.sources`, private storage buckets |
| 008 | add_media_assets_render_pipeline | `media_assets`, `rendered-media` bucket |
| 009 | add_audit_logs | `audit_logs` |
| 010 | add_events_mastery_assessments | `events`, `mastery_states`, assessment tables |
| 011 | add_feedback_and_lifecycle | `feedback_responses`, deletion lifecycle columns |
| 012 | use_ghanaian_academic_levels | Level 100–600 / HND vocabulary |
| 013 | roster_import_narration_and_upload_tags | `enrolment_invitations`, `documents.question_formats`, narration/revision columns on `media_assets`, `courses.subject` |
| 014 | lecturer_voices | `lecturer_voices`, `courses.lecturer_voice_id` |
| 015 | pptx knowledge uploads | `storage.buckets.allowed_mime_types` for `course-documents` |
| 016 | UDL round | `sessions.title`, `users.deleted_at`, exam columns on `assessments*`, `assessment_starts`, `enrolments.extra_time_percent`, `media_assets.beats` |
| 017 | targeted_assessments | `assessments.target_student_ids` (Intervention Studio: papers for chosen students) |
| 018 | session_pin_archive | `sessions.pinned_at`, `sessions.archived_at` (pin and archive in the sidebar) |
| 019 | security_advisor_hardening | Revokes REST access to server-only SECURITY DEFINER functions (invitation acceptance was exploitable), pins search_path |
| 020 | private_helpers_and_extensions | RLS helpers → `private` schema, pgvector → `extensions`, server-only `redeem_invite_code_for` |
| 021 | drop_client_redeem_invite_code | Drops the old client-callable `redeem_invite_code` — **only after the backend using 020 is deployed** |
| 022 | extra_time_minutes | `enrolments.extra_time_minutes` (exam accommodations in minutes; `extra_time_percent` is no longer read) |
| 023 | course_video_sources | `course-videos` bucket, `documents.media_url` (lecture videos, uploaded or linked, as course sources) |
| 024 | drop_extra_time_percent | Drops `enrolments.extra_time_percent` — **only after the backend using 022 is deployed** |
| 025 | assignments_and_exam_integrity | `student_assignments` (Intervention Studio activities, optionally required), `assessment_starts.integrity_events` |
| 026 | instructor_not_a_student | Trigger refusing an enrolment by the course's own instructor; removes any that exist |
| 027 | exam_pass_mark | `assessments.pass_mark` (instructor-set pass mark; NULL = 50%) |
| 028 | durable_course_engagement | `enrolments.first_started_at`, `last_activity_at`, and a trigger that preserves course-started status after session deletion |
| 029 | exam_integrity_reviews | Instructor integrity decisions, deductions and release-gated student feedback (required by exam results endpoints) |
| 030 | close_attempt_read_leak | Drops the policy that let students read their own attempts before release |
| 031 | staff_withdrawal_blocks_code_reentry | An instructor's withdrawal survives the class invite code |
| 032 | assessment_extra_time | **Unused** since 2026-12-29: extra time is course-wide again (`enrolments.extra_time_minutes`, 022). New databases can skip it |
| 033 | course_modules | Structured courses: `courses.is_structured`, `course_modules`, and `module_id` on documents, assessments and sessions |
| 034 | study_mode | Dissertation study: `courses.study_mode`, `course_modules.self_test_open`, and the Self-Test questions, attempts and sets. **Not applied to the live database yet** (2026-12-30) |

## Dependencies worth knowing

**003 before everything after it.** It defines `owns_course()` and `is_admin()`,
which almost every later RLS policy calls.

**004 before 008, 010 and 011.** They use `is_enrolled()` and the
`touch_updated_at()` trigger function that 004 creates.

**005 is a backfill, not a schema change.** Run it once, after 004, and only if
you have accounts that existed before enrolments did. Skipping it on a fresh
database is correct; skipping it on an existing one locks every current student
out, because `require_enrolment` fails closed.

**013 after 003, 004, 006 and 008.** It creates policies calling
`owns_course()`/`is_admin()`, a trigger using `touch_updated_at()`, and adds
columns to `documents` and `media_assets`.

**014 after 003 and 004.** Its policies call `is_admin()` and its trigger uses
`touch_updated_at()`.

**016 after 004, 008 and 010.** It alters `enrolments`, `media_assets` and the assessment tables.

**017 after 010.** One nullable column on `assessments`; NULL keeps every existing paper course-wide.

**018 after 016.** Two nullable timestamps on `sessions`; NULL keeps every existing session unpinned and visible.

**020 moves the RLS helpers to `private`.** Policies follow by OID, so nothing
breaks, but any policy written after 020 must call `private.is_admin()` (and
`private.owns_course()`, etc.), not `public.…`. Re-running 003/004 would
recreate unused public copies.

**024 waits for a deploy.** The previous backend selects `extra_time_percent`.

**028 after 004 and 010.** It extends `enrolments`, backfills from `sessions`
and retained `events`, then records the first session start independently of
the student's deletable chat history.

**021 waits for a deploy.** The previous backend calls `redeem_invite_code`
with the student's JWT; dropping it first breaks "Join with an invite code".

**003 redefines `is_admin()` deliberately.** It is referenced by roughly thirty
RLS policies. If the existing definition happened to be `role <> 'user'` rather
than an explicit membership test, adding the `lecturer` role would silently
grant every lecturer full admin access. Restating it removes that dependency on
history.

## Not a migration

`clear_app_data.sql` is a destructive development utility and is deliberately
outside the numbered sequence. Do not run it against anything you care about.
