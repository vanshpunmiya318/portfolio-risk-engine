CREATE UNIQUE INDEX corporate_action_one_legacy_projection
ON corporate_action_projection_versions(instrument_id) WHERE origin = 'legacy_baseline';
