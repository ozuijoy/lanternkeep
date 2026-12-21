-- 006: unattended (scheduled) runs get a third policy, "allow" (run every Ask tool without approval;
-- tools set to Off stay off), and it becomes the default. Projects and the global setting still on the
-- old default ("deny") move to "allow". Each task can override its project's policy.

ALTER TABLE projects ALTER COLUMN unattended_approval SET DEFAULT 'allow';
UPDATE projects SET unattended_approval = 'allow' WHERE unattended_approval = 'deny';
UPDATE settings SET value = '"allow"'::jsonb WHERE key = 'unattended_approval' AND value = '"deny"'::jsonb;

-- inherit = use the project's policy (or the global one for tasks outside projects)
ALTER TABLE scheduled_tasks ADD COLUMN IF NOT EXISTS approval_policy text NOT NULL DEFAULT 'inherit';
