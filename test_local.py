"""Check the lifecycle without Docker, or run a real disposable test with --live."""
from contextlib import redirect_stdout
import io
import json
from pathlib import Path
import sys
import tempfile
from unittest import mock
import uuid

import local
import deploy


def context_guard():
    endpoint = "unix://" + str(Path.home() / ".colima/cuenca-example/docker.sock")
    mounts = f"{local.ROOT} virtiofs rw\n{local.ROOT.parent}/cuenca virtiofs ro\n"
    for socket, daemon, shares in (
        ("unix:///var/run/docker.sock", local.CONTEXT, mounts),
        (endpoint, "colima", mounts),
        (endpoint, local.CONTEXT, mounts + "/Users virtiofs rw\n"),
        (endpoint, local.CONTEXT, mounts.replace(" ro", " rw")),
    ):
        with mock.patch.object(local, "docker", side_effect=[socket, daemon]), \
                mock.patch.object(local.subprocess, "check_output", return_value=shares):
            try:
                local.check_vm()
            except SystemExit:
                continue
            raise AssertionError("accepted another VM or invalid mounts")


def lifecycle(live):
    first = "test-" + uuid.uuid4().hex[:12]
    second = first + "-copy"
    try:
        local.create(first)
        a = local.Experiment(first)
        a.up()
        a.up()
        if live:
            a.exec("control", "mountpoint", "-q", "/var/lib/cuenca-control")
            for r in ("control", "head"):
                a.exec(r, "systemd-run", "--quiet", "--wait", "-p", "MemoryMax=32M",
                       "-p", "DynamicUser=yes", "-p", "LoadCredential=probe:/etc/hostname",
                       "/bin/sh", "-c", 'test -r "$CREDENTIALS_DIRECTORY/probe"')
                a.exec(r, "sh", "-ec", "ip link add probe type wireguard && ip link del probe")
            for r, p in markers.items():
                a.exec(r, "touch", p)
            a.exec("head", "sh", "-ec", """
                fallocate -l 16M /var/lib/cuenca-data.img
                printf probe | dd of=/var/lib/cuenca-data.img conv=notrunc status=none
            """)
        else:
            a.scenario("add-worker")
            assert a.running()
        try:
            local.create(second, a)
        except SystemExit:
            pass
        else:
            raise AssertionError("copied a live experiment")
        a.down()
        a.down()
        assert a.complete() and not a.resources("container") and not a.resources("network")
        local.create(second, a)
        b = local.Experiment(second)
        assert b.complete() and not a.resources("volume").intersection(b.resources("volume"))
        assert a.hosts == b.hosts
        b.up()
        if live:
            b.exec("head", "sh", "-ec", """
                image=/var/lib/cuenca-data.img
                test "$(head -c 5 "$image")" = probe
                test "$(stat -c %s "$image")" = 16777216
                test "$(stat -c %b "$image")" -ge 32768
            """)
            for r, p in markers.items():
                b.exec(r, "rm", p)
        try:
            a.up()
        except SystemExit:
            pass
        else:
            raise AssertionError("started both copies")
        b.down()
        a.up()
        if live:
            for r, p in markers.items():
                a.exec(r, "test", "-f", p)
        else:
            a.down()
            b.destroy()
            local.create(second, a, empty_control=True)
            assert local.Experiment(second).recover
            original = a.volume("control-state")
            a.replace_control()
            recovered = local.Experiment(first)
            assert recovered.complete() and recovered.recover
            assert recovered.volume("control-state") != original
            assert original in recovered.resources("volume")
            # A record can store the replacement count as a boolean.
            record = json.loads(recovered.file.read_text())
            local.save(recovered.file, dict(record, replacement=True, recover=False))
            local.Experiment(first).replace_control()
            again = local.Experiment(first)
            assert again.complete() and again.recover
            volumes = {original, recovered.volume("control-state"), again.volume("control-state")}
            assert len(volumes) == 3 and volumes <= again.resources("volume")
    finally:
        for name in (second, first):
            if local.metadata(name).exists():
                local.Experiment(name).destroy()


markers = {"operator": "/root/probe", "control": "/var/lib/cuenca-control/probe",
           "head": "/var/lib/probe"}


class Docker:
    """Model only resource names, labels and lifetime."""
    def __init__(self):
        self.objects = {"network": {}, "volume": {}, "container": {}}

    def __call__(self, *args, **kwargs):
        kind = args[0]
        if kind in ("ps", "exec", "stop", "build"):
            return ""
        if kind == "run":
            if "--rm" not in args:
                self.objects["container"][args[args.index("--name")+1]] = args[args.index("--label")+1]
        elif kind == "rm":
            del self.objects["container"][args[1]]
        elif args[1] == "create":
            self.objects[kind][args[-1]] = args[args.index("--label")+1]
        elif args[1] == "rm":
            del self.objects[kind][args[-1]]
        else:
            assert args[1] == "ls"
            label = args[args.index("--filter")+1].removeprefix("label=")
            return "\n".join(k for k, v in self.objects[kind].items() if v.startswith(label))
        return ""


def evidence(folder):
    """A terminal build can still have a pending or refused publication."""
    result = dict(request_id=folder.name, project="cli", commit=deploy.CLI_COMMIT, state="succeeded",
                  start="cold", workers=0, remote_jobs=0, queued_seconds=1, build_seconds=3,
                  settled=True, cache="published")
    deploy.write(folder / "collection.json", dict(cache_state="published",
                 cache=dict(artifact_count=1, artifact_bytes=123)))
    deploy.write(folder / "result.json", dict(result=result))
    deploy.summarize(folder, 6)
    summary = json.loads((folder / "summary.json").read_bytes())
    assert summary["verified_artifacts"] == 1 and summary["verified_bytes"] == 123
    for accepted, acknowledged in ((1, 1), (None, 1), (1, 2), (2, 2), (0, 0)):
        deploy.write(folder / "result.json", dict(result=dict(result, accepted_artifacts=accepted),
                     controller=dict(cache=dict(ack=dict(accepted_artifacts=acknowledged)))))
        try:
            deploy.summarize(folder, 6, require_count=True)
        except SystemExit:
            assert (accepted, acknowledged) != (1, 1)
        else:
            assert (accepted, acknowledged) == (1, 1)
    for change in (dict(cache="refused"), dict(settled=False), dict(state="failed"), dict(commit="other")):
        deploy.write(folder / "result.json", dict(result={**result, **change}))
        try:
            deploy.summarize(folder, 6)
        except SystemExit:
            continue
        raise AssertionError("accepted invalid evidence")
    deploy.write(folder / "result.json", dict(result=result))
    deploy.write(folder / "collection.json", dict(cache_state="published",
                 cache=dict(artifact_count=0, artifact_bytes=0)))
    try:
        deploy.summarize(folder, 6)
    except SystemExit:
        return
    raise AssertionError("accepted an empty publication")


def example_config(folder):
    """Build the deployment in a scratch repository without starting a machine."""
    exchange = folder / "exchange"
    exchange.mkdir()
    for name in ("release.json", "toolchains.json"):
        (exchange / name).write_text("{}")
    hosts = {name: dict(ssh_host_key="test") for name in ("head", "control")}
    hosts["control"]["public_ipv4"] = local.NET + str(local.ADDRESSES["control"])
    directory = folder / "deployment/local"
    with mock.patch.multiple(deploy, CLUSTER=directory, EXCHANGE=exchange):
        deploy.configure(hosts)
        policy = json.loads((directory / "policy.json").read_bytes())
        project = policy["projects"]["cli"]
        assert project["build"]["frontend"] == "default"
        assert project["prepare"] == "locked" and project["package_dir"] == "."
        inventory = directory / "cluster.json"
        initial = json.loads(inventory.read_bytes())["nodes"]
        hosts["worker"] = dict(ssh_host_key="test")
        deploy.configure(hosts, update_release=False)
        added = json.loads(inventory.read_bytes())["nodes"]
        assert all(initial[name] == added[name] for name in initial)
        assert added["worker"]["max_running_attempts"] == 0
        assert added["head"]["max_running_attempts"] == 1
        assert added["worker"]["data_gib"] < added["head"]["data_gib"]
        hosts["control"]["ssh_host_key"] = "replacement"
        try:
            deploy.configure(hosts, update_release=False)
        except SystemExit as error:
            assert "pinned SSH key changed" in str(error)
        else:
            raise AssertionError("accepted a changed key during normal installation")
        deploy.configure(hosts, update_release=False, replace_control=True)
        replaced = json.loads(inventory.read_bytes())["nodes"]
        assert replaced["control"]["instance_id"] != added["control"]["instance_id"]
        assert replaced["control"]["ssh_host_key"] == "replacement"
        assert all(replaced[name] == added[name] for name in ("head", "worker"))


def client_arguments():
    with mock.patch.object(local, "check_vm"), mock.patch.object(local, "Experiment") as exp, \
            mock.patch.object(sys, "argv", ["local.py", "client", "example", "submit", "cli", deploy.CLI_COMMIT, "--follow"]):
        local.main()
        exp.return_value.operator.assert_called_once_with("client", "submit", "cli", deploy.CLI_COMMIT, "--follow")


if __name__ == "__main__":
    if sys.argv[1:] == ["--live"]:
        local.check_vm()
        local.STATE.mkdir(exist_ok=True, mode=0o700)
        with (local.STATE / ".lock").open("a") as lock:
            local.fcntl.flock(lock, local.fcntl.LOCK_EX)
            lifecycle(True)
    elif len(sys.argv) == 1:
        context_guard()
        model = Docker()
        with tempfile.TemporaryDirectory(dir=local.ROOT) as folder, redirect_stdout(io.StringIO()), \
                mock.patch.object(local, "STATE", Path(folder)), mock.patch.object(local, "docker", model):
            lifecycle(False)
            assert not any(model.objects.values())
            evidence(Path(folder))
            example_config(Path(folder))
            client_arguments()
    else:
        sys.exit("Use --live for the Docker test or no arguments for the model.")
    print("PASS", "Docker" if len(sys.argv) > 1 else "resource model and synthetic evidence")
