"""Verification inside a locked-down container (DESIGN.md §15.5).

Each verify command runs in its own fresh container built from a pinned image, holding only the tracked
files of one commit (git archive). Never used: privileged mode, the engine socket, host bind mounts, host
environment variables, host networking, published ports, image pulls. With services, they share an
--internal network that cannot reach anything else; without services the container has no network.
"""
from __future__ import annotations

import re
import subprocess
import tarfile
import time
import uuid
from pathlib import Path

from . import classify, gitops, proc, verify as verify_mod

LABEL = "foreman.room"
_DIGEST = re.compile(r"@sha256:[0-9a-f]{64}$")


def pinned(image: str) -> bool:
    return bool(_DIGEST.search(image.strip()))


def _engine(ct: dict) -> list[str]:
    return [ct["engine"], *ct["engine_args"]]


def _run(ct: dict, args: list[str], timeout: float = 120, stdin=None) -> subprocess.CompletedProcess:
    p = subprocess.Popen(_engine(ct) + args, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                         stdin=stdin if stdin is not None else subprocess.DEVNULL, **proc.popen_kwargs())
    try:
        out, err = p.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        proc.kill_tree(p.pid)
        out, err = p.communicate()
        return subprocess.CompletedProcess(args, 124, out.decode("utf-8", "replace"),
                                           err.decode("utf-8", "replace") + "\nengine command timed out")
    return subprocess.CompletedProcess(args, p.returncode, out.decode("utf-8", "replace"),
                                       err.decode("utf-8", "replace"))


def limits(ct: dict) -> list[str]:
    """Flags every container The Foreman starts gets, services included."""
    return ["--pull", "never", "--security-opt", "no-new-privileges", "--pids-limit", str(ct["pids_limit"]),
            "--memory", ct["memory"], "--cpus", f"{ct['cpus']:g}"]


def hardening(ct: dict) -> list[str]:
    """Flags for the containers that run task code. Services (images the owner pinned, which often switch
    users at start and need the default capabilities for it) get only limits() and the internal network."""
    return [*limits(ct), "--cap-drop", "ALL", "--tmpfs", "/tmp"]


def _uid_gid(user: str) -> tuple[int, int]:
    uid, _, gid = user.partition(":")
    return int(uid), int(gid or uid)


def owned_archive(repo: Path, sha: str, out: Path, user: str, workdir: str = "/work") -> None:
    """`git archive` of `sha` under <workdir>, rewritten so every entry and the workdir itself belong to the
    container user. Copied into / with `docker cp -a`, which keeps that ownership, so the code can write
    into its own working folder (the engine would create a --workdir as root)."""
    prefix = workdir.strip("/") + "/"
    raw = out.with_suffix(".git.tar")
    gitops.run(repo, "archive", "--format=tar", "-o", str(raw), sha)
    uid, gid = _uid_gid(user)
    try:
        with tarfile.open(raw, "r:") as src, tarfile.open(out, "w:", format=tarfile.PAX_FORMAT) as dst:
            top = tarfile.TarInfo(prefix.rstrip("/"))
            top.type, top.mode, top.uid, top.gid = tarfile.DIRTYPE, 0o755, uid, gid
            dst.addfile(top)
            for member in src:
                if member.type == tarfile.XGLTYPE or member.name == "pax_global_header":
                    continue
                member.name = prefix + member.name
                if member.islnk():
                    member.linkname = prefix + member.linkname
                member.uid, member.gid, member.uname, member.gname = uid, gid, "", ""
                dst.addfile(member, src.extractfile(member) if member.isfile() else None)
    finally:
        raw.unlink(missing_ok=True)


def create_args(ct: dict, network: str, room: str, command: str) -> list[str]:
    args = ["create", *hardening(ct), "--network", network, "--user", ct["user"], "--label", f"{LABEL}={room}"]
    if ct["deps_volume"]:
        args += ["--mount", f"type=volume,src={ct['deps_volume']},dst={ct['deps_path']},readonly"]
    for item in ct["env"]:
        args += ["--env", item]
    return args + [ct["image"], ct["shell"], "-c", f"cd {ct['workdir']} && {command}"]


def _start_services(ct: dict, room: str, network: str, log: list[str]) -> str | None:
    """Start the declared services on the internal network; returns an error text or None."""
    r = _run(ct, ["network", "create", "--internal", "--label", f"{LABEL}={room}", network])
    log.append(f"$ network create --internal {network} -> {r.returncode} {r.stderr.strip()[:200]}")
    if r.returncode != 0:
        return f"could not create the internal network: {r.stderr.strip()[:300]}"
    for svc in ct["services"]:
        args = ["run", "-d", *limits(ct), "--name", f"{network}-{svc['name']}", "--network", network,
                "--network-alias", svc["name"], "--label", f"{LABEL}={room}"]
        for item in svc.get("env", []):
            args += ["--env", item]
        r = _run(ct, args + [svc["image"]], timeout=300)
        log.append(f"$ run service {svc['name']} -> {r.returncode} {r.stderr.strip()[:200]}")
        if r.returncode != 0:
            return f"service {svc['name']} did not start: {r.stderr.strip()[:300]}"
    return None


def _stop_services(ct: dict, network: str, log: list[str]) -> None:
    for svc in ct["services"]:
        r = _run(ct, ["rm", "-f", f"{network}-{svc['name']}"])
        log.append(f"$ rm service {svc['name']} -> {r.returncode}")
    r = _run(ct, ["network", "rm", network])
    log.append(f"$ network rm {network} -> {r.returncode}")


def verify(ct: dict, room: str, repo: Path, sha: str, cmds: list[str], out_dir: Path,
           timeout_minutes: float, prefix: str = "container-verify") -> dict:
    """Run every command in its own container on commit `sha`.
    Returns {"status", "head", "network", "commands": [rows like verify.run_room], **failure summary}."""
    out_dir.mkdir(parents=True, exist_ok=True)
    archive = out_dir / f"{prefix}-source.tar"
    owned_archive(repo, sha, archive, ct["user"], ct["workdir"])
    tag = uuid.uuid4().hex[:8]
    network = f"foreman-{re.sub(r'[^a-z0-9]+', '-', room.lower()).strip('-')}-{tag}" if ct["services"] else "none"
    engine_log: list[str] = []
    rows: list[dict] = []
    try:
        problem = _start_services(ct, room, network, engine_log) if ct["services"] else None
        for i, cmd in enumerate(cmds, 1):
            log = out_dir / f"{prefix}-{i}.log"
            if problem:
                log.write_text(problem + "\n", encoding="utf-8")
                rows.append(_row(cmd, None, False, 0.0, log, {"class": "environment", "evidence": problem}))
                continue
            rows.append(_one(ct, room, network, cmd, archive, log, timeout_minutes, engine_log))
    finally:
        if ct["services"]:
            _stop_services(ct, network, engine_log)
        (out_dir / f"{prefix}-engine.log").write_text("\n".join(engine_log) + "\n", encoding="utf-8")
        archive.unlink(missing_ok=True)
    ok = bool(rows) and all(r["room_exit_code"] == 0 and not r["timed_out"] for r in rows)
    return {"status": "PASSED" if ok else "FAILED", "head": sha, "network": network,
            "image": ct["image"], "commands": rows, **verify_mod.failure_summary(rows)}


def _row(cmd: str, code, timed_out: bool, duration: float, log: Path, verdict: dict) -> dict:
    return {"command": cmd, "room_exit_code": code, "timed_out": timed_out, "duration_s": duration,
            "log": log.name, "failure_class": verdict["class"], "failure_evidence": verdict["evidence"]}


def _one(ct: dict, room: str, network: str, cmd: str, archive: Path, log: Path, timeout_minutes: float,
         engine_log: list[str]) -> dict:
    r = _run(ct, create_args(ct, network, room, cmd), timeout=300)
    cid = r.stdout.strip().splitlines()[-1] if r.returncode == 0 and r.stdout.strip() else ""
    engine_log.append(f"$ create -> {r.returncode} {cid[:12]} {r.stderr.strip()[:200]}")
    if not cid:
        text = f"the container could not be created: {r.stderr.strip()[:500]}"
        log.write_text(text + "\n", encoding="utf-8")
        return _row(cmd, None, False, 0.0, log, {"class": "environment", "evidence": text[:300]})
    try:
        with open(archive, "rb") as fh:
            cp = _run(ct, ["cp", "-a", "-", f"{cid}:/"], timeout=300, stdin=fh)
        engine_log.append(f"$ cp source -> {cp.returncode} {cp.stderr.strip()[:200]}")
        if cp.returncode != 0:
            text = f"the source could not be copied in: {cp.stderr.strip()[:500]}"
            log.write_text(text + "\n", encoding="utf-8")
            return _row(cmd, None, False, 0.0, log, {"class": "environment", "evidence": text[:300]})
        start = time.monotonic()
        res = proc.run_logged(_engine(ct) + ["start", "-a", cid], log.parent, timeout_minutes * 60, log)
        engine_log.append(f"$ start -a -> {res['exit_code']} timed_out={res['timed_out']}")
        code = None if res["timed_out"] else res["exit_code"]
        text = log.read_bytes().decode("utf-8", "replace")
        verdict = classify.classify(code, res["timed_out"], text)
        if code == 125 and verdict["class"] == "code":  # the engine's own error code
            verdict = {"class": "environment", "evidence": "the container engine failed to run the container"}
        return _row(cmd, code, res["timed_out"], round(time.monotonic() - start, 1), log, verdict)
    finally:
        rm = _run(ct, ["rm", "-f", cid])
        engine_log.append(f"$ rm -> {rm.returncode}")
