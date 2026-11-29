"""Controlled production application update and rollback."""

import argparse
import fcntl
import hashlib
import json
import os
import stat
import sys
import tempfile
import time
from pathlib import Path


ROOT = Path.home() / ".local/share/automated-3tier-deploy"
BIN = ROOT / "bin"
STATE = ROOT / "state"

PROJECT = "automated-3tier-production"

# Original accepted production release.
# This is our verified rollback destination for the first demonstration.
BASELINE = "sha-d9376d8c0570-45852770260-1"

PINS = {
    "deploy_production.py":
        "ad483b8662e2f455e78d3c72612734aa27b1cfd31ae36deb98ae2d385c537a5e",
    "deploy_release.py":
        "1a3d37584a555a3864732a4ca5ecce039f7834001d560863aa6cf9ce16db311a",
    "verify_production_approval.py":
        "fe6311ba9589f7aac2cee89865e562a3d1111f3d42510d054a29149d0a450b70",
    "validate_release.py":
        "43c27775b9a9b4b20c6d4036c8f3af1122f258f10a32b4c22e4dfcb7a493029f",
    "verify_github_release.py":
        "0e79fee23039b125f809d2995d04c24cec8e1815d4002d05d2540ca8809e70a2",
    "production_lifecycle.py":
        "31b475ce7e166c4d9676ae8ca0709cd2af6ed7284f547d73ac053eeccca7aefe",
    "production_runtime.py":
        "c2393d74e55c99bc66078e0cabfcf7ef399bd705510bbb98e4e4c4bbf96a6b08",
    "verify_lifecycle_approval.py":
        "e46578eaaa6f45791d03357e0e14204cdda9b3eb72a948a9c11216128b9a241f",
}


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def sha256(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def trusted_imports():
    """Verify local executable code before importing it."""

    for filename, digest in PINS.items():
        path = BIN / filename
        info = path.lstat()

        require(
            stat.S_ISREG(info.st_mode)
            and info.st_uid == os.getuid()
            and stat.S_IMODE(info.st_mode) == 0o600,
            f"Unsafe trusted dependency: {filename}",
        )

        require(
            sha256(path) == digest,
            f"Dependency checksum mismatch: {filename}",
        )

    sys.path.insert(0, str(BIN))

    import deploy_production as initial
    import production_lifecycle as journal
    import production_runtime as runtime
    import verify_lifecycle_approval as approval
    import validate_release as validator

    shared, original = initial.trusted_imports()

    return initial, shared, original, journal, runtime, approval, validator


def save_json(path, record):
    """Atomically persist private deployment evidence."""

    fd, temporary = tempfile.mkstemp(
        prefix=".lifecycle-",
        dir=path.parent,
    )

    try:
        with os.fdopen(fd, "w") as stream:
            json.dump(record, stream, indent=2, allow_nan=False)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())

        os.replace(temporary, path)

        fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)

        try:
            os.fsync(fd)
        finally:
            os.close(fd)

    finally:
        Path(temporary).unlink(missing_ok=True)


def rollback_evidence(snapshot, manifest, original):
    """Verify the original accepted production rollback target."""

    require(
        manifest["release_tag"] == BASELINE,
        "Rollback target is not the verified baseline release",
    )

    archive = STATE / f"production-history-{BASELINE}"

    manifest_path = archive / "release-manifest.json"

    acceptance_path = (
        archive / f"production-acceptance-{BASELINE}.json"
    )

    state_path = archive / "production.json"

    marker_path = (
        archive / "production-authorization-consumed-46052094998.json"
    )

    expected = {
        manifest_path:
            "0f053a46e0547a8518e791c89c613692a131a0f78eaef5f6edecfb33081c471e",
        acceptance_path:
            "6937e3a7e844f132ef7aba8f43a1b76eec4c1295744ff4e6820f672d72c54984",
        state_path:
            "907cdf7cd98fff55c172fb5aace5225431f1faeb39f2152324776945c1f2d5bd",
        marker_path:
            "d4f86b30500390509d31530c18c05f40df41bfeeb1015df1cecc27b40983c4f9",
    }

    for path, digest in expected.items():
        require(
            sha256(path) == digest,
            f"Historical evidence checksum mismatch: {path.name}",
        )

    require(
        snapshot.read_bytes() == manifest_path.read_bytes(),
        "Rollback manifest differs from archived manifest",
    )

    acceptance = original.read_json(acceptance_path)
    state = original.read_json(state_path)

    require(
        acceptance["environment"] == "production"
        and acceptance["result"] == "passed"
        and acceptance["release"] == manifest,
        "Historical production acceptance invalid",
    )

    require(
        state["release"] == manifest
        and state["integration_tests"] == "passed",
        "Historical production state invalid",
    )

    return {
        "manifest": manifest,
        "manifest_sha256": sha256(snapshot),
        "acceptance_sha256": sha256(acceptance_path),
        "accepted_at": original.timestamp(
            acceptance["accepted_at"]
        ),
    }


def check_previous_transactions(journal):
    """Block ordinary deployment after unresolved failures."""

    for path in STATE.glob("production-lifecycle-*.json"):
        record = journal.load_transaction(path)

        require(
            record["status"] in {"accepted", "rolled_back"},
            f"Unresolved lifecycle transaction: {path.name}",
        )


def main():
    parser = argparse.ArgumentParser(description=__doc__)

    parser.add_argument("operation", choices=["update", "rollback"])
    parser.add_argument("--manifest", type=Path, required=True)
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--execute", action="store_true")

    args = parser.parse_args()

    os.umask(0o077)

    (
        initial, shared, original, journal,
        runtime, approval, validator,
    ) = trusted_imports()

    # Match the controlled Docker environment used by
    # the original deployment controller.
    for key in list(os.environ):
        if key.startswith(("DOCKER_", "COMPOSE_")):
            del os.environ[key]

    env_file = initial.credentials(shared)

    # Serialize staging and production deployment operations.
    with (STATE / "deploy.lock").open("a") as lock:

        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)

        check_previous_transactions(journal)

        with tempfile.TemporaryDirectory(
            prefix="lifecycle-check-", dir=ROOT
        ) as directory:

            temp = Path(directory)

            snapshot = temp / "release-manifest.json"

            with args.manifest.open("rb") as stream:
                raw = stream.read(65537)

            require(len(raw) <= 65536, "Manifest too large")

            snapshot.write_bytes(raw)

            manifest = validator.validate_manifest(snapshot)

            current_path = STATE / "production.json"

            shared.verify_private_file(current_path)

            current = original.read_json(current_path)

            require(
                current["environment"] == "production"
                and current["readiness"] == "passed"
                and current["integration_tests"] == "passed",
                "Current production release is not accepted",
            )

            source = current["release"]["release_tag"]
            target = manifest["release_tag"]

            require(
                journal.valid_release_tag(source),
                "Invalid current release",
            )

            require(source != target, "Release already deployed")

            # Verify actual production images and capture all
            # protected infrastructure and application records.
            before = runtime.capture_runtime()

            runtime.verify_release(
                before["applications"], current["release"]
            )

            if args.operation == "update":

                local = original.verify_local_acceptance(snapshot)

                shared.run_command([
                    sys.executable,
                    "-B",
                    str(BIN / "verify_github_release.py"),
                    str(snapshot),
                ])

            else:
                local = rollback_evidence(
                    snapshot, manifest, original
                )

            local["operation"] = args.operation
            local["source_release"] = source

            env = shared.compose_environment(manifest)

            override = temp / "postgres-pin.json"

            override.write_text(json.dumps({
                "services": {
                    "db": {"image": runtime.POSTGRES_IMAGE}
                }
            }))

            compose = [
                "/usr/bin/docker",
                "compose",
                "--project-name", PROJECT,
                "--project-directory", str(ROOT),
                "--env-file", str(env_file),
                "-f", str(shared.COMPOSE),
                "-f", str(override),
            ]

            shared.run_command(
                [*compose, "config", "--quiet"],
                env=env,
            )

            shared.verify_aws_identity()
            shared.verify_ecr_images(manifest)

            authorization = approval.verify_lifecycle_approval(
                local, args.run_id
            )

            print(f"Operation: {args.operation}")
            print(f"Source: {source}")
            print(f"Target: {target}")

            if not args.execute:
                print("PRECHECK PASSED: no deployment performed")
                return

            confirmation = (
                f"{args.operation.upper()}-PRODUCTION "
                f"{source} TO {target}"
            )

            print(f"Type {confirmation}", flush=True)

            with open("/dev/tty", "r") as tty:
                require(
                    tty.readline().strip() == confirmation,
                    "Operator confirmation rejected",
                )

            # Retrieve only the three application images.
            # No production containers are modified here.
            with tempfile.TemporaryDirectory(
                prefix="docker-auth-", dir=ROOT
            ) as auth:

                env["DOCKER_CONFIG"] = auth

                try:
                    shared.run_command(
                        [
                            "/usr/bin/docker", "login",
                            "--username", "AWS",
                            "--password-stdin", shared.REGISTRY,
                        ],
                        env=env,
                        input_data=shared.aws_command(
                            "ecr", "get-login-password"
                        ),
                        capture=True,
                    )

                    shared.run_command(
                        [*compose, "pull", *runtime.SERVICES],
                        env=env,
                        capture=False,
                        timeout=600,
                    )

                finally:
                    try:
                        shared.run_command(
                            [
                                "/usr/bin/docker",
                                "logout",
                                shared.REGISTRY,
                            ],
                            env=env,
                            timeout=30,
                        )
                    except Exception:
                        print("WARNING: Temporary auth cleanup")

                    env.pop("DOCKER_CONFIG", None)

            # Recheck authorization after potentially slow pulls.
            authorization = approval.verify_lifecycle_approval(
                local, args.run_id
            )

            require(
                runtime.capture_runtime() == before,
                "Runtime changed during deployment preparation",
            )

            # Persist the complete recovery baseline before
            # consuming approval or replacing any containers.
            evidence = STATE / f"lifecycle-evidence-{args.run_id}"

            evidence.mkdir(mode=0o700)

            save_json(evidence / "before.json", before)
            save_json(evidence / "previous-production.json", current)
            save_json(evidence / "authorization.json", authorization)

            save_json(evidence / "target-manifest.json", manifest)

            journal.sync_directory(STATE)

            transaction = (
                STATE / f"production-lifecycle-{args.run_id}.json"
            )

            journal.create_transaction(
                transaction,
                operation=args.operation,
                source_release=source,
                target_release=target,
            )

            try:
                # Single-use authorization.
                initial.consume(STATE, authorization)

                journal.transition_transaction(
                    transaction, "authorized"
                )

                journal.transition_transaction(
                    transaction, "applying"
                )

                # Replace backend, frontend and Nginx only.
                runtime.replace_applications(
                    compose, env, manifest
                )

                journal.transition_transaction(
                    transaction, "validation_pending"
                )

                after = runtime.wait_for_release(
                    manifest, before
                )

                save_json(evidence / "after.json", after)

                # Independent browser verification is required
                # before accepting the new production state.
                print(
                    "Inspect http://127.0.0.1:8081/ "
                    "without modifying task records.",
                    flush=True,
                )

                print("Type ACCEPT-PRODUCTION to confirm", flush=True)

                with open("/dev/tty", "r") as tty:
                    require(
                        tty.readline().strip() == "ACCEPT-PRODUCTION",
                        "Manual production acceptance rejected",
                    )

                require(
                    runtime.capture_runtime() == after,
                    "Runtime changed during manual acceptance",
                )

                record = {
                    "environment": "production",
                    "release": manifest,
                    "authorization": authorization,
                    "postgres_image": runtime.POSTGRES_IMAGE,
                    "readiness": "passed",
                    "integration_tests": "passed",
                    "deployed_at_epoch": int(time.time()),
                    "lifecycle_operation": args.operation,
                    "previous_release": source,
                    "lifecycle_evidence": evidence.name,
                }

                save_json(current_path, record)

                terminal = (
                    "accepted"
                    if args.operation == "update"
                    else "rolled_back"
                )

                journal.transition_transaction(
                    transaction, terminal
                )

                print(f"PRODUCTION {terminal.upper()}")
                print(f"Current release: {target}")
                print("PASS: Database and task records preserved")

            except BaseException:
                # Fail closed. Never silently accept a partial
                # deployment or automatically recreate the database.
                status = journal.load_transaction(
                    transaction
                )["status"]

                if status in {
                    "prepared", "authorized", "applying",
                    "validation_pending",
                }:
                    journal.transition_transaction(
                        transaction, "recovery_required"
                    )

                print(
                    "RECOVERY REQUIRED: inspect transaction evidence",
                    file=sys.stderr,
                )

                raise


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        print(
            f"FAIL: Lifecycle controller stopped "
            f"({type(error).__name__})",
            file=sys.stderr,
        )

        if isinstance(error, RuntimeError):
            print(str(error), file=sys.stderr)

        sys.exit(1)
