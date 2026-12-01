import json
import plistlib
import subprocess
from pathlib import Path

import pytest

from scripts import restart_schedules as schedules


class FakeLaunchctl:
    def __init__(self, active, fail_bootstraps=(), fail_restores=(), partial_failures=()):
        self.active = dict(active)
        self.fail_bootstraps = set(fail_bootstraps)
        self.fail_restores = set(fail_restores)
        self.partial_failures = set(partial_failures)
        self.bootstrap_count = 0
        self.calls = []

    def __call__(self, command, **kwargs):
        self.calls.append(command)
        action = command[1]
        if action == "print":
            label = command[2].split("/")[-1]
            if label in self.active:
                return subprocess.CompletedProcess(command, 0, "loaded", "")
            return subprocess.CompletedProcess(command, 1, "", "Could not find service")
        if action == "bootout":
            self.active.pop(command[2].split("/")[-1], None)
            return subprocess.CompletedProcess(command, 0, "", "")
        if action == "bootstrap":
            self.bootstrap_count += 1
            path = Path(command[3])
            label = path.stem
            content = path.read_bytes()
            if self.bootstrap_count in self.fail_bootstraps or (
                label in self.fail_restores and plistlib.loads(content).get("old")
            ):
                if self.bootstrap_count in self.partial_failures:
                    self.active[label] = content
                return subprocess.CompletedProcess(command, 5, "", "simulated load failure")
            self.active[label] = content
            return subprocess.CompletedProcess(command, 0, "", "")
        raise AssertionError(command)


def setup_project(tmp_path, loaded=(True, True), existing=(True, True)):
    project = tmp_path / "project"
    templates = project / "deploy" / "macos"
    agents = tmp_path / "agents"
    templates.mkdir(parents=True)
    agents.mkdir()
    originals = {}
    active = {}
    for index, label in enumerate(schedules.LABELS):
        (templates / f"{label}.plist").write_bytes(
            plistlib.dumps({"Label": label, "ProgramArguments": ["{{PROJECT_ROOT}}/python"]})
        )
        if existing[index]:
            content = plistlib.dumps({"Label": label, "ProgramArguments": ["old-command"], "old": True})
            originals[label] = content
            (agents / f"{label}.plist").write_bytes(content)
            if loaded[index]:
                active[label] = content
    return project, agents, originals, active


@pytest.mark.parametrize("failed_call", [1, 2])
def test_failed_registration_restores_both_definitions_and_loaded_state(tmp_path, monkeypatch, failed_call):
    project, agents, originals, active = setup_project(tmp_path)
    launchctl = FakeLaunchctl(active, fail_bootstraps=[failed_call])
    monkeypatch.setattr(schedules.subprocess, "run", launchctl)

    with pytest.raises(RuntimeError, match="saved on-disk definitions and loaded/unloaded state restored") as error:
        schedules.restart_schedules(project, tmp_path / "logs", agents)

    assert launchctl.active == active
    assert {label: (agents / f"{label}.plist").read_bytes() for label in schedules.LABELS} == originals
    backups = list(agents.glob(".notes-sync-backup-*"))
    assert len(backups) == 1
    assert str(backups[0]) in str(error.value)
    assert json.loads((backups[0] / "state.json").read_text())[0]["loaded"] is True


def test_rollback_preserves_unloaded_and_missing_jobs(tmp_path, monkeypatch):
    project, agents, originals, active = setup_project(tmp_path, loaded=(False, False), existing=(True, False))
    launchctl = FakeLaunchctl(active, fail_bootstraps=[2])
    monkeypatch.setattr(schedules.subprocess, "run", launchctl)

    with pytest.raises(RuntimeError, match="restored"):
        schedules.restart_schedules(project, tmp_path / "logs", agents)

    assert launchctl.active == {}
    assert (agents / f"{schedules.LABELS[0]}.plist").read_bytes() == originals[schedules.LABELS[0]]
    assert not (agents / f"{schedules.LABELS[1]}.plist").exists()


def test_preparation_failure_changes_no_definitions_or_jobs(tmp_path, monkeypatch):
    project, agents, originals, active = setup_project(tmp_path)
    (project / "deploy" / "macos" / f"{schedules.LABELS[1]}.plist").write_bytes(b"not a plist")
    launchctl = FakeLaunchctl(active)
    monkeypatch.setattr(schedules.subprocess, "run", launchctl)

    with pytest.raises(plistlib.InvalidFileException):
        schedules.restart_schedules(project, tmp_path / "logs", agents)

    assert launchctl.calls == []
    assert launchctl.active == active
    assert {label: (agents / f"{label}.plist").read_bytes() for label in schedules.LABELS} == originals


def test_success_reloads_both_jobs_and_removes_backups(tmp_path, monkeypatch):
    project, agents, originals, active = setup_project(tmp_path)
    launchctl = FakeLaunchctl(active)
    monkeypatch.setattr(schedules.subprocess, "run", launchctl)

    schedules.restart_schedules(project, tmp_path / "logs", agents)

    assert set(launchctl.active) == set(schedules.LABELS)
    for label in schedules.LABELS:
        content = (agents / f"{label}.plist").read_bytes()
        assert content == launchctl.active[label]
        assert content != originals[label]
        assert plistlib.loads(content)["ProgramArguments"] == [f"{project}/python"]
    assert list(agents.glob(".notes-sync-backup-*")) == []


def test_rollback_failure_identifies_label_and_retains_original_definition(tmp_path, monkeypatch):
    project, agents, originals, active = setup_project(tmp_path)
    label = schedules.LABELS[0]
    launchctl = FakeLaunchctl(active, fail_bootstraps=[2], fail_restores=[label])
    monkeypatch.setattr(schedules.subprocess, "run", launchctl)

    with pytest.raises(RuntimeError, match="manual recovery required") as error:
        schedules.restart_schedules(project, tmp_path / "logs", agents)

    assert label in str(error.value)
    backups = list(agents.glob(".notes-sync-backup-*"))
    assert (backups[0] / f"{label}.plist").read_bytes() == originals[label]
    assert label not in launchctl.active


def test_unknown_loaded_state_aborts_before_any_mutation(tmp_path, monkeypatch):
    project, agents, originals, _ = setup_project(tmp_path)
    calls = []

    def unavailable(command, **kwargs):
        calls.append(command)
        return subprocess.CompletedProcess(command, 1, "", "Permission denied")

    monkeypatch.setattr(schedules.subprocess, "run", unavailable)
    with pytest.raises(RuntimeError, match="Cannot determine loaded state"):
        schedules.restart_schedules(project, tmp_path / "logs", agents)
    assert all(command[1] == "print" for command in calls)
    assert {label: (agents / f"{label}.plist").read_bytes() for label in schedules.LABELS} == originals


def test_loaded_job_without_recoverable_definition_is_not_unloaded(tmp_path, monkeypatch):
    project, agents, _, active = setup_project(tmp_path)
    (agents / f"{schedules.LABELS[0]}.plist").unlink()
    launchctl = FakeLaunchctl(active)
    monkeypatch.setattr(schedules.subprocess, "run", launchctl)

    with pytest.raises(RuntimeError, match="definition is missing"):
        schedules.restart_schedules(project, tmp_path / "logs", agents)
    assert launchctl.active == active
    assert all(command[1] == "print" for command in launchctl.calls)


def test_failed_bootstrap_that_did_register_is_reconciled_before_restore(tmp_path, monkeypatch):
    project, agents, originals, active = setup_project(tmp_path)
    launchctl = FakeLaunchctl(active, fail_bootstraps=[2], partial_failures=[2])
    monkeypatch.setattr(schedules.subprocess, "run", launchctl)

    with pytest.raises(RuntimeError, match="restored"):
        schedules.restart_schedules(project, tmp_path / "logs", agents)

    assert launchctl.active == active
    assert {label: (agents / f"{label}.plist").read_bytes() for label in schedules.LABELS} == originals


def test_invalid_original_loaded_definition_is_rejected_before_unload(tmp_path, monkeypatch):
    project, agents, _, active = setup_project(tmp_path)
    (agents / f"{schedules.LABELS[0]}.plist").write_bytes(b"corrupt old plist")
    launchctl = FakeLaunchctl(active)
    monkeypatch.setattr(schedules.subprocess, "run", launchctl)

    with pytest.raises(ValueError, match="invalid original plist"):
        schedules.restart_schedules(project, tmp_path / "logs", agents)

    assert launchctl.active == active
    assert all(command[1] == "print" for command in launchctl.calls)


@pytest.mark.parametrize("failed_call", [None, 1])
def test_cli_reports_reload_or_recovered_failure(tmp_path, monkeypatch, capsys, failed_call):
    project, agents, _, active = setup_project(tmp_path)
    launchctl = FakeLaunchctl(active, fail_bootstraps=[] if failed_call is None else [failed_call])
    monkeypatch.setattr(schedules.subprocess, "run", launchctl)
    monkeypatch.setattr(
        schedules.sys,
        "argv",
        ["restart_schedules.py", "--project-root", str(project), "--log-dir", str(tmp_path / "logs"), "--agents-dir", str(agents)],
    )

    assert schedules.main() == (0 if failed_call is None else 1)
    error = capsys.readouterr().err
    if failed_call is not None:
        assert "loaded/unloaded state restored" in error
        assert "previous live parameters were not verified" in error
        assert "Backups:" in error
        assert launchctl.active == active
    else:
        assert error == ""


def test_interrupted_reload_restores_registered_state(tmp_path, monkeypatch):
    project, agents, originals, active = setup_project(tmp_path)
    launchctl = FakeLaunchctl(active)

    def interrupt_after_registration(command, **kwargs):
        result = launchctl(command, **kwargs)
        if command[1] == "bootstrap" and launchctl.bootstrap_count == 2:
            raise KeyboardInterrupt()
        return result

    monkeypatch.setattr(schedules.subprocess, "run", interrupt_after_registration)
    with pytest.raises(RuntimeError, match="restored"):
        schedules.restart_schedules(project, tmp_path / "logs", agents)
    assert launchctl.active == active
    assert {label: (agents / f"{label}.plist").read_bytes() for label in schedules.LABELS} == originals
