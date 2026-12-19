"""NAS-side deployment helper. The PowerShell entry point sends this over SSH."""
import fcntl
import hashlib
import http.client
import json
import os
from pathlib import Path
import re
import shutil
import socket
import sqlite3
import subprocess
import sys
import tarfile
import time
from urllib.parse import urlencode
from urllib.request import ProxyHandler, build_opener


def docker(*args, capture=False):
    return subprocess.run(
        ["docker", *map(str, args)], check=True, text=True,
        stdout=subprocess.PIPE if capture else None,
    ).stdout


def inspect(kind, ref):
    return json.loads(docker(kind, "inspect", ref, capture=True))[0]


class DockerSocket(http.client.HTTPConnection):
    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX)
        self.sock.settimeout(self.timeout)
        self.sock.connect("/var/run/docker.sock")


def api(method, path, data=None):
    conn = DockerSocket("localhost", timeout=30)
    try:
        conn.request(method, path, json.dumps(data) if data is not None else None,
                     {"Content-Type": "application/json"})
        response = conn.getresponse()
        payload = json.loads(response.read())
        if response.status >= 300:
            raise RuntimeError(f"Docker API {response.status}: {payload.get('message', response.reason)}")
        return payload
    finally:
        conn.close()


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def probe(port):
    http = build_opener(ProxyHandler({}))
    base = f"http://127.0.0.1:{port}"
    with http.open(base + "/", timeout=3) as response:
        require(response.status == 200 and response.headers.get_content_type() == "text/html",
                "Frontend is not serving HTML")
    with http.open(base + "/api/Auth/has-user", timeout=3) as response:
        require(response.status == 200 and json.load(response).get("hasUser") is True,
                "The API could not verify an existing user in the database")


def preflight(name, port):
    old = inspect("container", name)
    require(old["Name"] == "/" + name and old["State"]["Running"], "Expected an existing running container")
    require(api("GET", "/containers/" + old["Id"] + "/json")["Id"] == old["Id"],
            "Docker CLI and the Unix socket must use the same local daemon")
    require(docker("version", "--format", "{{.Server.Os}}/{{.Server.Arch}}", capture=True).strip() == "linux/amd64",
            "This release process requires a linux/amd64 Docker server")
    require(not (old["Config"].get("Labels") or {}).get("com.docker.compose.project"),
            "Container is now Compose-managed; update it through its Compose project instead")
    host = old["HostConfig"]
    networks = old["NetworkSettings"]["Networks"]
    require(not (host["AutoRemove"] or host.get("VolumesFrom") or host.get("Links")) and
            host["NetworkMode"] in networks and len(networks) == 1,
            "Unsupported container setup (expected one named network, no links or auto-remove)")
    require(all(m["Type"] == "bind" for m in old["Mounts"]), "Only existing bind mounts are supported")
    bindings = (old["NetworkSettings"].get("Ports") or {}).get("80/tcp") or []
    require(any(b["HostPort"] == str(port) and b["HostIp"] in ("0.0.0.0", "127.0.0.1") for b in bindings),
            f"Container is not publishing port 80 on localhost:{port}")
    data = next((Path(m["Source"]) for m in old["Mounts"] if m["Destination"] == "/app/data" and m["RW"]), None)
    require(data is not None, "A writable persistent /app/data bind mount is required")
    settings, db = data / "appsettings.json", data / "restic-manager.db"
    require(settings.is_file() and db.is_file(), "The mounted appsettings.json or restic-manager.db is missing")
    cfg = json.loads(settings.read_text(encoding="utf-8-sig"))
    require(cfg.get("Database", {}).get("DbType", "sqlite").lower() == "sqlite" and
            cfg.get("ConnectionStrings", {}).get("SqliteConnection") in
            (None, "", "Data Source=./data/restic-manager.db", "Data Source=/app/data/restic-manager.db") and
            not any(e.partition("=")[0].lower() in ("database__dbtype", "connectionstrings__sqliteconnection")
                    for e in old["Config"].get("Env") or []),
            "Cannot verify that the application is using the mounted SQLite database")
    probe(port)
    return old, settings, db


def archive_image_ids(archive, config_id):
    # Classic Docker identifies an image by its config digest. The containerd
    # image store can instead report a platform manifest or index digest.
    ids = {config_id}
    try:
        index = json.load(archive.extractfile("index.json"))
    except KeyError:
        return ids

    def matches(descriptor):
        digest = descriptor["digest"]
        if not re.fullmatch(r"sha256:[0-9a-f]{64}", digest):
            return False
        content = archive.extractfile("blobs/" + digest.replace(":", "/", 1)).read()
        if "sha256:" + hashlib.sha256(content).hexdigest() != digest:
            return False
        document = json.loads(content)
        match = document.get("config", {}).get("digest") == config_id
        if not match:
            match = any(matches(child) for child in document.get("manifests", []))
        if match:
            ids.add(digest)
        return match

    for descriptor in index.get("manifests", []):
        matches(descriptor)
    return ids


def verify_archive(directory, digest, expected):
    source = directory / "image.tar.part"
    h = hashlib.sha256()
    with source.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            h.update(block)
    require(h.hexdigest() == digest, "The uploaded archive checksum does not match")
    with tarfile.open(source, "r:*") as archive:
        (manifest,) = json.load(archive.extractfile("manifest.json"))
        (image,) = manifest["RepoTags"]
        require(re.fullmatch(r"(?:asupc/)?restic-manager:[\w][\w.-]{0,127}", image, re.ASCII),
                "Expected a single restic-manager image tag in the archive")
        require(expected == "-" or image == expected, f"Archive contains {image}, expected {expected}")
        content = archive.extractfile(manifest["Config"]).read()
        meta = json.loads(content)
        require((meta.get("os"), meta.get("architecture")) == ("linux", "amd64"),
                "The archive does not contain a linux/amd64 image")
        image_ids = archive_image_ids(archive, "sha256:" + hashlib.sha256(content).hexdigest())
    tagged = docker("image", "ls", "--no-trunc", "--format", "{{.ID}}", image, capture=True).split()
    require(all(image_id in image_ids for image_id in tagged), f"The NAS already has a different image tagged {image}")
    final = directory / "image.tar"
    source.rename(final)
    docker("load", "-i", final)
    require(inspect("image", image)["Id"] in image_ids, f"Loaded image ID does not match {image}")
    return image, image_ids


def sqlite_ro(db):
    return sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True)


def database_schema(db):
    with sqlite_ro(db) as conn:
        schema = conn.execute("SELECT type, name, tbl_name, sql FROM sqlite_schema ORDER BY type, name").fetchall()
        history = (conn.execute('SELECT "MigrationId" FROM "__EFMigrationsHistory" ORDER BY "MigrationId"').fetchall()
                   if any(row[1] == "__EFMigrationsHistory" for row in schema) else [])
        return schema, history


def backup(settings, db, directory):
    shutil.copy2(settings, directory / "appsettings.json")
    snapshot = directory / db.name
    with sqlite_ro(db) as src, sqlite3.connect(snapshot) as dest:
        src.backup(dest)
    print("SQLite + settings backup:", directory)
    return snapshot


def env_map(values):
    return dict(v.split("=", 1) for v in values or [])


def create_config(old, image):
    # Carry over runtime overrides, but not old base-image defaults (e.g. DOTNET_VERSION).
    base = inspect("image", old["Image"])["Config"]
    current = old["Config"]
    config = {k: v for k, v in current.items() if k not in ("Image", "Env", "Labels") and v != base.get(k)}
    if config.get("Hostname") == old["Id"][:12]:
        config.pop("Hostname")
    config["Image"] = image
    image_env = env_map(base.get("Env"))
    config["Env"] = [f"{k}={v}" for k, v in env_map(current.get("Env")).items() if image_env.get(k) != v]
    config["Labels"] = {k: v for k, v in (current.get("Labels") or {}).items() if (base.get("Labels") or {}).get(k) != v}
    host = old["HostConfig"].copy()
    host["RestartPolicy"] = {"Name": "no", "MaximumRetryCount": 0}
    config["HostConfig"] = host
    config["NetworkingConfig"] = {"EndpointsConfig": {
        name: {k: endpoint[k] for k in ("IPAMConfig", "Aliases", "DriverOpts", "GwPriority") if endpoint.get(k)}
        for name, endpoint in old["NetworkSettings"]["Networks"].items()
    }}
    return config


def restart_policy(container_id, policy):
    name = policy["Name"] or "no"
    if name == "on-failure" and policy.get("MaximumRetryCount"):
        name += ":" + str(policy["MaximumRetryCount"])
    docker("update", "--restart", name, container_id, capture=True)


def wait_healthy(name, port, image_ids, seconds):
    deadline = time.monotonic() + seconds
    while True:
        candidate = inspect("container", name)
        require(candidate["Image"] in image_ids and candidate["State"]["Running"],
                f"{name} is not running the selected image; check docker logs {name}")
        try:
            probe(port)
            return
        except Exception as err:
            if time.monotonic() >= deadline:
                raise RuntimeError(f"Health check failed: {err}") from err
            time.sleep(2)


def deploy(name, port, seconds, directory, digest, expected):
    old, settings, db = preflight(name, port)
    image, image_ids = verify_archive(directory, digest, expected)
    if old["Image"] in image_ids:
        print(f"{name} already runs {image}; no restart needed")
        return
    current = inspect("container", name)
    require(current["Id"] == old["Id"] and current["State"]["Running"], "Container changed during upload/load")
    # Do not intentionally interrupt restic while it is writing to repositories.
    require(not re.search(r"^\s*\d+[ \t]+restic[ \t]*$", docker("top", name, "-eo", "pid,comm", capture=True), re.M),
            "A restic job is running. Wait for it to finish before deploying.")
    payload = create_config(current, image)
    oid = old["Id"]
    policy = current["HostConfig"]["RestartPolicy"]
    retained = name + "-previous-" + directory.name
    print(f"Replacing {current['Config']['Image']} with {image}")
    candidate, renamed, started, snapshot = None, False, False, None
    restart_policy(oid, {"Name": "no"})
    try:
        docker("stop", "--time", "60", oid, capture=True)
        snapshot = backup(settings, db, directory)
        docker("rename", oid, retained)
        renamed = True
        candidate = api("POST", "/containers/create?" + urlencode({"name": name}), payload)["Id"]
        started = True  # A failed start may still have run the entrypoint.
        docker("start", candidate, capture=True)
        wait_healthy(name, port, image_ids, seconds)
        restart_policy(candidate, policy)
    except Exception:
        print(f"Update failed. Original container ID: {oid}", file=sys.stderr)
        try:
            if candidate:
                # Keep the failed container (and its logs) for diagnosis. Never remove volumes.
                restart_policy(candidate, {"Name": "no"})
                docker("stop", candidate, capture=True)
                failed = name + "-failed-" + directory.name
                docker("rename", candidate, failed)
                print(f"Candidate logs: docker logs {failed}", file=sys.stderr)
            if renamed:
                docker("rename", oid, name)
            if not started or (database_schema(db) == database_schema(snapshot) and
                               settings.read_bytes() == (directory / settings.name).read_bytes()):
                restart_policy(oid, policy)
                docker("start", oid, capture=True)
                print(f"Original container restarted: {name}. Check its health before retrying.", file=sys.stderr)
            else:
                print(f"Database schema or settings changed. Original container left stopped. "
                      f"Review/restore the snapshot in {directory} before restarting it.", file=sys.stderr)
        except Exception as recovery_error:
            print(f"Automatic recovery failed: {recovery_error}. See backup directory {directory}.", file=sys.stderr)
        raise
    print(f"Healthy: {name} on port {port}; previous container retained (stopped): {retained}")
    print(f"NAS archive: {directory / 'image.tar'}")


def main():
    action, name, port, seconds, releases, release, digest, expected = sys.argv[1:]
    port, seconds = int(port), int(seconds)
    root = Path(releases)
    if action == "check":
        old, _, db = preflight(name, port)
        print(f"Ready: {name} / {old['Config']['Image']} / HTTP :{port} / SQLite {db}")
        return
    require(re.fullmatch(r"[0-9]{8}-[0-9]{6}-[0-9a-f]{8}", release), "Invalid release ID")
    require(".." not in root.parts and root.is_absolute(), "Invalid release directory")
    directory = root / release
    os.umask(0o077)
    if action == "prepare":
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
        directory.mkdir(mode=0o700)
    elif action == "deploy":
        require(directory.is_dir(), "The upload directory has not been prepared")
        lock = Path("/tmp") / ("restic-manager-deploy-" + name + ".lock")
        with lock.open("a") as handle:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as err:
                raise RuntimeError(f"Another release is in progress for {name}") from err
            deploy(name, port, seconds, directory, digest, expected)
    else:
        raise RuntimeError(f"Unknown action: {action}")


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        sys.exit(f"ERROR: {error}")
