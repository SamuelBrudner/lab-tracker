"""File-backed Docker stand-in for the dedicated deployment shell scripts.

Fast fault tests use SQLite. When the test provides a private PGHOST, run
the actual PostgreSQL commands with only the network and mounts translated.
The fixture runs no containers and never contacts a Docker daemon.
"""

import os
import shutil
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path

state = Path(os.environ["DEPLOY_STATE"])
scratch = state / "scratch"
image = state / "image"
paused = state / "paused"
fault = os.getenv("FAULT")
args = sys.argv[1:]
pg_socket = os.getenv("PGHOST")


def option(key):
    return args[args.index(key) + 1]


def bump(name):
    path = state / name
    value = int(path.read_text()) + 1 if path.exists() else 1
    path.write_text(str(value))
    return value


def mount(destination):
    for flag, value in zip(args, args[1:], strict=False):
        if flag in ("-v", "--volume"):
            source, target, *_ = value.split(":")
            if target == destination:
                return Path(source) if source.startswith("/") else scratch / source
    raise ValueError(f"No mount for {destination}")


def compose():
    assert option("--project-name") == "sample"
    if "ps" in args:
        if "-q" in args:
            print(args[-1])
    elif "pause" in args:
        paused.touch()
    elif "unpause" in args:
        paused.unlink()
    elif "exec" in args and "pg_dump" in args[-1]:
        assert paused.exists()
        if pg_socket:
            subprocess.run(args[args.index("sh"):], check=True)
            return
        if fault == "dump":
            sys.exit("Dump failed")
        sys.stdout.buffer.write((state / "source.db").read_bytes())
    elif "up" in args:
        selected = os.environ["DEDICATED_IMAGE"]
        image.write_text(selected)
        with (state / "deployments").open("a") as log:
            print(selected, file=log)
    else:
        raise ValueError(args)


def restore():
    attempts = bump("restore_attempts")
    if not (state / "ready").exists() or attempts <= int(os.getenv("CONNECTION_FAILURES", "0")):
        sys.exit("pg_restore: error: connection to server failed: Connection refused")
    if fault == "restore":
        sys.exit("pg_restore: error: relation users already exists")
    shutil.copyfile(mount("/backup") / Path(args[-1]).name, scratch / "db")


def run():
    if "--detach" in args:
        (scratch / ("container-" + option("--name"))).touch()
        if pg_socket:
            settings = dict(arg.split("=", 1) for arg in args if arg.startswith("POSTGRES_"))
            user, database = settings["POSTGRES_USER"], settings["POSTGRES_DB"]
            subprocess.run(["createuser", user], check=True)
            subprocess.run(["createdb", "-O", user, database], check=True)
            (state / "restored-name").write_text(database)
    elif "pg_isready" in args:
        if "--host" in args or "-h" in args:
            if bump("tcp_probes") < int(os.getenv("READY_AFTER", "1")):
                sys.exit(2)
            (state / "ready").touch()
    elif "pg_restore" in args:
        if pg_socket:
            command = args[args.index("pg_restore"):]
            command[-1] = str(mount("/backup") / Path(command[-1]).name)
            if "--host" in command:
                command[command.index("--host") + 1] = pg_socket
            subprocess.run(command, check=True)
        elif "--list" not in args:
            restore()
    elif "tar" in args and "-czf" in args:
        assert paused.exists() and mount("/data") == scratch / "app-data"
        if fault == "archive":
            sys.exit("Archive failed")
        target = mount("/backup") / Path(option("-czf")).name
        subprocess.run(["tar", "-czf", target, "-C", mount("/data"), "."], check=True)
    elif "tar" in args and "-xzf" in args:
        if fault == "extract":
            sys.exit("Extraction failed")
        archive = mount("/backup") / Path(option("-xzf")).name
        subprocess.run(["tar", "-xzf", archive, "-C", mount("/restore")], check=True)
    elif "find" in args:
        for path in mount("/restore").rglob("*"):
            print(path)
    else:
        raise ValueError(args)


def docker():
    if args[0] == "compose":
        compose()
    elif args[0] in ("volume", "network"):
        if fault == "cleanup" and args[:2] == ["volume", "rm"]:
            sys.exit("Volume is in use")
        for name in args[2:]:
            path = scratch / (args[0] + "-" + name) if args[0] == "network" else scratch / name
            if args[1] == "create":
                path.mkdir()
            else:
                if (path / "sample.bin").exists():
                    shutil.copyfile(path / "sample.bin", state / "restored.bin")
                path.rename(state / ("removed-" + path.name))
    elif args[0] == "rm":
        (scratch / ("container-" + args[-1])).unlink()
        if (scratch / "db").exists():
            (scratch / "db").rename(state / "restored.db")
    elif args[0] == "run":
        run()
    elif "psql" in args:
        if pg_socket:
            subprocess.run(args[args.index("psql"):], check=True)
            return
        with closing(sqlite3.connect(scratch / "db")) as db:
            for flag, sql in zip(args, args[1:], strict=False):
                if flag == "--command":
                    for row in db.execute(sql):
                        print(*row)
    elif args[0] == "ps":
        print("app")
    elif "inspect" in args:
        field = option("--format")
        if ".Mounts" in field:
            print("app-data" if args[-1] == "app" else "db-data")
        elif ".Image" in field:
            print(image.read_text())
        elif ".State.Running" in field:
            print("true")
        elif ".State.Health" in field:
            failed_rollback = fault == "rollback" and image.read_text().startswith("sha256:")
            print("unhealthy" if failed_rollback else "healthy")
        elif ".Config.Labels" in field:
            mismatch = fault == "label" or (fault == "container" and "image" not in args)
            print("old" if mismatch else os.environ["REVISION"])
        else:
            raise ValueError(args)
    elif args[0] == "exec":
        if "python" in args:
            changed = fault == "secret" and not image.read_text().startswith("sha256:")
            print("changed-secret-digest" if changed else "stable-secret-digest")
        elif fault == "probe":
            sys.exit("Deployment probe rejected the app")
    elif args[0] == "build":
        assert sys.stdin.buffer.read()
    else:
        raise ValueError(args)


docker()
