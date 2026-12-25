-- Rollback for 20260807_sylvie_in_app_reporting_forward.sql.
--
-- Dropping these tables also drops their indexes and constraints. Reply
-- history is removed first because it references sylvie_reports. Users and
-- every pre-existing LokiAI table are left untouched.
--
-- This removes LokiAI's local receipt and reply metadata only. It cannot
-- delete reports that SylvieAI has already accepted.

DROP TABLE IF EXISTS sylvie_report_replies;
DROP TABLE IF EXISTS sylvie_reports;
