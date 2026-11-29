"""Runtime verification for controlled production deployments."""

import json
import subprocess
import time
import urllib.request


PROJECT = "automated-3tier-production"

SERVICES = ("backend", "frontend", "nginx")

DATABASE = f"{PROJECT}-db-1"

DATABASE_VOLUME = f"{PROJECT}_postgres_data"

POSTGRES_IMAGE = (
    "postgres@sha256:"
    "f2f98726820d0342055351c6e9d36e705f5bfffb3dd53ff556325114b08afb6d"
)

ENVIRONMENTS = {
    "development": 8080,
    "staging": 8082,
    "production": 8081,
}

MAX_RESPONSE_BYTES = 8 * 1024 * 1024


def require(condition, message):
    """Stop when a runtime invariant is violated."""

    if not condition:
        raise RuntimeError(message)


def docker(*args):
    """Execute Docker without shell interpolation."""

    result = subprocess.run(
        ["/usr/bin/docker", *args],
        capture_output=True,
        text=True,
        check=True,
        timeout=30,
    )

    return result.stdout.strip()


def inspect_container(name):
    """Inspect only non-secret container metadata."""

    # Do not export the complete Docker configuration,
    # because it may contain database credentials.
    template = (
        '{"id":{{json .Id}},'
        '"image":{{json .Image}},'
        '"configured_image":{{json .Config.Image}},'
        '"state":{{json .State}},'
        '"mounts":{{json .Mounts}},'
        '"project":{{json (index .Config.Labels '
        '"com.docker.compose.project")}},'
        '"service":{{json (index .Config.Labels '
        '"com.docker.compose.service")}}}'
    )

    container = json.loads(
        docker("inspect", "--format", template, name)
    )

    # Containers without a Docker health check may not
    # contain a Health field. Handle that safely in Python.
    state = container.pop("state")
    health = state.get("Health") or {}

    container["running"] = state["Running"]
    container["started_at"] = state["StartedAt"]
    container["health"] = health.get("Status")

    return container


class RejectRedirects(urllib.request.HTTPRedirectHandler):
    """Prevent requests from leaving the intended endpoint."""

    def redirect_request(self, *args, **kwargs):
        raise RuntimeError("Unexpected HTTP redirect")


def http_get(port, path):
    """Read a bounded response from a local application."""

    opener = urllib.request.build_opener(
        urllib.request.ProxyHandler({}),
        RejectRedirects(),
    )

    url = f"http://127.0.0.1:{port}{path}"

    with opener.open(url, timeout=10) as response:
        require(
            response.status == 200,
            f"Unexpected HTTP status: {url}",
        )

        data = response.read(MAX_RESPONSE_BYTES + 1)

        require(
            len(data) <= MAX_RESPONSE_BYTES,
            "HTTP response exceeds size limit",
        )

        return data


def capture_database():
    """Verify and capture the production database identity."""

    database = inspect_container(DATABASE)

    require(
        database["project"] == PROJECT
        and database["service"] == "db",
        "Unexpected database ownership",
    )

    require(
        database["running"]
        and database["health"] == "healthy",
        "Production database is not healthy",
    )

    require(
        database["configured_image"] == POSTGRES_IMAGE,
        "Unexpected PostgreSQL image reference",
    )

    # Resolve the configured digest to its local image ID.
    expected_image_id = docker(
        "image", "inspect",
        "--format", "{{.Id}}",
        POSTGRES_IMAGE,
    )

    require(
        database["image"] == expected_image_id,
        "Unexpected running PostgreSQL image",
    )

    mounts = database["mounts"]

    require(
        len(mounts) == 1,
        "Unexpected production database mounts",
    )

    mount = mounts[0]

    require(
        mount["Type"] == "volume"
        and mount["Name"] == DATABASE_VOLUME
        and mount["Destination"] == "/var/lib/postgresql/data"
        and mount["RW"] is True,
        "Unexpected production database volume",
    )

    return database


def capture_applications():
    """Capture the three production application containers."""

    applications = {}

    for service in SERVICES:
        container = inspect_container(
            f"{PROJECT}-{service}-1"
        )

        require(
            container["project"] == PROJECT
            and container["service"] == service
            and container["running"],
            f"Unexpected production service: {service}",
        )

        applications[service] = container

    return applications


def verify_release(applications, manifest):
    """Verify running application images against a manifest.

    The caller must independently validate the manifest
    before using it as a trusted release definition.
    """

    for service in SERVICES:
        reference = manifest["images"][service]["reference"]

        expected_id = docker(
            "image", "inspect",
            "--format", "{{.Id}}",
            reference,
        )

        container = applications[service]

        require(
            container["configured_image"] == reference,
            f"Incorrect image reference: {service}",
        )

        require(
            container["image"] == expected_id,
            f"Incorrect running image: {service}",
        )


def capture_protected_containers():
    """Record all containers outside the replacement scope."""

    names = docker(
        "ps", "-a", "--format", "{{.Names}}"
    ).splitlines()

    replaceable = {
        f"{PROJECT}-{service}-1"
        for service in SERVICES
    }

    return {
        name: inspect_container(name)
        for name in sorted(names)
        if name not in replaceable
    }


def capture_tasks():
    """Capture application records in all three environments."""

    tasks = {}

    for environment, port in ENVIRONMENTS.items():
        health = json.loads(
            http_get(port, "/api/health")
        )

        require(
            health == {"status": "ok"},
            f"Unhealthy application: {environment}",
        )

        records = json.loads(
            http_get(port, "/api/tasks")
        )

        require(
            isinstance(records, list),
            f"Invalid task response: {environment}",
        )

        # Check frontend availability as well.
        require(
            bool(http_get(port, "/")),
            f"Empty frontend response: {environment}",
        )

        tasks[environment] = records

    return tasks


def capture_runtime():
    """Capture infrastructure and application data."""

    return {
        "database": capture_database(),
        "applications": capture_applications(),
        "protected_containers": capture_protected_containers(),
        "tasks": capture_tasks(),
    }


def verify_preservation(before, after):
    """Reject unexpected changes outside the update scope."""

    require(
        before["database"] == after["database"],
        "Production database identity changed",
    )

    require(
        before["protected_containers"]
        == after["protected_containers"],
        "Protected container state changed",
    )

    require(
        before["tasks"] == after["tasks"],
        "Application task records changed",
    )



def replace_applications(compose_command, environment, manifest):
    """Replace only production application containers.

    The caller must hold the shared deployment lock,
    verify and consume authorization, validate the manifest,
    and persist the recovery checkpoint before calling.

    compose_command must be constructed by the trusted
    production lifecycle controller.
    """

    require(
        compose_command[:2] == ["/usr/bin/docker", "compose"],
        "Unexpected Compose command",
    )

    # Resolve the effective Compose configuration.
    # Capture it privately because it contains credentials.
    result = subprocess.run(
        [*compose_command, "config", "--format", "json"],
        env=environment,
        capture_output=True,
        text=True,
        check=True,
        timeout=30,
    )

    config = json.loads(result.stdout)

    require(
        config["name"] == PROJECT,
        "Incorrect Compose project",
    )

    require(
        set(config["services"]) == {"db", *SERVICES},
        "Unexpected production service inventory",
    )

    require(
        config["services"]["db"]["image"] == POSTGRES_IMAGE,
        "Incorrect PostgreSQL configuration",
    )

    # Verify all target images before touching containers.
    for service in SERVICES:
        reference = manifest["images"][service]["reference"]

        require(
            config["services"][service]["image"] == reference,
            f"Incorrect target image: {service}",
        )

        docker("image", "inspect", "--format", "{{.Id}}", reference)

    # Refuse to proceed if the database is not healthy.
    capture_database()

    # Explicitly exclude PostgreSQL and all dependencies.
    subprocess.run(
        [
            *compose_command,
            "up",
            "-d",
            "--no-deps",
            "--no-build",
            "--pull", "never",
            "--force-recreate",
            *SERVICES,
        ],
        env=environment,
        check=True,
        timeout=180,
    )


def wait_for_release(manifest, before, timeout=120):
    """Wait for application readiness after replacement."""

    deadline = time.monotonic() + timeout
    last_error = None

    while time.monotonic() < deadline:
        try:
            applications = capture_applications()

            verify_release(applications, manifest)

            tasks = capture_tasks()

        except (
            RuntimeError,
            OSError,
            ValueError,
            subprocess.SubprocessError,
        ) as error:
            last_error = error
            time.sleep(2)
            continue

        after = {
            "database": capture_database(),
            "applications": applications,
            "protected_containers": capture_protected_containers(),
            "tasks": tasks,
        }

        # Preservation failures must not be silently retried.
        verify_preservation(before, after)

        # Confirm that every application container was replaced.
        for service in SERVICES:
            require(
                before["applications"][service]["id"]
                != after["applications"][service]["id"],
                f"Application container was not replaced: {service}",
            )

        return after

    raise RuntimeError(
        "Target release did not become ready"
    ) from last_error
