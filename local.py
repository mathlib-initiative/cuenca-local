#!/usr/bin/env python3
"""Manage one local Cuenca experiment at a time."""
import argparse
import fcntl
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import uuid
import stage

ROOT = Path(__file__).resolve().parent
STATE = ROOT / "state"
CONTEXT = "colima-cuenca-example"
LABEL = "dev.cuenca.local"
NET = "172.29.79."
ADDRESSES = {"operator": 2, "bucket": 3, "control": 10, "head": 20, "worker": 30, "lender": 40}
MINIO = "chainguard/minio@sha256:3f68735e2d7b7b24e6e10376443d54dea01645333c645f28cf6184882bc3ac4e"
DISKS = {"operator": "/root", "control-state": "/var/lib/cuenca-control",
         "bucket": "/data", "exchange": "/exchange"}
for host in ("control", "head", "worker"):
    for directory in ("etc", "var", "usr", "opt", "root"):
        DISKS[host + "-" + directory] = "/" + directory
for host in ("head", "worker"):
    DISKS[host + "-opt"] = "/software-disk"
LENDER = {name.replace("worker-", "lender-"): path
          for name, path in DISKS.items() if name.startswith("worker-")}


def docker(*args, data=None, show=False):
    result = subprocess.run(["docker", "--context", CONTEXT, *args], check=True,
                            input=data, stdout=None if show else subprocess.PIPE)
    return "" if show else result.stdout.decode().strip()


def check_vm():
    endpoint = docker("context", "inspect", CONTEXT, "--format", "{{.Endpoints.docker.Host}}")
    expected = "unix://" + str(Path.home() / ".colima/cuenca-example/docker.sock")
    if endpoint != expected or docker("info", "--format", "{{.Name}}") != CONTEXT:
        sys.exit("Refusing to use Docker outside the cuenca-example profile.")
    mounts = subprocess.check_output(
        ["colima", "ssh", "--profile", "cuenca-example", "--", "findmnt", "-rno",
         "TARGET,FSTYPE,VFS-OPTIONS", "-t", "virtiofs,9p,fuse.sshfs"], text=True)
    found = sorted((path, kind, flags.split(",")[0])
                   for path, kind, flags in (line.split() for line in mounts.splitlines()))
    if found != sorted([(str(ROOT), "virtiofs", "rw"),
                        (str(ROOT.parent / "cuenca"), "virtiofs", "ro")]):
        sys.exit("Unexpected VM mounts. Stop the cuenca-example profile and run ./vm.")


def metadata(name):
    if not re.fullmatch("[a-z][a-z0-9-]{0,31}", name):
        sys.exit("Use a name of up to 32 lowercase letters, digits or hyphens. Start with a letter.")
    path = STATE / (name + ".json")
    if path.is_symlink():
        sys.exit("Experiment records cannot be links.")
    return path


def save(path, record):
    temporary = path.with_suffix(".new")
    with temporary.open("x") as output:
        json.dump(record, output)
    temporary.replace(path)


class Experiment:
    def __init__(self, name):
        self.file = metadata(name)
        self.name = name
        if not self.file.is_file():
            sys.exit(f"No experiment named {name}")
        record = json.loads(self.file.read_text())
        self.prefix = "cuenca-example-" + uuid.UUID(record["id"]).hex
        self.image = record["image"]
        self.label = LABEL + "=" + self.prefix
        self.ready = record["ready"]
        self.hosts = ["control", "head"]
        if record.get("worker"):
            self.hosts.append("worker")
        self.recover = record.get("recover", False)
        self.replacement = int(record.get("replacement", 0))  # Older records use a boolean.
        self.lender = record.get("lender", False)
        self.disks = DISKS | LENDER if self.lender else DISKS
        self.var_images = record.get("var_images", [])
        self.software_on_var = record.get("software_on_var", False)

    def resource(self, role):
        return self.prefix + "-" + role

    def resources(self, kind, *, running=False):
        options = ["--filter", "label=" + self.label]
        field = "{{.Name}}"
        if kind == "container":
            field = "{{.Names}}"
            if not running:
                options.append("-a")
        return set(docker(kind, "ls", *options, "--format", field).splitlines())

    def complete(self):
        expected = {self.resource(d) for d in self.disks}
        if any(not self.var_image(role).is_file() for role in self.var_images):
            return False
        expected.update(self.control_volume(i) for i in range(1, self.replacement + 1))
        return self.ready and self.resources("volume") == expected

    def var_image(self, role):
        if role not in ("control", "worker", "head", "lender"):
            raise ValueError("Unexpected machine")
        return STATE / self.prefix / (role + ".img")

    def add_control_image(self):
        """Give a stopped experiment a sparse /var for its control node."""
        image = self.var_image("control")
        if self.resources("container") or "control" in self.var_images or image.exists():
            sys.exit("Expected a stopped experiment without a control image.")
        image.parent.mkdir(mode=0o700, exist_ok=True)
        docker("run", "--rm", "--label", self.label, "--mount",
               f"type=bind,src={image.parent},dst=/disks", self.image, "sh", "-ec", """
                   umask 077
                   apt-get update -qq
                   DEBIAN_FRONTEND=noninteractive apt-get -qy install --no-install-recommends e2fsprogs
                   truncate -s 44G /disks/control.img
                   mkfs.ext4 -q -m 0 -E nodiscard,lazy_itable_init=1,lazy_journal_init=1 /disks/control.img
               """)
        self.var_images = [*self.var_images, "control"]
        save(self.file, dict(json.loads(self.file.read_text()), var_images=self.var_images))

    def running(self):
        roles = ["operator", "bucket", *self.hosts]
        if self.lender:
            roles.append("lender")
        return self.resources("container", running=True) == {self.resource(r) for r in roles}

    def exec(self, role, *args, **kwargs):
        return docker("exec", "-i", self.resource(role), *args, **kwargs)

    def control_volume(self, number):
        return self.resource("replacement" if number == 1 else f"replacement-{number}")

    def volume(self, disk):
        if disk == "control-state" and self.replacement:
            return self.control_volume(self.replacement)
        return self.resource(disk)

    def mount(self, disk):
        target = self.disks[disk]
        if disk == "control-state" and "control" in self.var_images:
            # Keep state outside the tree copied to the new /var.
            target = "/control-state"
        return ["--mount", f"type=volume,src={self.volume(disk)},dst={target}"]

    def replace_control(self):
        if self.resources("container") or not self.complete() or self.recover:
            sys.exit("Use a complete, stopped experiment with no pending recovery.")
        docker("run", "--rm", "--network", "none", "--label", self.label,
               *self.mount("operator"), self.image, "test", "-f", "/root/installed")
        record = json.loads(self.file.read_text())
        docker("volume", "create", "--label", self.label, self.control_volume(self.replacement + 1))
        record.update(replacement=self.replacement + 1, recover=True)
        save(self.file, record)
        print("Kept the old volume offline. Run up to recover on the new volume.")

    def trust_storage(self, role):
        cert = self.exec("operator", "cat", "/root/secrets/local.crt")
        self.exec(role, "sh", "-ec", """
            cat > /usr/local/share/ca-certificates/experiment.crt
            update-ca-certificates >/dev/null
        """, data=(cert + "\n").encode())

    def storage(self, args):
        setup = (ROOT / "storage.py").read_bytes()
        docker("run", "--rm", "-i", "--label", self.label, "--network", "none",
               *self.mount("operator"), *self.mount("bucket"), self.image,
               "python3", "-", "initialize", data=setup)
        docker(*args, *self.mount("bucket"), "--network-alias", "s3.test",
               "--network-alias", "releases.s3.test", "--log-driver", "none",
               "-e", "MINIO_ROOT_USER_FILE=/data/access_key",
               "-e", "MINIO_ROOT_PASSWORD_FILE=/data/secret_key",
               "-e", "MINIO_DOMAIN=s3.test", "-e", "MINIO_SITE_REGION=auto",
               "-e", "MINIO_BROWSER=off", MINIO, "server", "--quiet",
               "--certs-dir", "/data/tls", "/data/objects")
        self.trust_storage("operator")
        self.exec("operator", "curl", "-fsS", "--retry", "10", "--retry-delay", "1",
                  "--retry-all-errors", "--max-time", "5", "https://s3.test:9000/minio/health/live")
        self.exec("operator", "python3", "-", "configure", data=setup)

    def start(self, role):
        name = self.resource(role)
        args = ["run", "-d", "--name", name, "--hostname", role, "--label", self.label,
                "--network", self.prefix, "--ip", NET + str(ADDRESSES[role])]
        if role == "bucket":
            return self.storage(args)
        if role == "operator":
            docker(*args, *self.mount("operator"), *self.mount("exchange"), "--init", "--stop-signal", "SIGTERM",
                   self.image, "sleep", "infinity")
            self.exec(role, "sh", "-ec", """
                umask 077
                mkdir -p /root/.ssh
                test -s /root/.ssh/cuenca || ssh-keygen -q -t ed25519 -N '' -f /root/.ssh/cuenca
            """)
            return
        for disk in self.disks:
            if disk.startswith(role + "-"):
                args += self.mount(disk)
        if role in self.var_images:
            args += ["--mount", f"type=bind,src={self.var_image(role)},dst=/var.img"]
        if self.software_on_var and role in self.var_images and role != "control":
            args += ["--env", "CUENCA_LOCAL_SOFTWARE_ON_VAR=1"]
        docker(*args, "--privileged", "--cgroupns=private", "--tmpfs", "/run",
               "--tmpfs", "/tmp:exec,mode=1777", "--stop-timeout", "120",
               self.image, "sh", "-ec", """
                   # LoadCredential needs propagation between systemd's
                   # namespaces. This tmpfs belongs only to this container.
                   mount --make-shared /run
                   # Give each machine its own ext4 filesystem when
                   # the VM disk cannot hold another experiment's reservations.
                   if test -f /var.img; then
                       # Docker does not add device nodes for new loop
                       # devices after container creation. Three hosts
                       # with three disks each need more than eight.
                       for n in 8 9 10 11; do
                           test -b "/dev/loop$n" || mknod -m 600 "/dev/loop$n" b 7 "$n"
                       done
                       mount -t ext4 -o loop /var.img /mnt
                       if ! test -e /mnt/.seeded; then
                           cp -a /var/. /mnt
                           touch /mnt/.seeded
                       fi
                       if mountpoint -q /control-state; then
                           mkdir -p /mnt/lib/cuenca-control
                           mount --move /control-state /mnt/lib/cuenca-control
                       fi
                       mount --move /mnt /var
                   fi
                   # Cuenca supports a separate /opt. Compress the software
                   # and temporary archives on disk, including during install.
                   if test -d /software-disk; then
                       disk=/software-disk/opt.img
                       if test "${CUENCA_LOCAL_SOFTWARE_ON_VAR:-}" = 1; then
                           disk=/var/lib/cuenca-example-opt.img
                       fi
                       if ! test -f "$disk"; then
                           truncate -s 32G "$disk.new"
                           mkfs.btrfs -q "$disk.new"
                           mv "$disk.new" "$disk"
                       fi
                       mount -t btrfs -o loop,compress-force=zstd:12,discard=sync "$disk" /opt
                   fi
                   test -s /etc/ssh/ssh_host_ed25519_key ||
                       ssh-keygen -q -t ed25519 -N '' -f /etc/ssh/ssh_host_ed25519_key
                   exec /sbin/init
               """)
        if role == "lender":
            # Only the owner has console access. Never authorize operator SSH.
            self.exec(role, "timeout", "60", "sh", "-ec",
                      "until systemctl is-active --quiet ssh 2>/dev/null; do sleep 1; done")
            self.trust_storage(role)
            return
        public = self.exec("operator", "cat", "/root/.ssh/cuenca.pub")
        self.exec(role, "sh", "-ec", """
            umask 077
            mkdir -p /root/.ssh
            cat > /root/.ssh/authorized_keys
            timeout 60 sh -c 'until systemctl is-active --quiet ssh 2>/dev/null; do sleep 1; done'
            systemctl is-active --quiet ssh
        """, data=(public + "\n").encode())
        key = self.exec(role, "cat", "/etc/ssh/ssh_host_ed25519_key.pub")
        address = NET + str(ADDRESSES[role])
        self.exec("operator", "sh", "-ec", "cat >> /root/.ssh/known_hosts",
                  data=f"{address} {key}\n".encode())
        self.exec("operator", "ssh", "-oBatchMode=yes", "-oStrictHostKeyChecking=yes",
                  "-oConnectTimeout=5", "-i", "/root/.ssh/cuenca", "root@" + address,
                  "test -f /sys/fs/cgroup/cgroup.controllers && systemctl is-active ssh")
        if role == "control":
            self.exec(role, "sh", "-ec", """
                mountpoint -q /var/lib/cuenca-control
                # Docker volumes can share a device. Use Cuenca's test marker
                # only after Linux confirms the control mount.
                if ! python3 -c 'import os,sys; sys.exit(not os.path.ismount("/var/lib/cuenca-control"))'; then
                    mkdir -p /etc/cuenca-control
                    touch /etc/cuenca-control/state-on-root-disk
                fi
            """)
        else:
            # Cuenca loads a profile on restricted kernels. Never have the
            # installer replace policy in the VM's AppArmor filesystem.
            self.exec(role, "sh", "-ec", """
                if grep -qsx 1 /proc/sys/kernel/apparmor_restrict_unprivileged_userns; then
                    if grep -q " - securityfs " /proc/self/mountinfo; then
                        echo 'Refusing to expose VM policy to the installer.' >&2
                        exit 1
                    fi
                    echo 'Warning: AppArmor restricts user namespaces. Run ./vm before you install.' >&2
                fi
            """)
        self.trust_storage(role)

    def up(self):
        if not self.complete():
            sys.exit("Incomplete volume set. Inspect the experiment before you destroy it.")
        if self.prefix in self.resources("network"):
            if self.running():
                return self.status()
            sys.exit("Partial startup. Run down first.")
        if docker("network", "ls", "--filter", "label=" + LABEL, "-q"):
            sys.exit("Bring the other experiment down first.")
        docker("network", "create", "--label", self.label, "--subnet", NET + "0/24", self.prefix)
        try:
            self.start("operator")
            self.exec("operator", "sh", "-ec", "> /root/.ssh/known_hosts")
            self.start("bucket")
            for role in self.hosts:
                self.start(role)
            if self.lender:
                self.start("lender")
        except BaseException:
            self.down()
            raise
        self.status()

    def down(self):
        containers = self.resources("container")
        running = self.resources("container", running=True)
        if self.resource("builder") in containers:
            docker("stop", self.resource("builder"))
        for role in reversed(ADDRESSES):
            name = self.resource(role)
            if name in containers:
                if name in running and role in ("head", "worker", "lender"):
                    # This service has DefaultDependencies=no. Explicitly run
                    # its ExecStop before this mount namespace disappears.
                    self.exec(role, "sh", "-ec", """
                        if systemctl is-active --quiet cuenca-data.service; then
                            systemctl stop cuenca-data.service
                        fi
                    """)
                docker("stop", name)
                docker("rm", name)
        if self.prefix in self.resources("network"):
            docker("network", "rm", self.prefix)

    def destroy(self):
        self.down()
        for volume in self.resources("volume"):
            docker("volume", "rm", volume)
        for role in self.var_images:
            self.var_image(role).unlink(missing_ok=True)
        if self.var_images:
            (STATE / self.prefix).rmdir()
        self.file.unlink()

    def operator(self, action, *args):
        self.exec("operator", "python3", "-", action, *args,
                  data=(ROOT / "deploy.py").read_bytes(), show=True)

    def nodes(self):
        nodes = {}
        for name in self.hosts:
            key = self.exec(name, "cat", "/etc/ssh/ssh_host_ed25519_key.pub")
            nodes[name] = dict(ssh_host_key=" ".join(key.split()[:2]),
                               public_ipv4=NET + str(ADDRESSES[name]),
                               overlay_ipv4="10.79.0." + str(ADDRESSES[name]))
        return json.dumps(nodes)

    def scenario(self, case):
        if not self.running():
            sys.exit("Start the experiment first.")
        self.exec("operator", "test", "-f", "/root/installed")
        if case == "replace-control-host":
            return self.replace_control_host()
        if case == "add-worker" and "worker" not in self.hosts:
            record = json.loads(self.file.read_text())
            record["worker"] = True
            save(self.file, record)
            self.hosts.append("worker")
            self.start("worker")
        self.operator(case, self.nodes())

    def replace_control_host(self):
        """Reinstall only the control OS. Keep the state disk and address."""
        if not self.complete() or self.recover or "control" in self.var_images:
            sys.exit("Use a complete example with a volume-backed control host.")
        request = "cli-" + uuid.uuid4().hex
        self.operator("before-replacement", request)
        self.exec("control", "python3", "-c", """
import json
from pathlib import Path
store = Path('/var/lib/cuenca-control/controller')
if any((store / 'active').iterdir()) or any(
        json.loads(p.read_bytes())['state'] != 'closed' for p in (store / 'sessions').iterdir()):
    raise SystemExit('Finish builds and close sessions before replacement.')
""")

        def identity():
            return self.exec("control", "sh", "-ec", """
                wg show cuenca public-key
                cd /var/lib/cuenca-control/identity
                sha256sum controller/cert.pem cache/cert.pem observer/cert.pem
            """)

        before = identity()
        self.down()
        for directory in ("etc", "var", "usr", "opt", "root"):
            volume = self.volume("control-" + directory)
            docker("volume", "rm", volume)
            docker("volume", "create", "--label", self.label, volume)
        self.up()
        self.exec("control", "sh", "-ec",
                  "test ! -e /opt/cuenca-control && test -s /var/lib/cuenca-control/identity/controller/cert.pem")
        self.operator("replace-control-host", self.nodes(), request)
        if before != identity():
            sys.exit("The control host's WireGuard key or service certificates changed.")
        print("Control host replacement passed.")

    def install(self, args):
        if not self.running():
            sys.exit("Start the experiment first.")
        installed = self.exec("operator", "sh", "-ec", "test ! -e /root/installed || echo yes")
        if installed and self.recover:
            if args.command != "up":
                sys.exit("Use up to recover the control volume before an upgrade.")
            self.operator("recover")
            record = json.loads(self.file.read_text())
            record["recover"] = False
            save(self.file, record)
            return
        if args.command == "up" and installed:
            return self.operator("status")
        if args.command == "upgrade" and not installed:
            sys.exit("Install the cluster before an upgrade.")
        if args.staged:
            self.exec("operator", "sh", "-ec", """
                cd /exchange
                test -s release.json && test -s toolchains.json && test -x cuenca-client ||
                    { echo "No complete release in this experiment" >&2; exit 1; }
            """)
        else:
            stage.prepare(self, args, docker, ROOT)
            if args.stage_only:
                print("Release and client staged. Use --staged to install.")
                return
        self.operator(args.command, self.nodes())

    def status(self, probe=False):
        state = "down"
        if not self.complete():
            state = "incomplete"
        elif self.prefix in self.resources("network"):
            state = "up" if self.running() else "partial"
        print(self.name, state, self.prefix, flush=True)
        docker("ps", "-a", "--filter", "label=" + self.label,
               "--format", "{{.Names}}  {{.Status}}", show=True)
        if probe and state == "up":
            self.operator("status")


def create(name, source=None, empty_control=False):
    path = metadata(name)
    if path.exists():
        sys.exit("The destination already exists.")
    if source:
        if source.resources("container") or not source.complete():
            sys.exit("Copy only a complete, stopped experiment.")
        image = source.image
    else:
        image = docker("build", "-q", "-", data=(ROOT / "Dockerfile").read_bytes())
    record = dict(id=str(uuid.uuid4()), image=image, ready=False,
                  var_images=source.var_images if source else [],
                  software_on_var=bool(source and source.software_on_var),
                  lender=bool(source and source.lender),
                  worker=bool(source and "worker" in source.hosts),
                  recover=bool(empty_control or (source and source.recover)))
    save(path, record)
    exp = Experiment(name)
    if exp.var_images:
        (STATE / exp.prefix).mkdir(mode=0o700)
        for role in exp.var_images:
            subprocess.run(["cp", "-c", source.var_image(role), exp.var_image(role)], check=True)
    for disk in exp.disks:
        target = exp.resource(disk)
        docker("volume", "create", "--label", exp.label, target)
        if source and not (empty_control and disk == "control-state"):
            old = source.volume(disk)
            # Writing 24 GiB of zeros can fill the Mac disk. Reserve the
            # image on the Linux filesystem again, as configure.py does.
            copy = "cp -a --reflink=never --sparse=always /old/. /new"
            if disk in ("head-var", "worker-var", "lender-var"):
                copy += """
                    image=/new/lib/cuenca-data.img
                    if test -f "$image"; then
                        fallocate -l "$(stat -c %s "$image")" "$image"
                    fi
                """
            docker("run", "--rm", "--network", "none", "--label", exp.label,
                   "--cap-add", "SYS_ADMIN", "-v", old + ":/old:ro", "-v", target + ":/new",
                   image, "sh", "-ec", copy)
    record["ready"] = True
    save(path, record)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("list")
    client = commands.add_parser("client", help="run cuenca-client inside the operator")
    client.add_argument("name")
    client.add_argument("arguments", nargs=argparse.REMAINDER)
    scenario = commands.add_parser("scenario")
    scenario.add_argument("name")
    scenario.add_argument("case", choices=["small", "named", "batteries", "rebuild", "once",
                                          "add-worker", "rotate-head", "replace-control-host"])
    for command in ("up", "down", "status", "destroy", "copy", "replace-control", "upgrade"):
        sub = commands.add_parser(command)
        sub.add_argument("name")
        if command == "copy":
            sub.add_argument("destination")
            sub.add_argument("--empty-control", action="store_true",
                             help="omit the control state and recover it on the next up")
        if command == "up":
            sub.add_argument("--machines-only", action="store_true")
        if command in ("up", "upgrade"):
            sub.set_defaults(source=ROOT.parent / "cuenca")
            staging = sub.add_mutually_exclusive_group()
            staging.add_argument("--stage-only", action="store_true",
                                 help="build the release and client, then stop before apply")
            staging.add_argument("--staged", action="store_true",
                             help="retry installation with the release already built here")
    args = parser.parse_args()
    check_vm()
    os.umask(0o077)
    if STATE.is_symlink():
        sys.exit("The state directory cannot be a link.")
    STATE.mkdir(exist_ok=True)
    with (STATE / ".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if args.command in ("up", "upgrade", "scenario", "copy") and shutil.disk_usage(ROOT).free < 15 * 2**30:
            sys.exit("Less than 15 GiB free on the Mac.")
        if args.command == "list":
            for path in sorted(STATE.glob("*.json")):
                Experiment(path.stem).status()
            return
        if args.command == "up" and not metadata(args.name).exists():
            create(args.name)
        exp = Experiment(args.name)
        if args.command == "client":
            if not exp.running() or not args.arguments:
                sys.exit("Start the cluster and supply a cuenca-client command.")
            exp.operator("client", *args.arguments)
        elif args.command == "copy":
            create(args.destination, exp, args.empty_control)
        elif args.command == "replace-control":
            exp.replace_control()
        elif args.command == "status":
            exp.status(probe=True)
        elif args.command == "scenario":
            exp.scenario(args.case)
        elif args.command in ("up", "upgrade"):
            if args.command == "up":
                exp.up()
                if args.machines_only:
                    return
            exp.install(args)
        else:
            getattr(exp, args.command)()


if __name__ == "__main__":
    try:
        main()
    except subprocess.CalledProcessError as error:
        sys.exit(f"{error.cmd[0]} failed ({error.returncode})")
