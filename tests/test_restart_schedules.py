import json
import os
import plistlib
import subprocess
import sys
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

    def __call__(self, *command):
        self.calls.append(command)
        action = command[0]
        if action == "print":
            label = command[1].split("/")[-1]
            if label in self.active:
                return subprocess.CompletedProcess(command, 0, "loaded", "")
            return subprocess.CompletedProcess(command, 1, "", "Could not find service")
        if action == "bootout":
            self.active.pop(command[1].split("/")[-1], None)
            return subprocess.CompletedProcess(command, 0, "", "")
        if action == "bootstrap":
            self.bootstrap_count += 1
            path = Path(command[2])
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
    project = tmp_path / "project folder"
    templates = project / "deploy" / "macos"
    agents = tmp_path / "agents"
    templates.mkdir(parents=True)
    agents.mkdir()
    (project / "src").symlink_to(schedules.PROJECT_ROOT / "src", target_is_directory=True)
    parameters = project / "params"
    parameters.mkdir()
    (parameters / "default.json").write_text('{}', encoding="utf-8")
    (project / ".env").write_text(
        "TOGGL_API_TOKEN=test-toggl\nNOTION_TOKEN=test-notion\n"
        "NOTION_DATABASE_ID=test-database\nOBSIDIAN_VAULT_PATH=./vault\n"
        "EARLIEST_SYNC_DATE=2000-01-01\nDATE_ICON_BASE_URL=https://example.invalid/\n",
        encoding="utf-8",
    )
    originals = {}
    active = {}
    for index, label in enumerate(schedules.LABELS):
        name = f"{label}.plist"
        definition = plistlib.loads((schedules.PROJECT_ROOT / "deploy" / "macos" / name).read_bytes())
        definition["ProgramArguments"][0] = sys.executable
        (templates / name).write_bytes(plistlib.dumps(definition))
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
    monkeypatch.setattr(schedules, "_launchctl", launchctl)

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
    monkeypatch.setattr(schedules, "_launchctl", launchctl)

    with pytest.raises(RuntimeError, match="restored"):
        schedules.restart_schedules(project, tmp_path / "logs", agents)

    assert launchctl.active == {}
    assert (agents / f"{schedules.LABELS[0]}.plist").read_bytes() == originals[schedules.LABELS[0]]
    assert not (agents / f"{schedules.LABELS[1]}.plist").exists()


def test_preparation_failure_changes_no_definitions_or_jobs(tmp_path, monkeypatch):
    project, agents, originals, active = setup_project(tmp_path)
    (project / "deploy" / "macos" / f"{schedules.LABELS[1]}.plist").write_bytes(b"not a plist")
    launchctl = FakeLaunchctl(active)
    monkeypatch.setattr(schedules, "_launchctl", launchctl)

    with pytest.raises(plistlib.InvalidFileException):
        schedules.restart_schedules(project, tmp_path / "logs", agents)

    assert launchctl.calls == []
    assert launchctl.active == active
    assert {label: (agents / f"{label}.plist").read_bytes() for label in schedules.LABELS} == originals


@pytest.mark.parametrize("new_config", [None, '{"', '{"EARLIEST_SYNC_DATE": "invalid"}'])
def test_unusable_config_preserves_existing_jobs(tmp_path, monkeypatch, capsys, new_config):
    project, agents, originals, active = setup_project(tmp_path)
    label = schedules.LABELS[1]
    template = project / "deploy" / "macos" / f"{label}.plist"
    definition = plistlib.loads(template.read_bytes())
    definition["ProgramArguments"][-1] = "params/create-diary.json"
    template.write_bytes(plistlib.dumps(definition))
    if new_config is not None:
        (project / "params" / "create-diary.json").write_text(new_config, encoding="utf-8")
    launchctl = FakeLaunchctl(active)
    monkeypatch.setattr(schedules, "_launchctl", launchctl)
    monkeypatch.setattr(
        schedules.sys,
        "argv",
        ["restart_schedules.py", "--project-root", str(project), "--log-dir", str(tmp_path / "logs"), "--agents-dir", str(agents)],
    )

    assert schedules.main() == 1
    assert f"Configuration preflight failed for {label}" in capsys.readouterr().err

    assert launchctl.calls == []
    assert launchctl.active == active
    assert {label: (agents / f"{label}.plist").read_bytes() for label in schedules.LABELS} == originals
    assert list(agents.glob(".notes-sync-backup-*")) == []
    assert not (project / "vault").exists()


@pytest.mark.parametrize("problem", ["directory", "file_parent", "fifo", "broken_parent_symlink"])
def test_unusable_log_path_preserves_existing_jobs(tmp_path, monkeypatch, problem):
    project, agents, originals, active = setup_project(tmp_path)
    path = project / "custom-log"
    if problem == "directory":
        path.mkdir()
    elif problem == "fifo":
        os.mkfifo(path)
    else:
        if problem == "file_parent":
            path.write_text("not a directory", encoding="utf-8")
        else:
            path.symlink_to(project / "missing-target", target_is_directory=True)
        path /= "notes_sync.log"
    (project / "params" / "default.json").write_text(
        json.dumps({"log": {"file_path": str(path)}}), encoding="utf-8"
    )
    launchctl = FakeLaunchctl(active)
    monkeypatch.setattr(schedules, "_launchctl", launchctl)

    with pytest.raises(ValueError, match="Configuration preflight failed"):
        schedules.restart_schedules(project, tmp_path / "logs", agents)

    assert not launchctl.calls
    assert launchctl.active == active
    assert {label: (agents / f"{label}.plist").read_bytes() for label in schedules.LABELS} == originals
    assert list(agents.glob(".notes-sync-backup-*")) == []
    assert not (tmp_path / "logs").exists()


@pytest.mark.parametrize(("problem", "error"), [
    ("missing interpreter", "executable is unavailable"),
    ("missing directory", "working directory is unavailable"),
    ("no acknowledgement", "validator did not confirm success"),
])
def test_unusable_job_command_preserves_existing_jobs(tmp_path, monkeypatch, problem, error):
    project, agents, originals, active = setup_project(tmp_path)
    label = schedules.LABELS[0]
    template = project / "deploy" / "macos" / f"{label}.plist"
    definition = plistlib.loads(template.read_bytes())
    if problem == "missing interpreter":
        definition["ProgramArguments"][0] = str(project / "missing-python")
    elif problem == "missing directory":
        definition["WorkingDirectory"] = str(project / "missing-directory")
    else:
        no_op = project / "no-op"
        no_op.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        no_op.chmod(0o700)
        definition["ProgramArguments"][0] = str(no_op)
    template.write_bytes(plistlib.dumps(definition))
    launchctl = FakeLaunchctl(active)
    monkeypatch.setattr(schedules, "_launchctl", launchctl)

    with pytest.raises((ValueError, RuntimeError), match=error):
        schedules.restart_schedules(project, tmp_path / "logs", agents)

    assert launchctl.calls == []
    assert {label: (agents / f"{label}.plist").read_bytes() for label in schedules.LABELS} == originals


def test_interactive_environment_does_not_supply_missing_job_settings(tmp_path, monkeypatch):
    project, agents, originals, active = setup_project(tmp_path)
    (project / ".env").unlink()
    launchctl = FakeLaunchctl(active)
    monkeypatch.setattr(schedules, "_launchctl", launchctl)

    with pytest.raises(ValueError, match="Configuration preflight failed"):
        schedules.restart_schedules(project, tmp_path / "logs", agents)

    assert launchctl.calls == []
    assert {label: (agents / f"{label}.plist").read_bytes() for label in schedules.LABELS} == originals


def test_success_reloads_both_jobs_and_removes_backups(tmp_path, monkeypatch):
    project, agents, originals, active = setup_project(tmp_path)
    log_path = project / "custom-logs" / "nested" / "notes_sync.log"
    (project / "params" / "default.json").write_text(
        json.dumps({"log": {"file_path": str(log_path)}}), encoding="utf-8"
    )
    launchctl = FakeLaunchctl(active)
    monkeypatch.setattr(schedules, "_launchctl", launchctl)

    schedules.restart_schedules(project, tmp_path / "logs", agents)

    assert set(launchctl.active) == set(schedules.LABELS)
    for label in schedules.LABELS:
        content = (agents / f"{label}.plist").read_bytes()
        assert content == launchctl.active[label]
        assert content != originals[label]
        assert plistlib.loads(content)["ProgramArguments"] == [
            sys.executable, "-m", "notes_sync.cli", schedules.SCHEDULE_COMMANDS[label],
            "--config", str(project / "params" / "default.json"),
        ]
    assert list(agents.glob(".notes-sync-backup-*")) == []
    assert not (project / "custom-logs").exists()
    assert not (tmp_path / "logs").exists()


def test_rollback_failure_identifies_label_and_retains_original_definition(tmp_path, monkeypatch):
    project, agents, originals, active = setup_project(tmp_path)
    label = schedules.LABELS[0]
    launchctl = FakeLaunchctl(active, fail_bootstraps=[2], fail_restores=[label])
    monkeypatch.setattr(schedules, "_launchctl", launchctl)

    with pytest.raises(RuntimeError, match="manual recovery required") as error:
        schedules.restart_schedules(project, tmp_path / "logs", agents)

    assert label in str(error.value)
    backups = list(agents.glob(".notes-sync-backup-*"))
    assert (backups[0] / f"{label}.plist").read_bytes() == originals[label]
    assert label not in launchctl.active


def test_unknown_loaded_state_aborts_before_any_mutation(tmp_path, monkeypatch):
    project, agents, originals, _ = setup_project(tmp_path)
    calls = []

    def unavailable(*command):
        calls.append(command)
        return subprocess.CompletedProcess(command, 1, "", "Permission denied")

    monkeypatch.setattr(schedules, "_launchctl", unavailable)
    with pytest.raises(RuntimeError, match="Cannot determine loaded state"):
        schedules.restart_schedules(project, tmp_path / "logs", agents)
    assert all(command[0] == "print" for command in calls)
    assert {label: (agents / f"{label}.plist").read_bytes() for label in schedules.LABELS} == originals


def test_loaded_job_without_recoverable_definition_is_not_unloaded(tmp_path, monkeypatch):
    project, agents, _, active = setup_project(tmp_path)
    (agents / f"{schedules.LABELS[0]}.plist").unlink()
    launchctl = FakeLaunchctl(active)
    monkeypatch.setattr(schedules, "_launchctl", launchctl)

    with pytest.raises(RuntimeError, match="definition is missing"):
        schedules.restart_schedules(project, tmp_path / "logs", agents)
    assert launchctl.active == active
    assert all(command[0] == "print" for command in launchctl.calls)


def test_failed_bootstrap_that_did_register_is_reconciled_before_restore(tmp_path, monkeypatch):
    project, agents, originals, active = setup_project(tmp_path)
    launchctl = FakeLaunchctl(active, fail_bootstraps=[2], partial_failures=[2])
    monkeypatch.setattr(schedules, "_launchctl", launchctl)

    with pytest.raises(RuntimeError, match="restored"):
        schedules.restart_schedules(project, tmp_path / "logs", agents)

    assert launchctl.active == active
    assert {label: (agents / f"{label}.plist").read_bytes() for label in schedules.LABELS} == originals


def test_invalid_original_loaded_definition_is_rejected_before_unload(tmp_path, monkeypatch):
    project, agents, _, active = setup_project(tmp_path)
    (agents / f"{schedules.LABELS[0]}.plist").write_bytes(b"corrupt old plist")
    launchctl = FakeLaunchctl(active)
    monkeypatch.setattr(schedules, "_launchctl", launchctl)

    with pytest.raises(ValueError, match="invalid original plist"):
        schedules.restart_schedules(project, tmp_path / "logs", agents)

    assert launchctl.active == active
    assert all(command[0] == "print" for command in launchctl.calls)


@pytest.mark.parametrize("failed_call", [None, 1])
def test_cli_reports_reload_or_recovered_failure(tmp_path, monkeypatch, capsys, failed_call):
    project, agents, _, active = setup_project(tmp_path)
    launchctl = FakeLaunchctl(active, fail_bootstraps=[] if failed_call is None else [failed_call])
    monkeypatch.setattr(schedules, "_launchctl", launchctl)
    monkeypatch.setattr(
        schedules.sys,
        "argv",
        ["restart_schedules.py", "--project-root", str(project), "--log-dir", str(tmp_path / "logs"), "--agents-dir", str(agents)],
    )

    assert schedules.main() == (0 if failed_call is None else 1)
    result = capsys.readouterr()
    error = result.err
    if failed_call is not None:
        assert "loaded/unloaded state restored" in error
        assert "previous live parameters were not verified" in error
        assert "Backups:" in error
        assert launchctl.active == active
    else:
        assert error == ""
        assert "Both schedules are registered" in result.out
        assert "RunAtLoad results" in result.out


def test_interrupted_reload_restores_registered_state(tmp_path, monkeypatch):
    project, agents, originals, active = setup_project(tmp_path)
    launchctl = FakeLaunchctl(active)

    def interrupt_after_registration(*command):
        result = launchctl(*command)
        if command[0] == "bootstrap" and launchctl.bootstrap_count == 2:
            raise KeyboardInterrupt()
        return result

    monkeypatch.setattr(schedules, "_launchctl", interrupt_after_registration)
    with pytest.raises(RuntimeError, match="restored"):
        schedules.restart_schedules(project, tmp_path / "logs", agents)
    assert launchctl.active == active
    assert {label: (agents / f"{label}.plist").read_bytes() for label in schedules.LABELS} == originals
