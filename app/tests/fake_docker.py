"""Emulates the container engine commands container.py uses, for tests: every call is logged to
FAKE_DOCKER_STATE/calls.jsonl; `cp -` extracts the tar into a folder per container and `start -a` runs the
container's command there with the host shell. FAKE_DOCKER_FAIL=create|service makes that step fail."""
import json
import os
import subprocess
import sys
import tarfile
import uuid
from pathlib import Path


def main(argv):
    state = Path(os.environ["FAKE_DOCKER_STATE"])
    state.mkdir(parents=True, exist_ok=True)
    with open(state / "calls.jsonl", "a", encoding="utf-8") as fh:
        fh.write(json.dumps(argv) + "\n")
    fail = os.environ.get("FAKE_DOCKER_FAIL", "")
    cmd = argv[0]
    if cmd == "network":
        return 0
    if cmd == "run":
        if fail == "service":
            sys.stderr.write("Unable to find image locally and --pull never was given\n")
            return 125
        print(uuid.uuid4().hex)
        return 0
    if cmd == "create":
        if fail == "create":
            sys.stderr.write("Error: No such image: missing@sha256:0\n")
            return 125
        cid = uuid.uuid4().hex
        shell_i = argv.index("-c")
        (state / cid).mkdir()
        (state / cid / "command.txt").write_text(argv[shell_i + 1], encoding="utf-8")
        print(cid)
        return 0
    if cmd == "cp":
        cid = argv[-1].split(":", 1)[0]
        work = state / cid / "root"
        with tarfile.open(fileobj=sys.stdin.buffer, mode="r|") as tar:
            tar.extractall(work, filter="data")
        return 0
    if cmd == "start":
        cid = argv[-1]
        command = (state / cid / "command.txt").read_text(encoding="utf-8")
        workdir, _, rest = command.partition(" && ")  # "cd /work && <command>"
        cwd = state / cid / "root" / workdir[3:].strip("/")
        return subprocess.run(rest, shell=True, cwd=cwd).returncode
    if cmd == "rm":
        return 0
    sys.stderr.write(f"fake docker: unknown command {argv}\n")
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
