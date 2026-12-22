"""Build and publish the release with the programs of the Cuenca source. Run only in the disposable Linux builder."""
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import uuid

OUT = Path("/exchange")
CREDENTIALS = OUT / "bucket-credentials.json"
ENDPOINT = "https://s3.test:9000"
ORIGIN = "https://releases.s3.test:9000"


def run(*args, **kwargs):
    subprocess.run(args, check=True, **kwargs)


def toolchain():
    import boto3
    keys = json.loads(CREDENTIALS.read_bytes())
    store = boto3.client("s3", endpoint_url=ENDPOINT, region_name="auto",
                         aws_access_key_id=keys["access_key"], aws_secret_access_key=keys["secret_key"])
    upstream = json.loads(Path("/upstream.json").read_bytes())
    tag = upstream["tag"]
    file = f"lean-{tag[1:]}-linux_aarch64.tar.zst"
    run("curl", "-fsSL", "--retry", "3", "-o", "/toolchain/stock.zst",
        f"https://github.com/leanprover/lean4/releases/download/{tag}/{file}")
    with open("/toolchain/stock.zst", "rb") as f:
        if hashlib.file_digest(f, "sha256").hexdigest() != upstream["archives"]["linux_aarch64"]:
            sys.exit("Stock Lean checksum mismatch")
    Path("/toolchain/stock").mkdir()
    run("tar", "--zstd", "-xf", "/toolchain/stock.zst", "--strip-components=1", "-C", "/toolchain/stock")
    details = dict(toolchain="leanprover/lean4:" + tag, arch="arm64", source_commit=upstream["commit"])
    archive = Path("/toolchain/frontend.tar.zst")
    run(sys.executable, "-B", "lake/bundle.py", "--stock", "/toolchain/stock", "--output", archive, cwd="/cuenca")
    with archive.open("rb") as f:
        details.update(sha256=hashlib.file_digest(f, "sha256").hexdigest(), bytes=archive.stat().st_size)
    key = "toolchains/" + details["sha256"] + ".tar.zst"
    store.upload_file(str(archive), "releases", key)
    entry = {k: details[k] for k in ("sha256", "bytes", "source_commit")}
    entry["url"] = ORIGIN + "/" + key
    return dict(version=1, toolchains={details["toolchain"]: {details["arch"]: entry}})


def release():
    revision = subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip()
    run("timeout", "60", "sh", "-ec", "until docker info >/dev/null 2>&1; do sleep 1; done")
    run("python3", "deploy/runtime/build.py", "--revision", revision,
        "--architecture", "arm64", "--output", "/toolchain/runtime")
    run("python3", "release/bundle.py", "--revision", revision, "--output", "/tools.tar.gz")
    raw = subprocess.check_output([sys.executable, "release/publish.py", "--endpoint", ENDPOINT,
        "--public-origin", ORIGIN, "--bucket", "releases", "--version", "local-" + uuid.uuid4().hex,
        "--credentials", CREDENTIALS, "--runtime", "/toolchain/runtime", "--tools", "/tools.tar.gz",
        "--installer", "release/install.py", "--output", "/published"])
    item = json.loads(raw)
    (OUT / "release.json").write_text(json.dumps(dict(version=1, manifest_url=item["url"],
                                                       manifest_sha256=item["sha256"])))


if __name__ == "__main__":
    if not (OUT / "release.json").exists():
        release()
    pins = OUT / "toolchains.json"
    pins.write_text(json.dumps(toolchain()))
    # Install the client last. Its presence marks a complete stage.
    run("go", "build", "-trimpath", "-o", OUT / "cuenca-client", "./cmd/cuenca-client", cwd="go")
