#!/usr/bin/env python3
"""Run AstroTops validation, export, and grouped regressions.

``godot_toolchain`` owns the pinned editor and Android-template lifecycle.
The feature inventory owns group coverage and source-file ownership. Each test
group runs in an isolated child of the caller's --temporary-root; rendered tests use a real Godot
OpenGL window (under Xvfb on Linux). The runner atomically updates the affected
group, preserves only still-applicable passing groups, recalculates the overall
result, and leaves compact assertion differences in both the console and
bounded ``.test-results/evidence`` logs.
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import io
import json
import os
import pathlib
import platform
import runpy
import shutil
import subprocess
import sys
import tempfile
import time
import zipfile
from datetime import UTC, datetime
from functools import partial
from unittest.mock import DEFAULT, Mock, patch
from uuid import uuid4

_SCRIPT_DIRECTORY = pathlib.Path(__file__).resolve().parent
if str(_SCRIPT_DIRECTORY) not in sys.path:
    sys.path.insert(0, str(_SCRIPT_DIRECTORY))

from build_board_module import build_board_module  # noqa: E402
from godot_toolchain import (  # noqa: E402
    GODOT_TEMPLATE_IDENTIFIER,
    GODOT_VERSION,
    _create_cache_staging,
    _prune_version_cache,
    _sha256,
    android_build_template_ready,
    bootstrap_godot_imports,
    export_debug_project,
    godot_version,
    install_android_build_template,
    provision_android_source_template,
    provision_godot,
    resolve_godot,
    validate_android_build,
    validate_godot_project,
)
from result_records import (  # noqa: E402
    GROUP_SCHEMA,
    RESULT_SCHEMA,
    ResultStore,
    android_deploy_result,
    group_fingerprint,
    record_completed_android_export,
    require_current_android_export,
    resolve_artifact_identity,
    resolve_source_identity,
)
from result_records import main as record_result_command  # noqa: E402
from write_check_results import (  # noqa: E402
    CHECK_CONTEXT_ENV,
    CHECK_CONTEXT_SCHEMA,
    CurrentCheckResults,
    add_result_arguments,
    check_result_context,
    describe_result_contract,
    read_build_check_summary,
    result_path,
    run_recorded_check,
    select_build_check_summaries,
    write_result,
)

INVENTORY_SCHEMA = "astrotops-test-inventory.v1"
GODOT_RESULT_PREFIX = "ASTROTOPS_TEST_RESULT="


def load_inventory(
    repo_root: pathlib.Path,
) -> tuple[dict[str, object], list[dict[str, object]]]:
    """Load the feature map and reject missing groups or unowned test inputs."""

    path = repo_root / "docs" / "feature-acceptance.json"
    document = json.loads(path.read_text(encoding="utf-8"))
    inventory = document.get("testInventory")
    if not isinstance(inventory, dict) or inventory.get("schema") != INVENTORY_SCHEMA:
        raise ValueError(
            "docs/feature-acceptance.json has no supported test inventory."
        )
    groups = inventory.get("groups")
    owners = inventory.get("fileOwners")
    check_inputs = inventory.get("checkInputs")
    requirements = document.get("requirements")
    if not isinstance(groups, list) or not groups:
        raise ValueError("The test inventory must declare groups.")
    if not isinstance(owners, dict) or not owners:
        raise ValueError("The test inventory must map source files to groups.")
    if not isinstance(check_inputs, list) or not all(isinstance(path, str) and path in owners for path in check_inputs):
        raise ValueError("The test inventory must identify owned check-only inputs.")
    if not isinstance(requirements, list) or not requirements:
        raise ValueError("The feature map must declare acceptance requirements.")
    validated_groups: list[dict[str, object]] = []
    group_ids: list[str] = []
    for item in groups:
        if not isinstance(item, dict) or not isinstance(item.get("id"), str):
            raise ValueError("Every test group needs one unique string id.")
        validated_groups.append(item)
        group_ids.append(item["id"])
    if len(set(group_ids)) != len(group_ids):
        raise ValueError("Every test group needs one unique id.")
    for item in validated_groups:
        if item.get("mode") not in ("headless", "rendered", "python"):
            raise ValueError(f"Test group {item.get('id')!r} has an unsupported mode.")
    declared = set(group_ids)
    for relative, selected in owners.items():
        if not isinstance(relative, str) or not (repo_root / relative).is_file():
            raise ValueError(f"Inventoried source file is missing: {relative}")
        if (
            not isinstance(selected, list)
            or not selected
            or not set(selected) <= declared
        ):
            raise ValueError(
                f"Inventoried source file has invalid group owners: {relative}"
            )
    covered: set[str] = set()
    for requirement in requirements:
        if not isinstance(requirement, dict) or not requirement.get("id"):
            raise ValueError("Every feature requirement needs an id.")
        selected = requirement.get("groups")
        observations = requirement.get("observations")
        if (
            not isinstance(selected, list)
            or not selected
            or not set(selected) <= declared
        ):
            raise ValueError(f"Requirement {requirement.get('id')} has invalid groups.")
        if not isinstance(observations, list) or not observations:
            raise ValueError(
                f"Requirement {requirement.get('id')} has no observable tests."
            )
        covered.update(selected)
    if covered != declared:
        raise ValueError(f"Feature coverage omits groups: {sorted(declared - covered)}")
    return inventory, validated_groups


def portable_command(
    command: list[str],
    godot: pathlib.Path,
    repo_root: pathlib.Path,
    temporary: str,
    group_evidence: pathlib.Path,
) -> list[str]:
    """Remove host-specific executable paths from tracked result records."""

    rendered: list[str] = []
    for item in command:
        if pathlib.Path(item) == godot:
            rendered.append("{godot}")
        elif pathlib.Path(item).name.lower() in ("xvfb-run", "xvfb-run.exe"):
            rendered.append("{xvfb-run}")
        elif item == str(repo_root):
            rendered.append("{repo}")
        elif item == temporary:
            rendered.append("{temp}")
        elif item == str(group_evidence):
            rendered.append("{evidence}")
        else:
            rendered.append(item)
    return rendered


def decoded_output(value: str | bytes | None) -> str:
    """Normalize subprocess timeout output without losing useful diagnostics."""

    if value is None:
        return ""
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return value


def parse_godot_result(stdout: str) -> dict[str, object]:
    for line in reversed(stdout.splitlines()):
        if line.startswith(GODOT_RESULT_PREFIX):
            value = json.loads(line.removeprefix(GODOT_RESULT_PREFIX))
            if not isinstance(value, dict):
                break
            return value
    raise ValueError("Godot did not emit a structured test result.")


def deployment_lifecycle_payload(temporary_root: pathlib.Path) -> dict[str, object]:
    """Exercise deployment resumption without contacting or modifying a device."""

    fake_repo = temporary_root / "repo"
    artifact = fake_repo / "build" / "artifacts" / "android" / "AstroTops.apk"
    artifact.parent.mkdir(parents=True)
    artifact.write_bytes(b"qualified-astrotops-apk")
    (fake_repo / "project.godot").write_text("config_version=5\n", encoding="utf-8")
    for command in (["git", "init", "--quiet", str(fake_repo)], ["git", "-C", str(fake_repo), "add", "project.godot"],
                    ["git", "-C", str(fake_repo), "-c", "user.name=AstroTops Tests", "-c", "user.email=tests@astrotops.invalid",
                     "-c", "commit.gpgsign=false", "commit", "--quiet", "-m", "Source fixture"]):
        completed = subprocess.run(command, check=False, capture_output=True, text=True)
        assert completed.returncode == 0, (command, completed.returncode, completed.stdout or "<absent>", completed.stderr or "<absent>")
    source_before_export = resolve_source_identity(fake_repo)
    try:
        require_current_android_export(fake_repo, artifact, "android-apk")
    except ValueError:
        missing_export_record = True
    else:
        missing_export_record = False
    record_completed_android_export(fake_repo, artifact, source_before_export)
    expected_hash = hashlib.sha256(artifact.read_bytes()).hexdigest()
    device = "192.0.2.10:12345"
    package = "com.ceratopscode.astrotops"
    activity = package + "/com.godot.game.GodotAppLauncher"
    remote_path = "/data/app/~~probe/com.ceratopscode.astrotops-probe/base.apk"
    failures: list[dict[str, object]] = []
    observations: list[dict[str, object]] = []
    assertions = 0

    def portable(value: object) -> object:
        """Render assertion evidence as JSON without this run's scratch path."""

        if isinstance(value, bytes):
            return {"bytesHex": value.hex()}
        if isinstance(value, str):
            return value.replace(str(temporary_root), "{temp}")
        if isinstance(value, list):
            return [portable(item) for item in value]
        if isinstance(value, tuple):
            return [portable(item) for item in value]
        if isinstance(value, dict):
            return {str(key): portable(item) for key, item in value.items()}
        return value

    def check(identifier: str, expected: object, actual: object) -> None:
        nonlocal assertions
        assertions += 1
        observations.append({"id": identifier, "actual": portable(actual)})
        if actual != expected:
            failures.append(
                {
                    "id": identifier,
                    "expected": portable(expected),
                    "actual": portable(actual),
                }
            )

    class FakeAdb:
        def __init__(
            self,
            installed_hash: str | None,
            connect_output: str,
            connected_device: str | None = device,
        ) -> None:
            self.installed_hash = installed_hash
            self.connect_output = connect_output
            self.connected_device = connected_device
            self.connects = 0
            self.installs = 0
            self.launches = 0

        def __call__(self, arguments: list[str]) -> subprocess.CompletedProcess[str]:
            if arguments[1:] == ["devices"]:
                row = f"{self.connected_device}\tdevice\n" if self.connected_device else ""
                return subprocess.CompletedProcess(
                    arguments, 0, f"List of devices attached\n{row}", ""
                )
            if arguments[1:2] == ["connect"]:
                self.connects += 1
                if "connected to" in self.connect_output.lower():
                    self.connected_device = arguments[2]
                return subprocess.CompletedProcess(
                    arguments, 0, self.connect_output + "\n", ""
                )
            if arguments[-3:] == ["pm", "path", package]:
                output = f"package:{remote_path}\n" if self.installed_hash else ""
                return subprocess.CompletedProcess(arguments, 0, output, "")
            if len(arguments) >= 2 and arguments[-2] == "sha256sum":
                output = f"{self.installed_hash}  {remote_path}\n"
                return subprocess.CompletedProcess(arguments, 0, output, "")
            if "install" in arguments:
                self.installs += 1
                self.installed_hash = expected_hash
                return subprocess.CompletedProcess(arguments, 0, "Success\n", "")
            if arguments[-5:-2] == ["am", "start", "-W"]:
                self.launches += 1
                return subprocess.CompletedProcess(arguments, 0, "Status: ok\n", "")
            return subprocess.CompletedProcess(
                arguments, 97, "", "unexpected fake ADB command"
            )

    check("missing-export-record-blocks", True, missing_export_record)
    exact = FakeAdb(expected_hash, f"connected to {device}")
    exact_receipt = android_deploy_result(
        fake_repo,
        adb_executable="adb",
        device=device,
        package=package,
        activity=activity,
        artifact=artifact,
        artifact_type="android-apk",
        run=exact,
    )
    check("connected-serial-skips-connect", 0, exact.connects)
    check("exact-apk-skips-install", 0, exact.installs)
    check("exact-apk-launches", 1, exact.launches)
    check(
        "deployment-receipt-schema",
        "ceratops-deployment-result.v1",
        exact_receipt.get("schema"),
    )
    descriptor = exact_receipt.get("artifact")
    check(
        "deployment-receipt-hash",
        expected_hash,
        descriptor.get("sha256") if isinstance(descriptor, dict) else None,
    )

    changed = FakeAdb("0" * 64, f"already connected to {device}")
    android_deploy_result(
        fake_repo,
        adb_executable="adb",
        device=device,
        package=package,
        activity=activity,
        artifact=artifact,
        artifact_type="android-apk",
        run=changed,
    )
    check("changed-apk-installs-once", 1, changed.installs)
    check("installed-apk-is-verified", expected_hash, changed.installed_hash)

    usb_device = "R9ZY508NZWM"
    usb = FakeAdb(expected_hash, "", connected_device=usb_device)
    usb_receipt = android_deploy_result(
        fake_repo,
        adb_executable="adb",
        device=usb_device,
        package=package,
        activity=activity,
        artifact=artifact,
        artifact_type="android-apk",
        run=usb,
    )
    check("usb-serial-skips-connect", 0, usb.connects)
    check("usb-serial-remains-target", usb_device, usb_receipt.get("target"))

    mdns_device = "adb-R9ZY508NZWM-probe._adb-tls-connect._tcp"
    mdns = FakeAdb(expected_hash, "", connected_device=mdns_device)
    mdns_receipt = android_deploy_result(
        fake_repo,
        adb_executable="adb",
        device=mdns_device,
        package=package,
        activity=activity,
        artifact=artifact,
        artifact_type="android-apk",
        run=mdns,
    )
    check("mdns-serial-skips-connect", 0, mdns.connects)
    check("mdns-serial-remains-target", mdns_device, mdns_receipt.get("target"))

    network = FakeAdb(None, f"connected to {device}", connected_device=None)
    android_deploy_result(
        fake_repo,
        adb_executable="adb",
        device=device,
        package=package,
        activity=activity,
        artifact=artifact,
        artifact_type="android-apk",
        run=network,
    )
    check("network-endpoint-connects", 1, network.connects)

    false_success = FakeAdb(
        expected_hash,
        f"cannot connect to {device}",
        connected_device=None,
    )
    try:
        android_deploy_result(
            fake_repo,
            adb_executable="adb",
            device=device,
            package=package,
            activity=activity,
            artifact=artifact,
            artifact_type="android-apk",
            run=false_success,
        )
    except ValueError as error:
        connection_error = "did not establish" in str(error)
    else:
        connection_error = False
    check("false-success-connect-is-rejected", True, connection_error)
    original = record_completed_android_export(fake_repo, artifact, source_before_export)
    check("export-repeat-keeps-original-identity", original["result_id"],
          record_completed_android_export(fake_repo, artifact, source_before_export)["result_id"])
    original_bytes = artifact.read_bytes()
    artifact.write_bytes(b"unrecorded-apk")
    blocked = FakeAdb(None, "")
    try:
        android_deploy_result(fake_repo, adb_executable="adb", device=device, package=package,
                              activity=activity, artifact=artifact, artifact_type="android-apk", run=blocked)
    except ValueError:
        changed_apk_blocked = True
    else:
        changed_apk_blocked = False
    check("changed-apk-blocks-before-device-effects", (True, 0, 0), (changed_apk_blocked, blocked.installs, blocked.launches))
    artifact.write_bytes(original_bytes)
    project = fake_repo / "project.godot"
    source_bytes = project.read_bytes()
    project.write_bytes(source_bytes + b"changed-source\n")
    for operation in (lambda: require_current_android_export(fake_repo, artifact, "android-apk"),
                      lambda: record_completed_android_export(fake_repo, artifact, source_before_export)):
        try:
            operation()
        except ValueError:
            source_change_blocked = True
        else:
            source_change_blocked = False
        check("changed-source-cannot-install-or-publish", True, source_change_blocked)
    project.write_bytes(source_bytes)
    save_record = CurrentCheckResults.put
    replace_file = os.replace
    for after in (False, True):
        artifact.write_bytes(original_bytes + str(after).encode())

        def interrupt_record(source: object, target: object, *arguments: object, after: bool = after) -> None:
            if after:
                if isinstance(source, CurrentCheckResults):
                    save_record(source, target, *arguments)  # type: ignore[arg-type]
                else:
                    replace_file(source, target)  # type: ignore[arg-type]
            raise OSError("export record interrupted")

        try:
            with patch.object(CurrentCheckResults, "put", interrupt_record):
                record_completed_android_export(fake_repo, artifact, source_before_export)
        except OSError:
            interrupted_record = True
        else:
            interrupted_record = False
        check("export-record-interruption-reported", True, interrupted_record)
        recovered = record_completed_android_export(fake_repo, artifact, source_before_export)
        check("export-record-retry-keeps-complete-identity", recovered["result_id"],
              record_completed_android_export(fake_repo, artifact, source_before_export)["result_id"])
        check("export-record-retry-matches-actual-bytes", hashlib.sha256(artifact.read_bytes()).hexdigest(),
              require_current_android_export(fake_repo, artifact, "android-apk")["sha256"])
    artifact.write_bytes(original_bytes)
    record_completed_android_export(fake_repo, artifact, source_before_export)

    # Tagged summaries use the current member/bundle folders. No package bytes
    # or other checkout history are needed to recover their saved check outcomes.
    expected_tags = []
    for key in ("members/packages/astrotops-android-apk", "bundles/astrotops"):
        tag = key + "/0.1.0a1"
        directory = fake_repo / ".ceratops/build" / key / "0.1.0a1" / "android"
        directory.mkdir(parents=True)
        summary = {"schema": "ceratops-check-summary.v1", "inputGroups": {}, "checkGroups": {},
                   "checks": [{"kind": "test", "id": "delivery-lifecycle", "status": "passed", "result_id": "saved-pass"}]}
        summary_bytes = json.dumps(summary).encode()
        summary_path = directory / "check_summary.json"
        summary_path.write_bytes(summary_bytes)
        receipt_path = directory / "build_receipt.json"
        receipt = {"schema": "ceratops-build-result.v4", "status": "passed", "tag": tag,
                   "identity": {"storageKey": key, "version": "0.1.0a1", "target": "android"},
                   "receiptPath": receipt_path.relative_to(fake_repo).as_posix(),
                   "committedResultPaths": [summary_path.relative_to(fake_repo).as_posix()],
                   "checkSummary": {"root": "git", "path": summary_path.relative_to(fake_repo).as_posix(),
                                    "size": len(summary_bytes), "sha256": hashlib.sha256(summary_bytes).hexdigest()}}
        receipt_path.write_text(json.dumps(receipt), encoding="utf-8")
        for arguments in (["add", ".ceratops/build"], ["-c", "user.name=AstroTops Tests", "-c", "user.email=tests@astrotops.invalid",
                          "-c", "commit.gpgsign=false", "commit", "--quiet", "-m", "Completed build fixture"], ["tag", tag]):
            completed = subprocess.run(["git", "-C", str(fake_repo), *arguments], capture_output=True, text=True, check=False)
            assert completed.returncode == 0, (arguments, completed.stdout, completed.stderr)
        expected_tags.append(tag)
        saved = read_build_check_summary(fake_repo, tag, receipt_path.relative_to(fake_repo).as_posix())
        check("current-build-summary-preserves-pass", summary, saved["summary"])
    summaries = select_build_check_summaries(fake_repo, target="android")
    check("current-member-and-bundle-history", sorted(expected_tags), sorted(item["tag"] for item in summaries))
    with patch.dict(os.environ, {"GITHUB_ACTIONS": "false"}):
        check("beta-reads-local-alpha-check-summaries", summaries,
              select_build_check_summaries(fake_repo, qualification_level="beta"))
    for level in ("rc", "final"):
        check(f"{level}-does-not-read-alpha-check-summaries", [],
              select_build_check_summaries(fake_repo, qualification_level=level))
    template = runpy.run_path(str(_SCRIPT_DIRECTORY / "write_check_results.py"))
    template_summaries = template["select_build_check_summaries"](fake_repo, target="android")
    check("generated-writer-reads-current-build-summaries", summaries, template_summaries)

    import_calls: list[tuple[list[str], dict[str, object]]] = []

    def fake_import_run(
        command: list[str], **kwargs: object
    ) -> subprocess.CompletedProcess[str]:
        import_calls.append((command, kwargs))
        return subprocess.CompletedProcess(command, 0, "Imported project assets.\n", "")

    fake_godot = temporary_root / "godot"
    bootstrap_godot_imports(fake_repo, fake_godot, run=fake_import_run)
    check(
        "runner-import-command",
        [str(fake_godot), "--headless", "--path", str(fake_repo), "--import"],
        import_calls[0][0],
    )
    check(
        "runner-import-working-directory",
        str(fake_repo),
        str(import_calls[0][1].get("cwd")),
    )

    fake_archive = temporary_root / "godot-runtime.zip"
    fake_members = ["godot-test", "godot-test-helper"]
    with zipfile.ZipFile(
        fake_archive, "w", compression=zipfile.ZIP_DEFLATED
    ) as archive:
        archive.writestr(fake_members[0], b"pinned-godot-runtime")
        archive.writestr(fake_members[1], b"pinned-godot-helper")
    fake_spec: dict[str, object] = {
        "url": "https://example.invalid/godot.zip",
        "sha256": _sha256(fake_archive),
        "size": fake_archive.stat().st_size,
        "members": fake_members,
        "executable": fake_members[0],
    }
    download_count = 0

    def fake_download(_url: str, destination: pathlib.Path) -> None:
        nonlocal download_count
        download_count += 1
        shutil.copyfile(fake_archive, destination)

    def fake_version(_executable: pathlib.Path) -> str:
        return GODOT_VERSION + ".stable.test"

    fake_cache = temporary_root / "tool-cache" / "godot"
    fake_cache.mkdir(parents=True)
    removable_staging = _create_cache_staging(fake_cache)
    (removable_staging / "probe").write_bytes(b"probe")
    shutil.rmtree(removable_staging)
    check("godot-cache-staging-is-removable", False, removable_staging.exists())
    provisioned = provision_godot(
        cache_root=fake_cache,
        spec=fake_spec,
        download=fake_download,
        version_probe=fake_version,
    )
    check("godot-provision-downloads-once", 1, download_count)
    check("godot-provisioned-runtime-exists", True, provisioned.is_file())
    reused = provision_godot(
        cache_root=fake_cache,
        spec=fake_spec,
        download=fake_download,
        version_probe=fake_version,
    )
    check("godot-valid-cache-is-reused", 1, download_count)
    check("godot-cache-path-is-stable", str(provisioned), str(reused))
    provisioned.write_bytes(b"tampered")
    repaired = provision_godot(
        cache_root=fake_cache,
        spec=fake_spec,
        download=fake_download,
        version_probe=fake_version,
    )
    check("godot-tampered-cache-is-repaired", 2, download_count)
    check(
        "godot-repair-restores-runtime",
        "pinned-godot-runtime",
        repaired.read_bytes().decode("ascii"),
    )

    bad_spec = dict(fake_spec)
    bad_spec["sha256"] = "0" * 64
    try:
        provision_godot(
            cache_root=temporary_root / "bad-tool-cache" / "godot",
            spec=bad_spec,
            download=fake_download,
            version_probe=fake_version,
        )
    except RuntimeError as error:
        checksum_rejected = "integrity check failed" in str(error)
    else:
        checksum_rejected = False
    check("godot-bad-archive-is-rejected", True, checksum_rejected)

    for index, version in enumerate(("4.6.1", "4.6.2", "4.6.3"), start=1):
        predecessor = fake_cache / version
        predecessor.mkdir()
        os.utime(predecessor, (float(index), float(index)))
    _prune_version_cache(fake_cache, GODOT_VERSION)
    retained_versions = sorted(
        path.name
        for path in fake_cache.iterdir()
        if path.is_dir() and not path.name.startswith(".")
    )
    check(
        "godot-cache-retention-is-bounded",
        ["4.6.2", "4.6.3", GODOT_VERSION],
        retained_versions,
    )

    resolved = resolve_godot(
        None,
        environ={},
        which=lambda _name: None,
        provision=lambda: repaired,
        version_probe=fake_version,
    )
    check("godot-missing-path-self-provisions", str(repaired), str(resolved))
    mismatched = temporary_root / "godot-4.6"
    mismatched.write_bytes(b"older-godot-runtime")

    def resolver_version(executable: pathlib.Path) -> str:
        if executable == mismatched:
            return "4.6.0.stable.test"
        return fake_version(executable)

    resolved_from_mismatch = resolve_godot(
        None,
        environ={},
        which=lambda name: str(mismatched) if name == "godot" else None,
        provision=lambda: repaired,
        version_probe=resolver_version,
    )
    check(
        "godot-mismatched-path-self-provisions",
        str(repaired),
        str(resolved_from_mismatch),
    )
    prerelease = temporary_root / "godot-4.7.2-rc1"
    prerelease.write_bytes(b"prerelease-godot-runtime")

    def prerelease_version(executable: pathlib.Path) -> str:
        if executable == prerelease:
            return GODOT_VERSION + ".rc1.official"
        return fake_version(executable)

    resolved_from_prerelease = resolve_godot(
        None,
        environ={},
        which=lambda name: str(prerelease) if name == "godot" else None,
        provision=lambda: repaired,
        version_probe=prerelease_version,
    )
    check(
        "godot-prerelease-path-self-provisions",
        str(repaired),
        str(resolved_from_prerelease),
    )

    fake_android_archive = temporary_root / "android-source.zip"
    with zipfile.ZipFile(
        fake_android_archive, "w", compression=zipfile.ZIP_DEFLATED
    ) as archive:
        archive.writestr("build.gradle", b"// pinned fake Android template\n")
        archive.writestr("gradlew", b"#!/bin/sh\n")
        archive.writestr("gradlew.bat", b"@echo off\r\n")
    fake_android_spec: dict[str, object] = {
        "url": "https://example.invalid/export-templates.tpz",
        "member": "templates/android_source.zip",
        "filename": "android_source.zip",
        "sha256": _sha256(fake_android_archive),
        "size": fake_android_archive.stat().st_size,
    }
    android_download_count = 0

    def fake_android_download(
        _url: str, _member: str, destination: pathlib.Path
    ) -> None:
        nonlocal android_download_count
        android_download_count += 1
        shutil.copyfile(fake_android_archive, destination)

    fake_android_cache = temporary_root / "tool-cache" / "android-template"
    android_source = provision_android_source_template(
        cache_root=fake_android_cache,
        spec=fake_android_spec,
        environ={},
        installed_candidates=[],
        download=fake_android_download,
    )
    check("android-source-downloads-once", 1, android_download_count)
    reused_android_source = provision_android_source_template(
        cache_root=fake_android_cache,
        spec=fake_android_spec,
        environ={},
        installed_candidates=[],
        download=fake_android_download,
    )
    check("android-source-cache-is-reused", 1, android_download_count)
    check(
        "android-source-cache-path-is-stable",
        str(android_source),
        str(reused_android_source),
    )
    android_source.write_bytes(b"tampered")
    repaired_android_source = provision_android_source_template(
        cache_root=fake_android_cache,
        spec=fake_android_spec,
        environ={},
        installed_candidates=[],
        download=fake_android_download,
    )
    check("android-source-tamper-is-repaired", 2, android_download_count)

    template_repo = temporary_root / "template-repo"
    template_repo.mkdir()
    installed_template = install_android_build_template(
        template_repo, repaired_android_source
    )
    check("android-project-template-is-installed", True, installed_template.is_dir())
    check(
        "android-project-template-version",
        GODOT_TEMPLATE_IDENTIFIER,
        (template_repo / "android" / ".build_version")
        .read_text(encoding="utf-8")
        .strip(),
    )
    check(
        "android-project-template-is-reused",
        str(installed_template),
        str(install_android_build_template(template_repo, repaired_android_source)),
    )
    conflict_repo = temporary_root / "template-conflict-repo"
    (conflict_repo / "android").mkdir(parents=True)
    custom_file = conflict_repo / "android" / "custom.txt"
    custom_file.write_text("preserve me\n", encoding="utf-8", newline="\n")
    try:
        install_android_build_template(conflict_repo, repaired_android_source)
    except RuntimeError as error:
        conflict_preserved = "preserved" in str(error) and custom_file.is_file()
    else:
        conflict_preserved = False
    check("android-project-template-conflict-is-preserved", True, conflict_preserved)

    fake_java_home = temporary_root / "jdk"
    (fake_java_home / "bin").mkdir(parents=True)
    (fake_java_home / "bin" / "java").write_bytes(b"fake-java")
    (fake_java_home / "bin" / "java.exe").write_bytes(b"fake-java")
    fake_android_sdk = temporary_root / "android-sdk"
    (fake_android_sdk / "build-tools").mkdir(parents=True)
    (fake_android_sdk / "platforms").mkdir()
    fake_android_environment = {
        "ANDROID_HOME": str(fake_android_sdk),
        "COMSPEC": "cmd.exe",
        "JAVA_HOME": str(fake_java_home),
        "PATH": "",
    }
    operation_calls: list[list[str]] = []
    operation_contexts: list[dict[str, object]] = []

    def fake_godot_run(
        command: list[str], **kwargs: object
    ) -> subprocess.CompletedProcess[str]:
        operation_calls.append(command)
        operation_contexts.append(kwargs)
        if "--export-debug" in command:
            pathlib.Path(command[-1]).write_bytes(b"debug-apk")
        return subprocess.CompletedProcess(command, 0, "", "")

    operation_console = temporary_root / "Godot_test_console.exe"
    operation_console.write_bytes(b"fake-console-runtime")
    operation_worker = temporary_root / "Godot_test.exe"
    operation_worker.write_bytes(b"fake-non-console-runtime")
    validate_godot_project(fake_repo, operation_console, run=fake_godot_run)
    check(
        "godot-project-validation-command",
        [
            str(operation_worker),
            "--headless",
            "--editor",
            "--path",
            str(fake_repo),
            "--quit",
        ],
        operation_calls[0],
    )
    exported = export_debug_project(
        fake_repo,
        operation_console,
        pathlib.Path("build/artifacts/android/provisioned.apk"),
        run=fake_godot_run,
        template_provider=lambda: repaired_android_source,
        board_builder=lambda _root: None,
    )
    check(
        "godot-export-installs-android-template",
        True,
        android_build_template_ready(fake_repo),
    )
    check(
        "godot-export-produces-artifact",
        "debug-apk",
        exported.read_bytes().decode("ascii"),
    )
    allocated = fake_repo / ".git/ceratops/artifacts/worktrees/primary/_in-test/android"
    allocated.mkdir(parents=True)
    report = temporary_root / "build-report.json"
    filename = "AstroTops-0.1.0b1.apk"
    arguments = ["result_records.py", "build-result", "--version", "0.1.0b1",
                 "--output-directory", str(allocated), "--receipt-file", str(report)]
    with (patch("result_records.__file__", str(fake_repo / "scripts/result_records.py")),
          patch("godot_toolchain.resolve_godot", return_value=operation_console),
          patch("godot_toolchain.export_debug_project", side_effect=partial(export_debug_project,
                run=fake_godot_run, template_provider=Mock(return_value=repaired_android_source), board_builder=Mock())),
          patch.object(sys, "argv", arguments), contextlib.redirect_stdout(io.StringIO())):
        for _ in range(2):
            check("allocated-export-exits-successfully", 0, record_result_command())
            check("allocated-apk", b"debug-apk", (allocated / filename).read_bytes())
            check("allocated-build-result",
                  {"schema": "ceratops-builder-output", "status": "passed", "installationArtifactPath": filename,
                   "artifacts": [{"type": "android-apk", "path": filename}]},
                  json.loads(report.read_text(encoding="utf-8")))
        report.unlink()
        with patch("godot_toolchain.export_debug_project", side_effect=RuntimeError("interrupted export")), contextlib.redirect_stderr(io.StringIO()):
            check("interrupted-export-stops", 1, record_result_command())
        check("interrupted-export-has-no-receipt", False, report.exists())
        check("fresh-export-after-interruption", 0, record_result_command())
    installed = allocated / filename
    installed.write_bytes(original_bytes)
    with (patch("result_records.require_current_android_export", side_effect=AssertionError("unexpected checkout lookup")),
          patch("result_records.android_deploy_result", wraps=partial(android_deploy_result, run=exact)),
          patch.object(sys, "argv", ["result_records.py", "android-deploy", "--adb-executable", "adb",
                       "--device", device, "--package", package, "--activity", activity, "--type", "android-apk",
                       "--accepted-artifacts", json.dumps({"deliverables.packages.astrotops-android-apk": [str(installed)]})]),
          contextlib.redirect_stdout(io.StringIO())):
        check("install-from-accepted-apk", 0, record_result_command())
    export_index = next(
        index
        for index, command in enumerate(operation_calls)
        if "--export-debug" in command
    )
    export_call = operation_calls[export_index]
    export_context = operation_contexts[export_index]
    check(
        "godot-export-uses-non-console-worker",
        str(operation_worker),
        export_call[0],
    )
    check(
        "godot-export-uses-file-backed-capture",
        True,
        not export_context.get("capture_output", False)
        and export_context.get("stdout") not in (None, subprocess.PIPE)
        and export_context.get("stderr") not in (None, subprocess.PIPE),
    )
    validation_start = len(operation_calls)
    validate_android_build(
        fake_repo,
        repaired,
        temporary_root=temporary_root,
        run=fake_godot_run,
        template_provider=lambda: repaired_android_source,
        environ=fake_android_environment,
        board_builder=lambda _root: None,
    )
    validation_calls = operation_calls[validation_start:]
    check(
        "android-validation-exports-debug-build",
        True,
        any("--export-debug" in command for command in validation_calls),
    )
    check(
        "android-validation-runs-gradle-lint",
        True,
        bool(validation_calls and "lint" in validation_calls[-1]),
    )
    check(
        "android-validation-gradle-working-directory",
        str(fake_repo / "android" / "build"),
        str(operation_contexts[-1].get("cwd")),
    )
    check(
        "android-validation-cleans-temporary-apk",
        False,
        (
            fake_repo
            / "build"
            / "artifacts"
            / "android"
            / ".validation"
            / "AstroTops.apk"
        ).exists(),
    )
    calls_before_missing_jdk = len(operation_calls)
    try:
        validate_android_build(
            fake_repo,
            repaired,
            temporary_root=temporary_root,
            run=fake_godot_run,
            template_provider=lambda: repaired_android_source,
            environ={"ANDROID_HOME": str(fake_android_sdk), "PATH": ""},
            board_builder=lambda _root: None,
        )
    except RuntimeError as error:
        missing_jdk_rejected = "requires a JDK" in str(error)
    else:
        missing_jdk_rejected = False
    check(
        "android-validation-rejects-missing-jdk-before-export",
        True,
        missing_jdk_rejected and len(operation_calls) == calls_before_missing_jdk,
    )

    sentinel = temporary_root / "caller-owned.txt"
    sentinel.write_text("preserve", encoding="utf-8")
    for boundary, outcomes in (
        ("before-parse", [KeyboardInterrupt()]),
        ("after-parse", [DEFAULT, KeyboardInterrupt()]),
        ("after-export", [DEFAULT, DEFAULT, KeyboardInterrupt()]),
    ):
        for repeat in range(2):
            try:
                validate_android_build(fake_repo, repaired, temporary_root=temporary_root,
                                       run=Mock(wraps=fake_godot_run, side_effect=outcomes),
                                       template_provider=Mock(return_value=repaired_android_source),
                                       environ=fake_android_environment, board_builder=Mock())
            except KeyboardInterrupt:
                pass
            else:
                raise AssertionError(f"Android interruption {boundary} was ignored")
            check(f"android-scratch-{boundary}-{repeat}", [], list(temporary_root.glob("astrotops-android-*")))
            check(f"android-caller-preserved-{boundary}-{repeat}", "preserve", sentinel.read_text(encoding="utf-8"))
    for candidate in (None, fake_repo, fake_repo / "absent"):
        request = argparse.Namespace(repo_root=fake_repo, prepare_godot=False, validate_project=False,
                                     validate_android_build=False, export_debug=None, temporary_root=candidate)
        with contextlib.redirect_stderr(io.StringIO()):
            try:
                execute_test_request(request, argparse.ArgumentParser(), [], None)
            except SystemExit as error:
                check("runner-rejects-invalid-task-root", 2, error.code)
            else:
                raise AssertionError("invalid task root reached gameplay execution")
    payload = {"group": "scratch-contract", "status": "passed", "assertions": 1,
               "failures": [], "observations": [], "evidence": []}
    for label, outcome in (("success", subprocess.CompletedProcess([], 0, GODOT_RESULT_PREFIX + json.dumps(payload), "")),
                           ("interrupted", KeyboardInterrupt())):
        for repeat in range(2):
            child = Mock(side_effect=[outcome])
            with patch("subprocess.run", child):
                try:
                    group_result = run_group(fake_repo, repaired, {"id": "scratch-contract", "mode": "headless"},
                                             "probe", {}, {}, fake_repo / ".test-results" / "evidence" / "scratch-probe",
                                             f"probe-{repeat}", None, temporary_root)
                    check(f"group-result-{label}-{repeat}", "passed", group_result["outcome"])
                except KeyboardInterrupt:
                    if label != "interrupted":
                        raise
            command = child.call_args.args[0]
            allocated = pathlib.Path(command[command.index("--temp-root") + 1])
            check(f"group-scratch-parent-{label}-{repeat}", str(temporary_root), str(allocated.parent))
            check(f"group-scratch-cleaned-{label}-{repeat}", False, allocated.exists())
            check(f"group-caller-preserved-{label}-{repeat}", "preserve", sentinel.read_text(encoding="utf-8"))

    checks_before_reuse = (current_result_lifecycle_checks(temporary_root)
                          + shared_result_protocol_checks(temporary_root)
                          + shared_current_attempt_checks(temporary_root))
    for identifier in checks_before_reuse:
        check(identifier, True, True)
    return {
        "group": "delivery-lifecycle",
        "status": "passed" if not failures else "failed",
        "assertions": assertions,
        "failures": failures,
        "observations": observations,
        "evidence": [],
    }



def current_result_lifecycle_checks(temporary_root: pathlib.Path) -> list[str]:
    """Exercise current outcomes, preserved identity and both replacement boundaries."""
    root = temporary_root / "current-results"
    root.mkdir()
    subprocess.run(["git", "init", "--quiet", str(root)], check=True, capture_output=True)
    product = root / "game.txt"
    product.write_text("current product", encoding="utf-8")
    fingerprint = group_fingerprint(root, "probe", ["game.txt"], {"runtime": "test"}, None)
    passed: dict[str, object] = {
        "id": "probe", "outcome": "passed", "fingerprint": fingerprint, "artifact": None,
        "source": {"commit": "original", "digest": "original-inputs"}, "runId": "original-execution",
        "finishedAt": 10, "checkVersion": "original-check", "schema": GROUP_SCHEMA, "qualificationLevel": "alpha",
    }
    store = CurrentCheckResults(root)
    target = {"os": "test", "architecture": "test"}
    kind = "astrotops-gameplay-group"
    store.put(kind, "probe", target, passed)
    with patch("write_check_results.os.replace", side_effect=AssertionError("single outcomes must append")):
        store.put(kind, "probe", target, passed)
    assert store.records(kind, target=target) == [passed]
    twice = reused_result(reused_result(passed, {"commit": "later"}), {"commit": "latest"})
    assert twice["source"] == passed["source"] and twice["originalRunId"] == passed["runId"]
    assert twice["checkVersion"] == passed["checkVersion"]
    assert twice["status"] == twice["outcome"] == "passed"
    assert twice["execution"] == "reused" and twice["exitCode"] == 0
    retained = CurrentCheckResults(root).records(kind, target=target)[0]
    with patch.dict(os.environ, {"GITHUB_ACTIONS": "false"}):
        assert applicable_group_pass(retained, fingerprint, None, "beta")
    assert not applicable_group_pass(retained, fingerprint, "other-artifact", "beta")
    assert not applicable_group_pass(retained, fingerprint, None, "rc")
    assert not applicable_group_pass(retained, fingerprint, None, "final")
    with patch.dict(os.environ, {"GITHUB_ACTIONS": "true"}):
        assert not applicable_group_pass(retained, fingerprint, None, "beta")
    assert applicable_group_pass({**passed, "qualificationLevel": "final"}, fingerprint, None, "beta")
    product.write_text("changed product", encoding="utf-8")
    changed = group_fingerprint(root, "probe", ["game.txt"], {"runtime": "test"}, None)
    assert not applicable_group_pass(passed, changed, None, "beta")
    assert not applicable_group_pass(passed, group_fingerprint(root, "probe", ["game.txt"], {"runtime": "different"}, None), None)
    for outcome in ("failed", "running"):
        store.put(kind, "probe", target, {**passed, "outcome": outcome})
        assert not applicable_group_pass(CurrentCheckResults(root).records(kind, target=target)[0], fingerprint, None, "beta")
    save_record = CurrentCheckResults.put
    for after in (False, True):
        store = CurrentCheckResults(root)
        store.put(kind, "probe", target, {**passed, "outcome": "running"})

        def interrupt_save(self, kind, check_id, target, record, after: bool = after) -> None:
            if after:
                save_record(self, kind, check_id, target, record)
            raise OSError("interrupted after replacement" if after else "interrupted before replacement")

        try:
            with patch.object(CurrentCheckResults, "put", interrupt_save):
                store.put(kind, "probe", target, passed)
        except OSError as error:
            assert "interrupted" in str(error)
        else:
            raise AssertionError("replacement interruption was not reported")
        fresh = CurrentCheckResults(root)
        assert next(item for item in fresh.records(kind, target=target) if item["id"] == "probe")["outcome"] == ("passed" if after else "running")
        fresh.put(kind, "probe", target, passed)
        assert not fresh.pending.exists()
        fresh.put(kind, "other", target, {**passed, "id": "other", "runId": "other-execution"})
        assert next(item for item in fresh.records(kind, target=target) if item["id"] == "probe")["runId"] == "original-execution"
    fresh.path.write_text("broken evidence\n", encoding="utf-8")
    try:
        CurrentCheckResults(root)
    except ValueError:
        pass
    else:
        raise AssertionError("malformed current outcomes were treated as reusable")
    assert fresh.path.read_text(encoding="utf-8") == "broken evidence\n"
    return ["results-reuse-keeps-original-work-and-check", "results-change-requires-new-execution",
            "results-newer-failure-or-interruption-blocks-pass", "results-replacement-interruptions-converge",
            "results-repeat-does-not-rewrite-accepted-outcome", "results-corruption-blocks-without-rewriting"]


def shared_result_protocol_checks(temporary_root: pathlib.Path) -> list[str]:
    """Interrupt the public final-file interface around each visible write effect."""
    root = temporary_root / "shared-results"
    root.mkdir()
    clean_environment = {key: value for key, value in os.environ.items() if key != CHECK_CONTEXT_ENV}
    invocation: dict[str, object] = {"targets": [], "pytest_args": [], "pytest_addopts": [], "probe_command": None}
    count = 0

    def callback() -> int:
        nonlocal count
        count += 1
        return 0

    def request(name: str) -> argparse.Namespace:
        return argparse.Namespace(result_file=root / (name + ".json"), result_id=name, candidate_id="observed-work",
                                  check_id="protocol", check_version="observed-checks", repair_unaccepted_result=False,
                                  probe_command=None)

    # Keep fixture writes inside its checkout and leave native Git's process environment intact.
    with contextlib.chdir(root), patch.object(os, "environ", clean_environment), contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
        args = request("original")
        assert run_recorded_check(callback, args, invocation) == 0
        accepted = args.result_file.read_bytes()
        assert run_recorded_check(callback, args, invocation) == 0 and count == 1
        assert args.result_file.read_bytes() == accepted
        conflict = request("original")
        conflict.candidate_id = "different-work"
        assert run_recorded_check(callback, conflict, invocation) == 2 and count == 1
        assert args.result_file.read_bytes() == accepted
        for boundary in range(4):
            args = request("boundary" + str(boundary))
            writes = 0

            def interrupted_write(path: pathlib.Path, value: dict[str, object], *, exclusive: bool,
                                  boundary: int = boundary) -> None:
                nonlocal writes
                current = writes
                writes += 1
                if current == boundary // 2 and boundary % 2 == 0:
                    raise OSError("interrupted before final-file write")
                write_result(path, value, exclusive=exclusive)
                if current == boundary // 2 and boundary % 2 == 1:
                    raise OSError("interrupted after final-file write")

            before = count
            with patch("write_check_results.write_result", side_effect=interrupted_write):
                assert run_recorded_check(callback, args, invocation) == 2
            after = count
            assert after - before == (1 if boundary >= 2 else 0)
            if boundary in (0, 3):
                assert run_recorded_check(callback, args, invocation) == 0
                assert count == after + (1 if boundary == 0 else 0)
            else:
                assert run_recorded_check(callback, args, invocation) == 2 and count == after
                assert json.loads(args.result_file.read_bytes())["status"] == "running"
                assert run_recorded_check(callback, request("fresh" + str(boundary)), invocation) == 0
        bad = request("malformed")
        bad.result_file.write_bytes(b"incomplete")
        assert run_recorded_check(callback, bad, invocation) == 2
        assert bad.result_file.read_bytes() == b"incomplete"
        bad.repair_unaccepted_result = True
        assert run_recorded_check(callback, bad, invocation) == 0
        interrupted = request("interrupt")

        def stop() -> int:
            raise KeyboardInterrupt

        assert run_recorded_check(stop, interrupted, invocation) == 130
        assert json.loads(interrupted.result_file.read_bytes())["status"] == "interrupted"
        destination = root / "destination"
        destination.mkdir()
        redirected = root / "redirected"
        if os.name == "nt":
            command = ["cmd", "/c", "mklink", "/J", str(redirected), str(destination)]
            completed = subprocess.run(command, check=False, capture_output=True, text=True)
            assert completed.returncode == 0, (command, completed.returncode, completed.stdout, completed.stderr)
        else:
            redirected.symlink_to(destination, target_is_directory=True)
        try:
            result_path(redirected / "outcome.json")
        except ValueError:
            pass
        else:
            raise AssertionError("redirected result path was accepted")
        assert not (destination / "outcome.json").exists()
    return ["shared-result-reuse-preserves-original-bytes", "shared-result-conflicts-preserve-acceptance",
            "shared-result-both-write-boundaries-converge", "shared-result-interruption-is-not-acceptance",
            "shared-result-malformed-repair-is-explicit", "shared-result-redirected-paths-block"]


def shared_current_attempt_checks(temporary_root: pathlib.Path) -> list[str]:
    """Exercise the public runner against its actual shared per-worktree file."""
    root = temporary_root / "shared-current-attempts"
    root.mkdir()
    subprocess.run(["git", "init", "--quiet", str(root)], check=True, capture_output=True)
    store = CurrentCheckResults(root)
    target = {"operation": "repository.actions.pre-build-checks.check-groups.tests", "cwd": "."}
    context = {
        "schema": CHECK_CONTEXT_SCHEMA, "group": "probe", "scope": {
            **target, "inputRules": {"product-inputs": ["product.txt"], "check-inputs": ["check.txt"]}},
        "qualificationLevel": "alpha", "workVersion": "observed-work", "checkVersion": "observed-checks",
        "productInputs": {"product.txt": None}, "checkInputs": {"check.txt": None},
        "arguments": [], "dependencies": {}, "fingerprint": "1" * 64,
        "environment": {"variables": {}, "files": {}, "tools": {}, "platform": platform.system(), "architecture": platform.machine()},
    }
    invocation: dict[str, object] = {"targets": [], "pytest_args": [], "pytest_addopts": [], "probe_command": None}
    calls = 0

    def request(identity: str) -> argparse.Namespace:
        return argparse.Namespace(result_file=store.path, result_id=identity, candidate_id="observed-work",
                                  check_id="protocol", check_version="observed-checks", repair_unaccepted_result=False,
                                  probe_command=None)

    def callback() -> int:
        nonlocal calls
        calls += 1
        current = CurrentCheckResults(root).records("repository-check", target=target)
        assert all(item["status"] == "passed" for item in current)
        return 0

    save_record = CurrentCheckResults.put
    with patch.object(os, "environ", {**os.environ, CHECK_CONTEXT_ENV: json.dumps(context)}), contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
        for boundary in range(2):
            assert run_recorded_check(callback, request("accepted-" + str(boundary)), invocation, repo_root=root) == 0
            writes = 0
            args = request("attempt-" + str(boundary))

            def interrupted_save(self, kind, check_id, target, record, boundary: int = boundary) -> None:
                nonlocal writes
                index = writes
                writes += 1
                if index == 0 and boundary == 0:
                    raise OSError("interrupted before shared replacement")
                save_record(self, kind, check_id, target, record)
                if index == 0 and boundary == 1:
                    raise OSError("interrupted after shared replacement")

            before = calls
            with patch.object(CurrentCheckResults, "put", interrupted_save):
                assert run_recorded_check(callback, args, invocation, repo_root=root) == 2
            assert calls - before == 1
            records = CurrentCheckResults(root).records("repository-check", target=target)
            assert len(records) == 1
            assert records[0]["status"] == "passed"
            assert records[0]["result_id"] == ("accepted-0" if boundary == 0 else args.result_id)
            after = calls
            if boundary == 1:
                assert run_recorded_check(callback, args, invocation, repo_root=root) == 0
                assert calls == after  # The completed attempt keeps its original identity.
            else:
                assert run_recorded_check(callback, request("fresh-" + str(boundary)), invocation, repo_root=root) == 0
                assert calls == after + 1
            assert not CurrentCheckResults(root).pending.exists()
    return ["shared-current-pass-survives-unfinished-work", "shared-current-write-interruptions-converge",
            "shared-current-records-only-completed-outcomes", "shared-current-completed-attempt-is-reused"]


def board_build_lifecycle_checks(temporary_root: pathlib.Path) -> list[str]:
    """Interrupt each AAR copy/publication effect, then repeat the normal build call."""
    from unittest.mock import patch

    names = [f"{module}-{variant}.aar" for module in ("board", "godot") for variant in ("debug", "release")]
    root = temporary_root / "board-build"
    output = root / "addons" / "bobo_board" / ".artifacts"
    native = output.parent / "native"

    def gradle(command: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        for name in names:
            source = native / ".gradle" / "build" / name.split("-")[0] / "outputs" / "aar" / name
            source.parent.mkdir(parents=True, exist_ok=True)
            source.write_bytes(("current:" + name).encode())
        return subprocess.CompletedProcess(command, 0, "Gradle finished", "")

    checks = []
    original_copy = shutil.copyfile
    original_replace = pathlib.Path.replace
    for operation in ("copy", "publish"):
        for boundary in ("before", "after"):
            for index in range(len(names)):
                calls = 0

                def copy(source: pathlib.Path, target: pathlib.Path, selected_index: int = index, selected_boundary: str = boundary) -> pathlib.Path:
                    nonlocal calls
                    selected = calls == selected_index
                    calls += 1
                    if selected and selected_boundary == "before":
                        raise OSError("interrupted before AAR copy")
                    result = original_copy(source, target)
                    if selected and selected_boundary == "after":
                        raise OSError("interrupted after AAR copy")
                    return result

                def replace(source: pathlib.Path, target: pathlib.Path, selected_index: int = index, selected_boundary: str = boundary) -> pathlib.Path:
                    nonlocal calls
                    selected = calls == selected_index
                    calls += 1
                    if selected and selected_boundary == "before":
                        raise OSError("interrupted before AAR publication")
                    result = original_replace(source, target)
                    if selected and selected_boundary == "after":
                        raise OSError("interrupted after AAR publication")
                    return result

                with patch("build_board_module.shutil.copyfile", copy) if operation == "copy" else patch.object(pathlib.Path, "replace", replace):
                    try:
                        build_board_module(root, run=gradle)
                    except RuntimeError as error:
                        assert "publication failed" in str(error)
                    else:
                        raise AssertionError("AAR interruption did not fail the operation.")
                assert not any((output / name).exists() for name in names)
                assert not list(output.glob("*.tmp"))
                build_board_module(root, run=gradle)
                assert all((output / name).read_bytes() == ("current:" + name).encode() for name in names)
                checks.append(f"board-build/{operation}-{boundary}-{index}")
    for _ in range(2):
        build_board_module(root, run=gradle)
    checks.append("board-build/repeated-build-converges")

    def failed(command: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(command, 7, "", "explicit Gradle failure")

    try:
        build_board_module(root, run=failed)
    except RuntimeError as error:
        assert "exit_status: 7" in str(error) and "explicit Gradle failure" in str(error)
        assert "stdout:\n<absent>" in str(error) and "invocation:" in str(error)
    else:
        raise AssertionError("A failed Gradle command was accepted.")
    assert not any((output / name).exists() for name in names)
    checks.append("board-build/child-failure-keeps-cause-and-clears-stale-output")
    return checks


def run_python_group(
    group_id: str,
    fingerprint: str,
    source: dict[str, object],
    environment: dict[str, object],
    group_evidence: pathlib.Path,
    run_id: str,
    artifact: dict[str, object] | None,
    started: float,
    temporary_root: pathlib.Path,
) -> dict[str, object]:
    """Run one in-process infrastructure group with isolated test data."""

    with tempfile.TemporaryDirectory(prefix=f"astrotops-{group_id}-", dir=temporary_root) as temporary:
        if group_id == "delivery-lifecycle":
            payload = deployment_lifecycle_payload(pathlib.Path(temporary))
        elif group_id == "board-module":
            try:
                lifecycle_checks = board_build_lifecycle_checks(pathlib.Path(temporary))
                result = build_board_module(_SCRIPT_DIRECTORY.parent, tests=True)
                checks = result["checks"]
                assert isinstance(checks, list)
                checks = lifecycle_checks + checks
                payload = {"group": group_id, "status": "passed", "assertions": len(checks),
                           "failures": [], "observations": checks, "evidence": []}
            except (RuntimeError, OSError) as error:
                payload = {"group": group_id, "status": "failed", "assertions": 0,
                           "failures": [{"id": "board-module/behavior", "expected": "passing JVM behavior tests", "actual": str(error)}],
                           "observations": [], "evidence": []}
        else:
            payload = {
                "group": group_id,
                "status": "failed",
                "assertions": 0,
                "failures": [
                    {
                        "id": "runner/python-group",
                        "expected": "registered Python group",
                        "actual": group_id,
                    }
                ],
                "observations": [],
                "evidence": [],
            }
    raw_failures = payload.get("failures")
    if not isinstance(raw_failures, list) or not all(
        isinstance(item, dict) for item in raw_failures
    ):
        raise TypeError("Python-group failures must be a list of objects")
    failures = [dict(item) for item in raw_failures]
    passed = payload["status"] == "passed" and not failures
    log_path = group_evidence / "output.log"
    log_path.write_text(
        json.dumps(payload, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
        newline="\n",
    )
    for failure in failures:
        print(
            f"{group_id}/{failure.get('id')} "
            f"expected={failure.get('expected')} actual={failure.get('actual')}",
            file=sys.stderr,
        )
    return {
        "schema": GROUP_SCHEMA,
        "id": group_id,
        "status": "passed" if passed else "failed",
        "outcome": "passed" if passed else "failed",
        "execution": "executed",
        "fingerprint": fingerprint,
        "exitCode": 0 if passed else 1,
        "seconds": round(time.time() - started, 3),
        "runId": run_id,
        "source": source,
        "environment": environment,
        "artifact": artifact,
        "command": ["{python}", "scripts/run-tests.py", "--group", group_id],
        "assertions": payload["assertions"],
        "failures": failures,
        "observations": payload["observations"],
        "evidence": [log_path.relative_to(group_evidence.parents[2]).as_posix()],
        "finishedAt": time.time(),
    }


def run_group(
    repo_root: pathlib.Path,
    godot: pathlib.Path,
    definition: dict[str, object],
    fingerprint: str,
    source: dict[str, object],
    environment: dict[str, object],
    evidence_root: pathlib.Path,
    run_id: str,
    artifact: dict[str, object] | None,
    temporary_root: pathlib.Path,
) -> dict[str, object]:
    """Run one isolated group and preserve its exact observable outcome."""

    group_id = str(definition["id"])
    mode = str(definition["mode"])
    group_evidence = evidence_root / group_id
    group_evidence.mkdir(parents=True, exist_ok=True)
    started = time.time()
    if mode == "python":
        return run_python_group(
            group_id,
            fingerprint,
            source,
            environment,
            group_evidence,
            run_id,
            artifact,
            started,
            temporary_root,
        )
    with tempfile.TemporaryDirectory(prefix=f"astrotops-{group_id}-", dir=temporary_root) as temporary:
        command: list[str] = []
        if mode == "rendered" and sys.platform.startswith("linux"):
            xvfb = shutil.which("xvfb-run")
            if not xvfb:
                return {
                    "schema": GROUP_SCHEMA,
                    "id": group_id,
                    "status": "blocked",
                    "outcome": "blocked",
                    "execution": "not-run",
                    "fingerprint": fingerprint,
                    "exitCode": 1,
                    "seconds": 0.0,
                    "source": source,
                    "environment": environment,
                    "artifact": artifact,
                    "runId": run_id,
                    "failures": [
                        {
                            "id": "runner/xvfb",
                            "expected": "xvfb-run on PATH",
                            "actual": "missing",
                        }
                    ],
                    "observations": [],
                    "evidence": [],
                }
            command.extend([xvfb, "-a"])
        command.append(str(godot))
        if mode == "headless":
            command.append("--headless")
        else:
            command.extend(
                ["--rendering-method", "gl_compatibility", "--audio-driver", "Dummy"]
            )
        command.extend(
            [
                "--path",
                str(repo_root),
                "--script",
                "scripts/regression_tests.gd",
                "--",
                "--group",
                group_id,
                "--temp-root",
                temporary,
                "--evidence-root",
                str(group_evidence),
            ]
        )
        try:
            completed = subprocess.run(
                command,
                cwd=repo_root,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                check=False,
                timeout=120,
            )
            stdout = completed.stdout
            stderr = completed.stderr
            exit_code = completed.returncode
        except subprocess.TimeoutExpired as error:
            stdout = decoded_output(error.stdout)
            stderr = decoded_output(error.stderr) + "\nTimed out after 120 seconds."
            exit_code = 124
    log_path = group_evidence / "output.log"
    log_path.write_text(
        "stdout:\n" + stdout + "\nstderr:\n" + stderr,
        encoding="utf-8",
        newline="\n",
    )
    failures: list[dict[str, object]]
    observations: list[dict[str, object]]
    assertions = 0
    generated_evidence: list[str] = []
    try:
        payload = parse_godot_result(stdout)
        raw_failures = payload.get("failures", [])
        raw_observations = payload.get("observations", [])
        raw_assertions = payload.get("assertions", 0)
        raw_evidence = payload.get("evidence", [])
        if not isinstance(raw_failures, list) or not all(
            isinstance(item, dict) for item in raw_failures
        ):
            raise TypeError("failures must be a list of objects")
        if not isinstance(raw_observations, list) or not all(
            isinstance(item, dict) for item in raw_observations
        ):
            raise TypeError("observations must be a list of objects")
        if not isinstance(raw_assertions, int):
            raise TypeError("assertions must be an integer")
        if not isinstance(raw_evidence, list):
            raise TypeError("evidence must be a list")
        failures = [dict(item) for item in raw_failures]
        observations = [dict(item) for item in raw_observations]
        assertions = raw_assertions
        generated_evidence = [str(item) for item in raw_evidence]
        if payload.get("group") != group_id:
            failures.append(
                {
                    "id": "runner/group-result",
                    "expected": group_id,
                    "actual": payload.get("group"),
                }
            )
        if payload.get("status") != "passed":
            failures.append(
                {
                    "id": "runner/group-status",
                    "expected": "passed",
                    "actual": payload.get("status"),
                }
            )
    except (ValueError, TypeError, json.JSONDecodeError) as error:
        failures = [
            {
                "id": "runner/structured-result",
                "expected": "valid Godot result",
                "actual": str(error),
            }
        ]
        observations = []
    runtime_errors = [
        line.strip()
        for line in stderr.splitlines()
        if line.startswith("SCRIPT ERROR:") or line.startswith("ERROR:")
    ]
    if runtime_errors:
        failures.append(
            {
                "id": "runner/godot-runtime",
                "expected": "no Godot runtime errors",
                "actual": " | ".join(runtime_errors[:4]),
            }
        )
    passed = exit_code == 0 and not failures
    evidence_paths = [
        (path.relative_to(repo_root / ".test-results")).as_posix()
        for path in sorted(group_evidence.iterdir())
        if path.is_file()
    ]
    for name in generated_evidence:
        expected_path = group_evidence / name
        if expected_path.is_file():
            relative = expected_path.relative_to(repo_root / ".test-results").as_posix()
            if relative not in evidence_paths:
                evidence_paths.append(relative)
    result: dict[str, object] = {
        "schema": GROUP_SCHEMA,
        "id": group_id,
        "status": "passed" if passed else "failed",
        "outcome": "passed" if passed else "failed",
        "execution": "executed",
        "fingerprint": fingerprint,
        "exitCode": exit_code if exit_code else (0 if passed else 1),
        "seconds": round(time.time() - started, 3),
        "runId": run_id,
        "source": source,
        "environment": environment,
        "artifact": artifact,
        "command": portable_command(
            command, godot, repo_root, temporary, group_evidence
        ),
        "assertions": assertions,
        "failures": failures,
        "observations": observations,
        "evidence": sorted(evidence_paths),
        "finishedAt": time.time(),
    }
    for failure in failures:
        print(
            f"{group_id}/{failure.get('id')} "
            f"expected={failure.get('expected')} actual={failure.get('actual')}",
            file=sys.stderr,
        )
    return result


def load_group_result(path: pathlib.Path) -> dict[str, object] | None:
    if not path.is_file():
        return None
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return (
        value
        if isinstance(value, dict) and value.get("schema") == GROUP_SCHEMA
        else None
    )


def reused_result(
    previous: dict[str, object], source: dict[str, object]
) -> dict[str, object]:
    """Keep the passing outcome distinct from whether this call executed it."""
    result = dict(previous)
    result.update(
        status="passed",
        outcome="passed",
        execution="reused",
        exitCode=0,
        seconds=0.0,
        requestedSource=source,
        originalFinishedAt=previous.get("originalFinishedAt", previous.get("finishedAt")),
        originalRunId=previous.get("originalRunId", previous.get("runId")),
    )
    return result


def applicable_group_pass(previous: dict[str, object] | None, fingerprint: str, artifact: object,
                          qualification: str = "alpha") -> bool:
    """Reuse only the latest matching successful outcome for this execution scope."""
    levels = ("alpha", "beta", "rc", "final")
    level = previous.get("qualificationLevel") if previous else None
    minimum = "alpha" if qualification == "beta" and os.getenv("GITHUB_ACTIONS") != "true" else qualification
    return bool(previous and level in levels and levels.index(str(level)) >= levels.index(minimum)
                and previous.get("outcome") == "passed"
                and previous.get("fingerprint") == fingerprint and previous.get("artifact") == artifact)


def current_test_environment(godot: pathlib.Path) -> dict[str, object]:
    """Bind local reuse to resolved runtime bytes and relevant inherited build scope."""
    java = shutil.which("java")
    return {
        "godot": godot_version(godot), "platform": platform.system().lower(),
        "platformRelease": platform.release(), "python": platform.python_version(),
        "renderer": "gl_compatibility", "godotBytes": _sha256(godot),
        "pythonBytes": _sha256(pathlib.Path(sys.executable)), "machine": platform.machine(),
        "javaBytes": _sha256(pathlib.Path(java)) if java else None,
        "buildEnvironment": hashlib.sha256(json.dumps({key: os.environ.get(key, "") for key in (
            "PATH", "JAVA_HOME", "ANDROID_HOME", "ANDROID_SDK_ROOT", "JAVA_TOOL_OPTIONS", "GRADLE_OPTS",
            "DISPLAY", "LANG", "LC_ALL", "TZ",
        )}, sort_keys=True).encode()).hexdigest(),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--repo-root", type=pathlib.Path, default=_SCRIPT_DIRECTORY.parent
    )
    parser.add_argument("--scope", choices=("repository",), default="repository")
    parser.add_argument("--temporary-root", type=pathlib.Path,
                        help="Existing caller-owned task directory for disposable test/build-check files.")
    parser.add_argument("--group", action="append", default=[])
    parser.add_argument("--fresh", action="store_true")
    parser.add_argument("--godot", type=pathlib.Path)
    parser.add_argument("--no-record", action="store_true")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--prepare-godot",
        action="store_true",
        help="Resolve or provision the pinned Godot runtime and stop.",
    )
    mode.add_argument(
        "--validate-project",
        action="store_true",
        help="Parse the project with the pinned Godot editor and stop.",
    )
    mode.add_argument(
        "--validate-android-build",
        action="store_true",
        help="Parse, export, and Gradle-lint Android with explicit toolchain preflight.",
    )
    mode.add_argument(
        "--export-debug",
        type=pathlib.Path,
        help="Write the Android debug APK to the path supplied by the caller.",
    )
    parser.add_argument("--source-tag")
    parser.add_argument("--artifact", type=pathlib.Path)
    add_result_arguments(parser)
    args = parser.parse_args()
    if args.describe_test_results:
        describe_result_contract()
        return 0
    probe = None
    if args.probe_command:
        try:
            probe = json.loads(args.probe_command)
        except json.JSONDecodeError as error:
            parser.error(str(error))
        if not isinstance(probe, list) or not probe or not all(isinstance(item, str) and item for item in probe):
            parser.error("probe-command must be a nonempty JSON argv")
    checks: list[dict[str, object]] = []
    invocation = {"targets": sorted(args.group), "pytest_args": [], "pytest_addopts": [], "probe_command": probe}
    return run_recorded_check(lambda: execute_test_request(args, parser, checks, probe), args, invocation,
                              checks=(lambda: checks) if probe is None else None, repo_root=args.repo_root)


def execute_test_request(args: argparse.Namespace, parser: argparse.ArgumentParser,
                         results: list[dict[str, object]], probe: list[str] | None) -> int:
    """Execute the requested checks; the shared writer owns their durable result."""
    if probe is not None:
        return subprocess.run(probe, check=False).returncode

    repo_root = args.repo_root.expanduser().resolve(strict=True)
    lifecycle_mode = bool(
        args.prepare_godot
        or args.validate_project
        or args.validate_android_build
        or args.export_debug is not None
    )
    temporary_root = None
    if args.validate_android_build or not lifecycle_mode:
        if args.temporary_root is None:
            parser.error("--temporary-root is required for tests and Android build checks")
        try:
            supplied_root = args.temporary_root.expanduser()
            if supplied_root.is_symlink() or supplied_root.is_junction():
                parser.error(f"temporary-root must not be a link: {supplied_root}")
            temporary_root = supplied_root.resolve(strict=True)
            if not temporary_root.is_dir():
                parser.error(f"temporary-root must be an existing directory: {temporary_root}")
            if temporary_root.is_relative_to(repo_root) or repo_root.is_relative_to(temporary_root):
                parser.error("temporary-root must be outside the repository and must not contain it")
        except OSError as error:
            parser.error(f"cannot use temporary-root {args.temporary_root}: {error}")
    if lifecycle_mode:
        if (
            args.group
            or args.fresh
            or args.no_record
            or args.source_tag
            or args.artifact
        ):
            parser.error(
                "Godot lifecycle modes cannot be combined with test or delivery options."
            )
        try:
            godot = resolve_godot(args.godot)
            if args.validate_android_build:
                assert temporary_root is not None
                validate_android_build(repo_root, godot, temporary_root=temporary_root)
            elif args.validate_project:
                validate_godot_project(repo_root, godot)
            elif args.export_debug is not None:
                source_before_export = resolve_source_identity(repo_root, export_path=args.export_debug)
                export_debug_project(repo_root, godot, args.export_debug)
                record_completed_android_export(repo_root, args.export_debug, source_before_export)
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
            print(str(error), file=sys.stderr)
            return 1
        print("OK")
        return 0

    assert temporary_root is not None
    try:
        inventory, groups = load_inventory(repo_root)
        group_ids = [str(item["id"]) for item in groups]
        unknown = sorted(set(args.group) - set(group_ids))
        if unknown:
            parser.error(f"Unknown test groups: {unknown}")
        source_identity = resolve_source_identity(repo_root)
        artifact_identity = resolve_artifact_identity(
            repo_root, source_identity, args.source_tag, args.artifact
        )
        store = ResultStore(
            repo_root,
            source_identity,
            record=not args.no_record,
        )
        godot = resolve_godot(args.godot)
        current_results = CurrentCheckResults(repo_root)
        environment = current_test_environment(godot)
        context = check_result_context(args.check_version) if args.result_file is not None else None
        qualification = str(context["qualificationLevel"]) if context is not None else "alpha"
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
        print(str(error), file=sys.stderr)
        return 1

    selected = set(args.group or group_ids)
    started = time.time()
    timestamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    run_id = f"{timestamp}-{uuid4().hex[:12]}"
    group_target = {"os": environment["platform"], "architecture": environment["machine"], "renderer": environment["renderer"]}
    current_groups = {str(item["id"]): item for item in current_results.records("astrotops-gameplay-group", target=group_target)}
    keep_evidence = {str(item["runId"]) for item in current_groups.values() if item.get("runId")}
    evidence_root = store.begin_evidence_run(run_id, keep=keep_evidence)
    source = source_identity.portable()
    artifact = artifact_identity.portable() if artifact_identity else None
    file_owners = inventory["fileOwners"]
    if not isinstance(file_owners, dict):
        print("The test inventory has no valid file ownership map.", file=sys.stderr)
        return 1
    imports_bootstrapped = False

    for definition in groups:
        group_id = str(definition["id"])
        owned_paths = [
            str(relative)
            for relative, owners in file_owners.items()
            if isinstance(owners, list) and group_id in owners
        ]
        fingerprint = group_fingerprint(
            repo_root, group_id, owned_paths, environment, artifact_identity
        )
        previous = current_groups.get(group_id) or load_group_result(store.group_root / f"{group_id}.json")
        applicable_pass = applicable_group_pass(previous, fingerprint, artifact, qualification)
        must_execute = group_id in selected and (
            args.fresh or not applicable_pass
        )
        if must_execute:
            if definition["mode"] != "python" and not imports_bootstrapped:
                try:
                    bootstrap_godot_imports(repo_root, godot)
                except (OSError, RuntimeError, subprocess.SubprocessError) as error:
                    print(str(error), file=sys.stderr)
                    return 1
                imports_bootstrapped = True
            current_results.put("astrotops-gameplay-group", group_id, group_target, {
                "id": group_id, "outcome": "running", "fingerprint": fingerprint,
                "runId": run_id, "source": source, "environment": environment, "artifact": artifact,
                "qualificationLevel": qualification,
            })
            result = run_group(
                repo_root,
                godot,
                definition,
                fingerprint,
                source,
                environment,
                evidence_root,
                run_id,
                artifact,
                temporary_root,
            )
            check_inputs = inventory["checkInputs"]
            assert isinstance(check_inputs, list)
            result["checkVersion"] = group_fingerprint(repo_root, group_id, [path for path in owned_paths if path in check_inputs], environment, None)
            result["productVersion"] = group_fingerprint(repo_root, group_id, [path for path in owned_paths if path not in check_inputs], environment, artifact_identity)
            result["qualificationLevel"] = qualification
            result["result_id"] = run_id + ":" + group_id
            if group_fingerprint(repo_root, group_id, owned_paths, current_test_environment(godot), artifact_identity) != fingerprint:
                result.update(status="failed", outcome="failed", exitCode=1)
                failures = result.get("failures")
                result["failures"] = [*(failures if isinstance(failures, list) else []), {"id": "runner/inputs-changed", "actual": "Owned inputs changed while the group was running."}]
            current_results.put("astrotops-gameplay-group", group_id, group_target, result)
            current_groups[group_id] = result
            store.write_group(group_id, result)
        elif applicable_pass and previous is not None:
            result = reused_result(previous, source)
        else:
            result = {
                "schema": GROUP_SCHEMA,
                "id": group_id,
                "status": "stale",
                "outcome": "stale",
                "execution": "not-run",
                "fingerprint": fingerprint,
                "exitCode": 1,
                "seconds": 0.0,
                "source": source,
                "environment": environment,
                "artifact": artifact,
                "runId": run_id,
                "failures": [
                    {
                        "id": "runner/applicability",
                        "expected": "applicable passing result",
                        "actual": "missing or stale",
                    }
                ],
                "observations": [],
                "evidence": [],
            }
        results.append(result)

    passed = all(result.get("outcome") == "passed" for result in results)
    report: dict[str, object] = {
        "schema": RESULT_SCHEMA,
        "stage": "tests",
        "requestedScope": args.scope,
        "coverageStatus": "complete-repository" if passed else "failed",
        "status": "passed" if passed else "failed",
        "outcome": "passed" if passed else "failed",
        "execution": "reused"
        if results and all(result.get("execution") == "reused" for result in results)
        else "executed",
        "runId": run_id,
        "source": source,
        "artifact": artifact,
        "requiredChecks": group_ids,
        "selectedChecks": sorted(selected),
        "startedAt": started,
        "finishedAt": time.time(),
        "results": results,
    }
    report_path = store.result_root / "tests.json"
    if report["execution"] != "reused" or not report_path.is_file():
        store.write_report(report)
    if artifact_identity is not None:
        store.write_build(artifact_identity, source_identity.digest)
    store.prune_evidence(keep={run_id, *(str(item["runId"]) for item in current_groups.values() if item.get("runId"))})
    if passed:
        print("OK")
        return 0
    failed = [
        str(result["id"]) for result in results if result.get("outcome") != "passed"
    ]
    print(json.dumps({"status": "failed", "groups": failed, "runId": run_id}))
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
