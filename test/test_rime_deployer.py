from pathlib import Path
import tempfile

import pytest

from app.rime_deployer import validate_candidate_paths


def test_candidate_deployer_accepts_only_writes_inside_temporary_root(tmp_path):
    with tempfile.TemporaryDirectory(
        prefix="vocotype-candidate-lab.", dir="/tmp"
    ) as temporary:
        root = Path(temporary)
        user = root / "config/ibus/rime"
        logs = root / "state/rime"
        shared = tmp_path / "shared"
        user.mkdir(parents=True)
        root.chmod(0o700)
        shared.mkdir()

        resolved = validate_candidate_paths(
            candidate_root=root,
            user_data_dir=user,
            log_dir=logs,
            shared_data_dir=shared,
        )

        assert resolved[0] == root
        assert logs.is_dir()


def test_candidate_deployer_rejects_a_production_write_target(tmp_path):
    with tempfile.TemporaryDirectory(
        prefix="vocotype-candidate-lab.", dir="/tmp"
    ) as temporary:
        root = Path(temporary)
        root.chmod(0o700)
        outside = tmp_path / "production-rime"
        outside.mkdir()
        shared = tmp_path / "shared"
        shared.mkdir()

        with pytest.raises(ValueError, match="越过"):
            validate_candidate_paths(
                candidate_root=root,
                user_data_dir=outside,
                log_dir=root / "logs",
                shared_data_dir=shared,
            )


def test_candidate_deployer_rejects_an_outside_log_target(tmp_path):
    with tempfile.TemporaryDirectory(
        prefix="vocotype-candidate-lab.", dir="/tmp"
    ) as temporary:
        root = Path(temporary)
        user = root / "config/ibus/rime"
        user.mkdir(parents=True)
        root.chmod(0o700)
        shared = tmp_path / "shared"
        shared.mkdir()

        with pytest.raises(ValueError, match="越过"):
            validate_candidate_paths(
                candidate_root=root,
                user_data_dir=user,
                log_dir=tmp_path / "production-logs",
                shared_data_dir=shared,
            )


def test_candidate_deployer_rejects_an_untrusted_root(tmp_path):
    root = tmp_path / "production-rime"
    user = root / "config/ibus/rime"
    user.mkdir(parents=True)
    shared = tmp_path / "shared"
    shared.mkdir()

    with pytest.raises(ValueError, match="/tmp/vocotype-candidate-lab"):
        validate_candidate_paths(
            candidate_root=root,
            user_data_dir=user,
            log_dir=root / "logs",
            shared_data_dir=shared,
        )
