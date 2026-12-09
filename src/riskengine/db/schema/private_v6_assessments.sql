CREATE TABLE corporate_action_assessments (
    assessment_id BLOB NOT NULL PRIMARY KEY CHECK (length(assessment_id) = 32),
    instrument_id INTEGER NOT NULL CHECK (instrument_id > 0) REFERENCES instruments(id) ON DELETE RESTRICT ON UPDATE RESTRICT,
    parent_projection_id INTEGER,
    capture_database_id BLOB NOT NULL CHECK (length(capture_database_id) = 16 AND capture_database_id <> zeroblob(16)),
    capture_write_epoch BLOB NOT NULL CHECK (length(capture_write_epoch) = 16 AND capture_write_epoch <> zeroblob(16)),
    evidence_revision INTEGER NOT NULL CHECK (evidence_revision >= 0),
    candidate_sha256 BLOB NOT NULL CHECK (length(candidate_sha256) = 32),
    candidate_bytes BLOB NOT NULL CHECK (length(candidate_bytes) BETWEEN 1 AND 4194304),
    input_bytes BLOB NOT NULL CHECK (length(input_bytes) BETWEEN 1 AND 16777216),
    result_sha256 BLOB NOT NULL CHECK (length(result_sha256) = 32),
    result_bytes BLOB NOT NULL CHECK (length(result_bytes) BETWEEN 1 AND 16777216),
    FOREIGN KEY (instrument_id, parent_projection_id)
        REFERENCES corporate_action_projection_versions(instrument_id, projection_id) ON DELETE RESTRICT ON UPDATE RESTRICT
) STRICT;

CREATE INDEX corporate_action_assessments_parent_idx
    ON corporate_action_assessments(instrument_id, parent_projection_id, assessment_id);

CREATE TABLE corporate_action_assessment_mappings (
    assessment_id BLOB NOT NULL REFERENCES corporate_action_assessments(assessment_id) ON DELETE RESTRICT ON UPDATE RESTRICT,
    mapping_id INTEGER NOT NULL REFERENCES evidence_mapping_versions(mapping_id) ON DELETE RESTRICT ON UPDATE RESTRICT,
    reconciliation_role INTEGER NOT NULL CHECK (reconciliation_role IN (0, 1)),
    assessment_role INTEGER NOT NULL CHECK (assessment_role IN (0, 1)),
    CHECK (reconciliation_role = 1 OR assessment_role = 1),
    PRIMARY KEY (assessment_id, mapping_id),
    UNIQUE (assessment_id, mapping_id, reconciliation_role)
) STRICT, WITHOUT ROWID;

CREATE INDEX corporate_action_assessment_mappings_mapping_idx
    ON corporate_action_assessment_mappings(mapping_id, assessment_id);

CREATE TABLE corporate_action_assessment_observations (
    assessment_id BLOB NOT NULL,
    observation_id INTEGER NOT NULL CHECK (observation_id > 0),
    mapping_id INTEGER NOT NULL CHECK (mapping_id > 0),
    reconciliation_role INTEGER NOT NULL CHECK (reconciliation_role = 1),
    PRIMARY KEY (assessment_id, observation_id),
    FOREIGN KEY (assessment_id, mapping_id, reconciliation_role)
        REFERENCES corporate_action_assessment_mappings(assessment_id, mapping_id, reconciliation_role)
        ON DELETE RESTRICT ON UPDATE RESTRICT,
    FOREIGN KEY (observation_id, mapping_id)
        REFERENCES evidence_observations(observation_id, mapping_id) ON DELETE RESTRICT ON UPDATE RESTRICT
) STRICT, WITHOUT ROWID;

CREATE INDEX corporate_action_assessment_observations_mapping_idx
    ON corporate_action_assessment_observations(assessment_id, mapping_id, reconciliation_role, observation_id);

CREATE INDEX corporate_action_assessment_observations_evidence_idx
    ON corporate_action_assessment_observations(observation_id, mapping_id, assessment_id);
