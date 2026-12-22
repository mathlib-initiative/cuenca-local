"""Copy source into the disposable builder without mounting a checkout."""
import json
from pathlib import Path
import re
import subprocess

def upstream():
    return json.loads(Path(__file__).with_name("lean-upstream.json").read_bytes())


def snapshot(source, commit):
    """Send one committed source tree, without Git history or untracked files."""
    def git(*args, data=None):
        return subprocess.check_output(["git", "-C", source, *args], input=data)

    revision = git("rev-parse", "--verify", "--end-of-options", commit + "^{commit}").strip()
    tree = git("rev-parse", revision + b"^{tree}")
    objects = git("ls-tree", "-rt", "--format=%(objectname)", revision)
    data = git("pack-objects", "--stdout", data=revision + b"\n" + tree + objects)
    return revision.decode(), data


def send(exp, source, commit, dest):
    revision, data = snapshot(source, commit)
    print("Stage", dest, revision, flush=True)
    exp.exec("builder", "sh", "-ec", """
        git init -q "$1"
        cd "$1"
        git unpack-objects -q
        echo "$2" > .git/shallow
        git checkout -q --detach "$2"
        git rev-parse HEAD
    """, "stage", dest, revision, data=data, show=True)


def prepare(exp, args, docker, root):
    exp.exec("operator", "sh", "-ec", """
        cd /exchange
        rm -f release.json cuenca-client
    """)
    source = args.source.resolve(strict=True)
    args.commit = subprocess.check_output(["git", "-C", source, "rev-parse", "HEAD"], text=True).strip()
    raw = subprocess.check_output(["git", "-C", source, "show", args.commit + ":deploy/runtime/sources.json"])
    version = json.loads(raw)["go_version"].removeprefix("go")
    if not re.fullmatch(r"1\.\d+\.\d+", version):
        raise SystemExit("Expected a pinned Go release.")
    image = docker("build", "-q", "--build-arg", "GO_VERSION=" + version, "-",
                   data=(root / "Builderfile").read_bytes())
    name = exp.resource("builder")
    docker("run", "--rm", "-d", "--name", name, "--label", exp.label, "--network", exp.prefix,
           "--privileged", "--cgroupns=private", "--tmpfs", "/var/lib/docker:exec,size=5g",
           "-e", "GOCACHE=/toolchain/go-cache",
           "--tmpfs", "/toolchain:exec,size=15g", *exp.mount("exchange"), image)
    try:
        exp.exec("operator", "cp", "/root/secrets/bucket-credentials.json", "/exchange/")
        exp.trust_storage("builder")
        send(exp, args.source, args.commit, "/cuenca")
        exp.exec("builder", "sh", "-ec", "cat >/upstream.json", data=json.dumps(upstream()).encode())
        exp.exec("builder", "sh", "-ec", """
            cd /cuenca
            python3 -m venv .venv
            .venv/bin/pip install -q -r deploy/requirements-storage.txt
            exec .venv/bin/python -
        """, "stage", data=(root / "build.py").read_bytes(), show=True)
    finally:
        try:
            docker("stop", name)
        finally:
            exp.exec("operator", "rm", "-f", "/exchange/bucket-credentials.json")
