"""Prepare the private bucket service. Run in a temporary Linux container."""
import json
import os
from pathlib import Path
import secrets
import subprocess
import sys

DATA = Path("/data")
TLS = DATA / "tls"
SECRETS = Path("/root/secrets")
DOMAIN = "s3.test"


def initialize():
    os.umask(0o077)
    SECRETS.mkdir(exist_ok=True)
    TLS.mkdir(exist_ok=True)
    if not (TLS / "public.crt").exists():
        subprocess.run(["openssl", "req", "-x509", "-newkey", "ec",
                        "-pkeyopt", "ec_paramgen_curve:P-256", "-noenc",
                        "-days", "3650", "-subj", "/CN=" + DOMAIN, "-addext",
                        f"subjectAltName=DNS:{DOMAIN},DNS:releases.{DOMAIN}",
                        "-keyout", TLS / "private.key", "-out", TLS / "public.crt"], check=True)
    (SECRETS / "local.crt").write_bytes((TLS / "public.crt").read_bytes())
    observer = SECRETS / "observer-token"
    if not observer.exists():
        observer.write_text(secrets.token_hex(32))
    credentials = SECRETS / "bucket-credentials.json"
    if not credentials.exists():
        if (DATA / "objects").exists():
            raise SystemExit("Refuse to replace missing credentials for an existing bucket")
        credentials.write_text(json.dumps(dict(access_key=secrets.token_hex(10),
                                               secret_key=secrets.token_hex(24))))
    keys = json.loads(credentials.read_bytes())
    for field in ("access_key", "secret_key"):
        (DATA / field).write_text(keys[field])
    # The pinned MinIO image runs as uid 65532.
    for path in (DATA, TLS, TLS / "public.crt", TLS / "private.key",
                 DATA / "access_key", DATA / "secret_key"):
        os.chown(path, 65532, 65532)


def configure():
    # curl reads the credentials on stdin. Keep the policy and credentials
    # out of the server logs and the process arguments.
    keys = json.loads((SECRETS / "bucket-credentials.json").read_bytes())
    config = 'user = "{access_key}:{secret_key}"\n'.format(**keys).encode()

    def request(verb, path, *args):
        result = subprocess.run(["curl", "-sS", "-o", "/dev/null", "-w", "%{http_code}",
                                 "--config", "-", "--aws-sigv4", "aws:amz:auto:s3",
                                 "--max-time", "10", "-X", verb, *args,
                                 f"https://{DOMAIN}:9000/{path}"], input=config,
                                capture_output=True, check=True)
        return int(result.stdout)

    for bucket in ("builds", "releases"):
        if request("HEAD", bucket, "-I") == 404:
            if request("PUT", bucket, "--data-binary", "") != 200:
                raise SystemExit("Cannot create " + bucket)
        if request("HEAD", bucket, "-I") != 200:
            raise SystemExit("Cannot access " + bucket)
    # Cuenca's release installers fetch public artifacts without credentials.
    policy = dict(Version="2012-10-17", Statement=[dict(Effect="Allow", Principal="*",
                  Action=["s3:GetObject"], Resource=["arn:aws:s3:::releases/*"])])
    if request("PUT", "releases?policy=", "--data-binary", json.dumps(policy)) not in (200, 204):
        raise SystemExit("Cannot configure release downloads")


if __name__ == "__main__":
    {"initialize": initialize, "configure": configure}[sys.argv[1]]()
