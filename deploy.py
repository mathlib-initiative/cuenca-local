"""Install a static deployment from inside the operator container."""
from contextlib import contextmanager
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time
from urllib.parse import urlsplit
import urllib.request
import uuid

HOME = Path("/root")
TOOLS = HOME / "tools"
CLUSTER = HOME / "deployment/local"
EXCHANGE = Path("/exchange")
SCOPE = "leanprover/lean4-cli"
BATTERIES = "e8e5cbcdeaa844fd93d3b5cab6b64b05f16d633b"
CLI_COMMIT = "ede83ee5d3be8ccd213d851768a67f53536c52b1"
COMMAND = [TOOLS / "current/bin/cuenca", "cluster", "--deployment", CLUSTER,
           "--secrets", HOME / "secrets", "--identity", HOME / ".ssh/cuenca"]


def write(path, value):
    path.write_text(json.dumps(value, indent=2, sort_keys=True) + "\n")


def configure(nodes, update_release=True, replace_control=False):
    CLUSTER.mkdir(parents=True, exist_ok=True)
    inventory = CLUSTER / "cluster.json"
    build = dict(deadline_seconds=1800, remote_workers=1, worker_slots=0,
                 runtime_logs="always", frontend="default")
    if not inventory.exists():
        write(inventory, dict(version=1, name="local", operator_cidrs=["172.29.79.2/32"],
                              execution=dict(min_free_bytes=2**30), nodes={}))
        settings = dict(revision_maps=True, platform_independent=False)
        project = dict(repository="https://github.com/" + SCOPE, cache=settings, build=build,
                       package_dir=".", prepare="locked")
        principal = dict(projects=["cli"], priority=1, patches=False)
        access = dict(principals=dict(ci=principal), observer=dict(projects=["cli"]))
        write(CLUSTER / "policy.json", dict(version=1, projects=dict(cli=project), access=access))
        write(CLUSTER / "controller.json", dict(reserve_bytes=2**30, request_retention_seconds=604800,
              cache_publication_wait_seconds=3600, max_unpublished_attempts=1))
        write(CLUSTER / "observer.json", dict(listen="127.0.0.1:8099", projects=["cli"]))
        store = dict(endpoint="https://s3.test:9000", bucket="builds", credentials_file="/config/credentials.json")
        write(CLUSTER / "cache-service.json", dict(listen="10.79.0.10:8096", allow_cidr="10.79.0.0/24",
              projects=dict(cli=dict(scope=SCOPE, store="private", **settings)),
              stores=dict(private=store), build_records_store="private"))
        write(CLUSTER / "secrets.json", dict(version=1, secrets=["bucket-credentials.json", "observer-token"]))
        profile = CLUSTER / "native-cache-profiles/cli"
        profile.mkdir(parents=True, exist_ok=True)
        config = b'''[[cache.service]]
name = "cuenca"
kind = "s3"
artifactEndpoint = "http://10.79.0.10:8096/artifacts"
revisionEndpoint = "http://10.79.0.10:8096/revisions"
'''
        (profile / "config.toml").write_bytes(config)
        write(profile / "profile.json", dict(config="config.toml",
              config_sha256=hashlib.sha256(config).hexdigest(), scope=SCOPE, mappings=[]))
    document = json.loads(inventory.read_bytes())
    if replace_control:
        old = document["nodes"]["control"]
        new = nodes["control"]
        if old["public_ipv4"] != new["public_ipv4"] or old["ssh_host_key"] == new["ssh_host_key"]:
            sys.exit("Expected the same control address and a new SSH host key.")
        old.update(instance_id=str(uuid.uuid4()), ssh_host_key=new["ssh_host_key"])
    for name, host in nodes.items():
        if name in document["nodes"]:
            if document["nodes"][name]["ssh_host_key"] != host["ssh_host_key"]:
                sys.exit("The pinned SSH key changed for " + name)
            continue
        node = dict(host, ssh_port=22, instance_id=str(uuid.uuid4()), role="control")
        if name != "control":
            head = name == "head"
            node.update(role="worker", slots=4, cpus=6, memory_mb=10240 if head else 5120,
                        data_gib=24 if head else 8, max_workers=1, max_running_attempts=int(head),
                        attempt_head_worker_slots=4 if head else 0)
            if head:
                node["preparation"] = dict(max_preparations=1)
        document["nodes"][name] = node
    write(inventory, document)
    if update_release:
        for name in ("release.json", "toolchains.json"):
            shutil.copyfile(EXCHANGE / name, CLUSTER / name)
    repo = CLUSTER.parent
    git = ["git", "-C", repo]
    subprocess.run([*git, "init", "-q"], check=True)
    subprocess.run([*git, "add", "local"], check=True)
    if subprocess.check_output([*git, "status", "--porcelain"]):
        subprocess.run([*git, "-c", "user.name=Local", "-c", "user.email=local@example.invalid",
                        "commit", "-qm", "Configure the local cluster"], check=True)


def verified(url, sha, limit):
    origin = urlsplit(url)
    if origin.scheme != "https" or not origin.hostname or origin.username is not None or origin.query or origin.fragment:
        sys.exit("Expected a public HTTPS release URL")
    with urllib.request.urlopen(url, timeout=90) as response:
        data = response.read(limit + 1)
    if len(data) > limit or hashlib.sha256(data).hexdigest() != sha:
        sys.exit("Release digest or size mismatch")
    return data


def install_tools():
    pin = json.loads((EXCHANGE / "release.json").read_bytes())
    url, sha = pin["manifest_url"], pin["manifest_sha256"]
    manifest = json.loads(verified(url, sha, 1024**2))
    if manifest["runtime"]["architecture"] != "arm64":
        sys.exit("This Colima cluster requires an arm64 release.")
    installer = manifest["artifacts"]["installer"]
    data = verified(installer["url"], installer["sha256"], 1024**2)
    if len(data) != installer["bytes"]:
        sys.exit("Installer size mismatch")
    path = HOME / "install.py"
    path.write_bytes(data)
    subprocess.run(["python3", "-I", path, "--manifest", url, "--sha256", sha, "--prefix", TOOLS], check=True)


def cluster(*args):
    print("cluster", *args, flush=True)
    if args[0] == "status":
        # Keep handshake times without printing peer identifiers.
        result = subprocess.run([*COMMAND, *args], stdout=subprocess.PIPE, text=True)
        print(re.sub(r"(?m)^[A-Za-z0-9+/]{43}=\s+(\d+)$", r"Peer handshake: \1", result.stdout), end="")
    else:
        result = subprocess.run([*COMMAND, *args])
    if result.returncode:
        sys.exit(f"cluster {args[0]} failed ({result.returncode})")


def install(nodes, action):
    if action in ("up", "upgrade"):
        install_tools()
    configure(nodes, update_release=action != "add-worker")
    release = subprocess.check_output([*COMMAND, "release"], text=True).strip()
    cluster("check", "--offline", "--release", release)
    cluster("check", "--release", release)
    cluster("apply", release, *(["--full"] if action == "upgrade" else []))
    if action != "add-worker":
        cluster("services", "cache")
        cluster("services", "observer")
        shutil.copy2(EXCHANGE / "cuenca-client", HOME / "cuenca-client")
    cluster("services", "list")
    cluster("status")
    (HOME / "installed").touch()


def rotate_head(nodes):
    current = json.loads((CLUSTER / "cluster.json").read_bytes())["nodes"]["head"]
    if current["ssh_host_key"] != nodes["head"]["ssh_host_key"]:
        sys.exit("Head SSH key changed")
    release = subprocess.check_output([*COMMAND, "release"], text=True).strip()
    cluster("drain", "head", "--wait")
    ssh = ["ssh", "-oBatchMode=yes", "-oStrictHostKeyChecking=yes",
           "-i", HOME / ".ssh/cuenca", "root@" + current["public_ipv4"]]
    fingerprint = [*ssh, "sha256sum /etc/cuenca/identity/cert.pem"]
    before = subprocess.check_output(fingerprint)
    subprocess.run([*ssh, "systemctl stop cuenca-attempts.path cuenca-host.service && "
                     "rm -r /etc/cuenca/identity"], check=True)
    cluster("apply", release, "--full")
    if before == subprocess.check_output(fingerprint):
        sys.exit("Head certificate did not change")
    cluster("undrain", "head")
    cluster("status")


def summarize(folder, elapsed, clean=False, require_count=False, *, project="cli", commit=CLI_COMMIT):
    status = json.loads((folder / "result.json").read_bytes())
    result = status["result"]
    receipt = json.loads((folder / "collection.json").read_bytes())
    if (result["request_id"] != folder.name or result["commit"] != commit or result["project"] != project
            or result["state"] != "succeeded" or result["settled"] is not True
            or result["cache"] != "published" or receipt["cache_state"] != "published"):
        sys.exit("The request did not succeed with a settled publication. See " + str(folder))
    count = receipt["cache"]["artifact_count"]
    if count < 1 or receipt["cache"]["artifact_bytes"] < 1:
        sys.exit("The client received no cache artifacts. See " + str(folder))
    report = {k: result[k] for k in ("request_id", "commit", "start", "queued_seconds",
                                     "build_seconds", "workers", "remote_jobs", "cache")}
    attempts = status.get("controller", {}).get("attempts", [])
    if attempts:
        last = attempts[-1]
        if result["start"] == "cold":
            report["template_miss"] = last["result"].get("template_miss")
        if last.get("started") and last.get("ended"):
            elapsed_build = datetime.fromisoformat(last["ended"]) - datetime.fromisoformat(last["started"])
            report["attempt_seconds"] = round(elapsed_build.total_seconds(), 3)
    if require_count or "accepted_artifacts" in result:
        accepted = result.get("accepted_artifacts")
        ack = status["controller"]["cache"]["ack"]
        if type(accepted) is not int or accepted != count or ack.get("accepted_artifacts") != accepted:
            sys.exit("The publication, result and export must agree on a positive artifact count")
        report["accepted_artifacts"] = accepted
    report.update(clean_project=clean, verified_artifacts=count, verified_bytes=receipt["cache"]["artifact_bytes"],
                  submit_to_settlement_seconds=round(elapsed, 3))
    write(folder / "summary.json", report)
    print(json.dumps(report), flush=True)
    return report


def artifact_set(folder):
    cache = folder / "cache"
    artifacts = {}
    for path in (cache / "artifacts").iterdir():
        with path.open("rb") as stream:
            artifacts[path.name] = dict(bytes=path.stat().st_size,
                                        sha256=hashlib.file_digest(stream, "sha256").hexdigest())
    manifest = json.loads((cache / "manifest.json").read_bytes())
    if not artifacts or artifacts != manifest["artifacts"] or len(artifacts) != manifest["artifact_count"]:
        sys.exit("The collected files differ from the export manifest")
    return artifacts


def check_reuse(result, log):
    if result["start"] not in ("snapshot", "live") or result["remote_jobs"] != 0 or "Built Cli" in log:
        sys.exit("Expected template reuse without compilation")
    if "removed the build directory of the root package" in log:
        sys.exit("Unexpected root build directory removal")
    print("Template reused without compilation.", flush=True)


@contextmanager
def client_connection():
    ssh = ["ssh", "-S", "/tmp/forward-" + uuid.uuid4().hex, "-i", HOME / ".ssh/cuenca",
           "-oBatchMode=yes", "-oStrictHostKeyChecking=yes", "-oExitOnForwardFailure=yes"]
    host = "root@" + json.loads((CLUSTER / "cluster.json").read_bytes())["nodes"]["control"]["public_ipv4"]
    client = [HOME / "cuenca-client", "--url", "http://127.0.0.1:18097",
              "--token-file", HOME / ".local/state/cuenca/local/credentials/principal-ci",
              "--cache-origin", "https://s3.test:9000"]
    subprocess.run([*ssh, "-MfNT", "-L", "127.0.0.1:18097:127.0.0.1:8097", host], check=True)
    try:
        yield client
    finally:
        subprocess.run([*ssh, "-O", "exit", host], check=True)


def add_batteries():
    """Add the Batteries project, a wide library target, to the cluster. It uses the same Lean version as the CLI project."""
    scope = "leanprover-community/batteries"
    policy = json.loads((CLUSTER / "policy.json").read_bytes())
    observer = json.loads((CLUSTER / "observer.json").read_bytes())
    cache = json.loads((CLUSTER / "cache-service.json").read_bytes())
    if "batteries" in policy["projects"]:
        sys.exit("Use a disposable CLI experiment without a Batteries project.")
    policy["projects"]["batteries"] = dict(policy["projects"]["cli"], repository="https://github.com/" + scope)
    policy["access"]["principals"]["ci"]["projects"].append("batteries")
    policy["access"]["observer"]["projects"].append("batteries")
    observer["projects"].append("batteries")
    cache["projects"]["batteries"] = dict(cache["projects"]["cli"], scope=scope)
    profiles = CLUSTER / "native-cache-profiles"
    profile = profiles / "batteries"
    profile.mkdir()
    shutil.copyfile(profiles / "cli/config.toml", profile / "config.toml")
    config = json.loads((profiles / "cli/profile.json").read_bytes())
    write(profile / "profile.json", dict(config, scope=scope, mappings=[]))
    write(CLUSTER / "cache-service.json", cache)
    write(CLUSTER / "observer.json", observer)
    write(CLUSTER / "policy.json", policy)


def small(rebuild=False, once=False, require_count=False, named=False, batteries=False, request_id=None):
    project, commit, target = ("batteries", BATTERIES, "Batteries") if batteries else ("cli", CLI_COMMIT, "Cli")
    results = HOME / "results"
    results.mkdir(exist_ok=True)
    reports = []
    policy = json.loads((CLUSTER / "policy.json").read_bytes())
    expected = policy["projects"][project]["build"].get("frontend")
    with client_connection() as client:
        for clean in ((rebuild,) if once else (rebuild, False)):
            request = request_id or project + "-" + uuid.uuid4().hex
            folder = results / request
            print("Submitting", request, flush=True)
            start = time.monotonic()
            flags = ["--clean-project"] if clean else []
            if named:
                flags += ["--target", target]
            subprocess.run([*client, "submit", project, commit, "--request-id", request, *flags],
                           stdout=subprocess.DEVNULL, check=True)
            wait = subprocess.run([*client, "wait", request, "--timeout", "3600", "--quiet"],
                                  stdout=subprocess.DEVNULL)
            elapsed = time.monotonic() - start
            if once:
                print("Client wait returned at", time.time(), flush=True)
            collect = subprocess.run([*client, "collect", request, "--output", folder, "--cache"],
                                     stdout=subprocess.DEVNULL)
            if wait.returncode or collect.returncode:
                sys.exit(f"{request} failed. wait={wait.returncode}, collect={collect.returncode}")
            reports.append(summarize(folder, elapsed, clean, require_count, project=project, commit=commit))
            if expected:
                run = json.loads((folder / "result.json").read_bytes())["controller"]["attempts"][-1]["result"]
                if run.get("frontend") != expected:
                    sys.exit("The attempt ran a different frontend than the selected policy")
                counts = {h["participant"]: h["jobs"] for h in run.get("hosts", [])}
                print("Verified", project, expected, "jobs", counts, flush=True)
    cluster("status")
    if named and not once:
        first, second = [results / report["request_id"] for report in reports]

        def attempt(folder):
            return json.loads((folder / "result.json").read_bytes())["controller"]["attempts"][-1]

        if batteries:
            run = attempt(first)["result"]
            participants = {h["participant"] for h in run.get("hosts", []) if h["jobs"] > 0}
            if ("head" not in participants or not any(p.startswith("worker-") for p in participants)
                    or reports[0]["verified_artifacts"] != 200 or run["remote_jobs"] != 400):
                sys.exit("Expected both machines to build and pack all 200 Batteries modules")
        if attempt(second)["result"].get("template") != attempt(first)["name"]:
            sys.exit("The repeat did not use the named target's template")
        check_reuse(reports[-1], (second / "build.log").read_text(errors="replace"))
        if (artifact_set(first) != artifact_set(second) or
                (first / "cache/outputs.jsonl").read_bytes() != (second / "cache/outputs.jsonl").read_bytes()):
            sys.exit("The named target changed the map or artifacts on repeat")
        print("Named target reused its own template with identical exports")
    return reports[-1]


def verify_recovery(request):
    previous = HOME / "results" / request
    with tempfile.TemporaryDirectory() as tmp, client_connection() as client:
        restored = Path(tmp) / "restored"
        subprocess.run([*client, "collect", previous.name, "--output", restored, "--cache"],
                       check=True, stdout=subprocess.DEVNULL)
        if (artifact_set(previous) != artifact_set(restored) or
                (previous / "cache/outputs.jsonl").read_bytes() != (restored / "cache/outputs.jsonl").read_bytes()):
            sys.exit("The recovered cache differs from the original export.")
    print("Recovered the previous build with identical outputs and artifacts.", flush=True)
    small(rebuild=True, once=True, require_count=True)


if __name__ == "__main__":
    os.umask(0o077)
    if sys.argv[1] == "client":
        with client_connection() as client:
            sys.exit(subprocess.run([*client, *sys.argv[2:]], cwd=HOME).returncode)
    elif sys.argv[1] == "status":
        if (HOME / "installed").exists():
            cluster("status")
        else:
            print("The machines are up. Cluster installation has not finished.")
    elif sys.argv[1] == "batteries":
        add_batteries()
        install(json.loads(sys.argv[2]), "upgrade")
        small(named=True, batteries=True, require_count=True)
    elif sys.argv[1] in ("small", "named", "rebuild", "once"):
        small(rebuild=sys.argv[1] == "rebuild", once=sys.argv[1] == "once", named=sys.argv[1] == "named")
    elif sys.argv[1] == "rotate-head":
        rotate_head(json.loads(sys.argv[2]))
    elif sys.argv[1] == "before-replacement":
        small(once=True, request_id=sys.argv[2])
    elif sys.argv[1] in ("recover", "replace-control-host"):
        replacing = sys.argv[1] == "replace-control-host"
        if replacing:
            configure(json.loads(sys.argv[2]), update_release=False, replace_control=True)
        release = subprocess.check_output([*COMMAND, "release"], text=True).strip()
        if replacing:
            cluster("check", "--offline", "--release", release)
        cluster("apply", release, "--full")
        cluster("services", "cache")
        cluster("services", "observer")
        cluster("status")
        if replacing:
            verify_recovery(sys.argv[3])
    else:
        install(json.loads(sys.argv[2]), sys.argv[1])
