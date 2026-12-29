import sqlite3
from pathlib import Path

import pytest

from manuscript_desk.repository import Repository
from manuscript_desk.schema import create_database
from manuscript_desk.security import hash_password


def setup_repo(tmp_path: Path):
    database = tmp_path / "test.db"
    create_database(database)
    repository = Repository(database)
    owner = repository.create_user(
        "owner@example.test",
        "Owner",
        hash_password("correct horse battery staple1"),
        verified=True,
    )
    config_id = repository.create_journal_config(
        owner,
        {
            "journal_name": "Synthetic Journal",
            "journal_url": "https://mc.manuscriptcentral.com/synthetic",
            "username": "owner@example.test",
            "provider": "scholarone",
        },
    )
    return repository, owner, config_id


def manuscript(identifier: str):
    return {
        "original_id": identifier,
        "manuscript_id": identifier,
        "title": f"Synthetic {identifier}",
        "status": "Under Review",
        "detailed_status": "Under Review",
    }


def test_journal_batch_rolls_back_when_any_record_is_invalid(tmp_path):
    repository, owner, config_id = setup_repo(tmp_path)
    with pytest.raises(ValueError):
        repository.persist_journal_result(
            owner,
            config_id,
            {"outcome": "complete", "manuscripts": [manuscript("GOOD"), {"title": "invalid"}]},
        )
    with repository.connection() as connection:
        assert connection.execute("SELECT COUNT(*) FROM manuscript_records").fetchone()[0] == 0
        assert connection.execute("SELECT COUNT(*) FROM query_logs").fetchone()[0] == 0


def test_anomalous_empty_preserves_records_and_logs_safe_code(tmp_path):
    repository, owner, config_id = setup_repo(tmp_path)
    repository.save_manuscript(owner, config_id, manuscript("EXISTING"))
    repository.persist_journal_result(
        owner,
        config_id,
        {"outcome": "anomalous_empty", "manuscripts": [], "error_code": "raw secret details"},
    )
    assert [item["original_id"] for item in repository.latest_manuscripts(owner)] == ["EXISTING"]
    with repository.connection() as connection:
        log = connection.execute("SELECT success,error_message FROM query_logs ORDER BY id DESC").fetchone()
    assert log["success"] == 0
    assert log["error_message"] == "empty_result_anomaly"


def test_verified_empty_is_a_successful_observation(tmp_path):
    repository, owner, config_id = setup_repo(tmp_path)
    assert repository.persist_journal_result(owner, config_id, {"outcome": "verified_empty", "manuscripts": []}) == 0
    with repository.connection() as connection:
        log = connection.execute("SELECT success,manuscripts_found FROM query_logs").fetchone()
    assert dict(log) == {"success": 1, "manuscripts_found": 0}


def test_journal_persistence_rejects_cross_tenant_config(tmp_path):
    repository, owner, config_id = setup_repo(tmp_path)
    other = repository.create_user(
        "other@example.test", "Other", hash_password("correct horse battery staple1"), verified=True
    )
    with pytest.raises(LookupError):
        repository.persist_journal_result(
            other, config_id, {"outcome": "complete", "manuscripts": [manuscript("FOREIGN")]}
        )


def test_journal_batch_deduplicates_but_preserves_revisions_and_history(tmp_path):
    repo, owner, config_id = setup_repo(tmp_path)
    first = dict(manuscript("PAPER"), recorded_at="2026-01-01 00:00:00")
    revision = dict(first, manuscript_id="PAPER.R1", version_number=2)
    assert (
        repo.persist_journal_result(
            owner,
            config_id,
            {
                "outcome": "complete",
                "manuscripts": [first, dict(first, title="Duplicate"), revision],
            },
        )
        == 2
    )
    assert (
        repo.persist_journal_result(
            owner,
            config_id,
            {
                "outcome": "complete",
                "manuscripts": [dict(first, recorded_at="2026-01-02 00:00:00")],
            },
        )
        == 1
    )
    with repo.connection() as conn:
        rows = conn.execute("SELECT manuscript_id,title FROM manuscript_records ORDER BY id").fetchall()
        logs = conn.execute("SELECT manuscripts_found FROM query_logs ORDER BY id").fetchall()
    assert [r["manuscript_id"] for r in rows] == ["PAPER", "PAPER.R1", "PAPER"]
    assert rows[0]["title"] == first["title"]
    assert [r[0] for r in logs] == [2, 1]


def test_real_constraint_failure_rolls_back_entire_journal_batch(tmp_path):
    repo, owner, config_id = setup_repo(tmp_path)
    existing = dict(manuscript("EXISTING"), recorded_at="2026-01-01 00:00:00")
    repo.save_manuscript(owner, config_id, existing)
    with pytest.raises(sqlite3.IntegrityError):
        repo.persist_journal_result(
            owner,
            config_id,
            {
                "outcome": "complete",
                "manuscripts": [manuscript("GOOD"), existing],
            },
        )
    with repo.connection() as conn:
        assert conn.execute("SELECT count(*) FROM manuscript_records").fetchone()[0] == 1
        assert conn.execute("SELECT count(*) FROM query_logs").fetchone()[0] == 0


def test_duplicate_validation_is_not_skipped(tmp_path):
    repo, owner, config_id = setup_repo(tmp_path)
    with pytest.raises(ValueError, match="invalid manuscript result"):
        repo.persist_journal_result(
            owner,
            config_id,
            {
                "outcome": "complete",
                "manuscripts": [manuscript("GOOD"), {"original_id": "GOOD", "manuscript_id": []}],
            },
        )


def test_scholarone_placeholders_excluded_before_dedup_and_storage(tmp_path):
    repo, owner, journal = setup_repo(tmp_path)
    valid = manuscript("SYN-0001")
    revision = dict(valid, manuscript_id="SYN-0001.R1", version_number=2, status="Revision")
    rows = [
        dict(manuscript("draft"), status="Under Review", detailed_status="Unknown"),
        dict(manuscript(" Draft "), author_role="coauthor", status="Draft"),
        dict(manuscript("Draft (SYN-0001)"), status="Draft"),
        dict(valid, status="Draft"),
        valid,
        revision,
        manuscript("DRAFT-2026-99"),
    ]
    assert repo.persist_journal_result(owner, journal, {"outcome": "complete", "manuscripts": rows}) == 3
    with repo.connection() as conn:
        assert [r[0] for r in conn.execute("SELECT manuscript_id FROM manuscript_records ORDER BY id")] == [
            "SYN-0001",
            "SYN-0001.R1",
            "DRAFT-2026-99",
        ]
        assert conn.execute("SELECT manuscripts_found FROM query_logs").fetchone()[0] == 3
    with pytest.raises(ValueError, match="unsubmitted"):
        repo.save_manuscript(owner, journal, rows[0])
    assert repo.persist_journal_result(owner, journal, {"outcome": "complete", "manuscripts": rows[:3]}) == 0
    with repo.connection() as conn:
        assert conn.execute("SELECT count(*) FROM manuscript_records").fetchone()[0] == 3
        assert conn.execute("SELECT success FROM query_logs ORDER BY id DESC LIMIT 1").fetchone()[0] == 0


def test_placeholder_filter_does_not_change_other_providers(tmp_path):
    repo, owner, _ = setup_repo(tmp_path)
    journal = repo.create_journal_config(
        owner, dict(journal_name="Synthetic EM", journal_url="https://example.test", provider="editorial_manager")
    )
    assert (
        repo.persist_journal_result(
            owner,
            journal,
            {"outcome": "complete", "manuscripts": [dict(manuscript("draft"), provider="editorial_manager")]},
        )
        == 1
    )
