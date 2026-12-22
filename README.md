# Run Cuenca on an Apple silicon Mac

Build a small Lean project, fetch its cache and add a worker, all inside one
Colima VM.

> **Preview.** Cuenca is under active development and is available for
> experimentation and feedback. Commands and configuration may change.

## Before you start

Use an Apple silicon Mac with Colima, Docker CLI, Git and Python 3.13.
The VM uses 12 CPUs, 20 GiB of RAM and an 80 GiB sparse data disk.
Allow space for that disk to grow. The tools stop if the Mac has less
than 15 GiB free. The head checks for 56 GiB free inside the VM.

Put the two checkouts side by side in a directory without spaces.

```text
work/
  cuenca/
  cuenca-local/
```

Use trusted code. The example runs privileged containers in a dedicated
VM. It enables unprivileged user namespaces for every process in that VM.
Keep unrelated workloads out of the `cuenca-example` profile. The VM mounts
`cuenca-local` read-write and `cuenca` read-only. It keeps its network ports
inside the VM. It downloads packages, Lean and project sources from the
internet. The local object store runs inside the VM.

## Start a cluster

Run these commands in `cuenca-local`.

```sh
export PYTHON=python3.13
./vm
python3.13 -B local.py up example
python3.13 -B local.py status example
```

A disposable builder container builds Cuenca from the current commit in
`../cuenca`. Commit any changes you want to try there. The builder downloads
and verifies the [official Lean release](lean-upstream.json), builds Cuenca's
driver against its Lake libraries and packages them together. It generates
`toolchains.json` for the cluster.

The installer configures a control node and one head. The control node
accepts build requests and publishes the cache. The head runs Cuenca's
Lake driver and initially executes all compiler jobs.
The object store holds both the installation files and the cache.

## Submit a build

The example registers [Lean CLI](https://github.com/leanprover/lean4-cli)
as `cli`. The following commit matches the example's Lean version.
The `client` command runs `cuenca-client` on the operator machine and
connects through an SSH tunnel inside the VM.

```sh
python3.13 -B local.py client example submit cli ede83ee5d3be8ccd213d851768a67f53536c52b1 --follow
```

Copy the request ID from the first line. Replace `ID` in the next commands.

```sh
python3.13 -B local.py client example result ID
python3.13 -B local.py client example collect ID --output results/ID --cache
```

The output directory lives on the operator under `/root`. To check cache
reuse automatically, run the same target twice and compare the exports.

```sh
python3.13 -B local.py scenario example named
```

The first build creates a reusable workspace for the target. The second
build should run zero compiler jobs and return the same artifacts.

## Add a worker

The new worker needs 40 GiB free in the VM when it starts. Add it once
and build a larger library to see how Cuenca distributes the work.

```sh
python3.13 -B local.py scenario example add-worker
python3.13 -B local.py scenario example batteries
```

The Batteries scenario registers the project and prints job counts by
machine. Run it once per fresh cluster.

## Replace the control host

Run this optional recovery test on an idle, disposable example. It restarts
the cluster and **discards the control host's OS volumes**, including any
custom software. It keeps the state volume and the network address.

```sh
python3.13 -B local.py scenario example replace-control-host
```

The test builds Lean CLI, starts a fresh Debian control host with a new SSH
key and reinstalls the pinned release. It checks the WireGuard key and
service certificates, compares the previous build's cache map and artifact
hashes, and publishes a new clean build. The separate `replace-control`
command replaces the state volume and starts with an empty store.

## Stop or remove the cluster

```sh
python3.13 -B local.py down example
colima stop --profile cuenca-example
```

To resume, run `./vm` and `python3.13 -B local.py up example`. Keep the
ignored `state/` directory and Docker volumes together. The volumes contain
the cluster credentials and build results.

To delete an experiment and all its results, start the VM and run
`python3.13 -B local.py destroy example`. To delete the entire dedicated
VM, run `colima delete --profile cuenca-example` after removing the
experiments you created.

## License

[Apache License 2.0](LICENSE). See [NOTICE](NOTICE) for attribution.
