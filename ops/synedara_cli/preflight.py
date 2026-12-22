"""Install preflight (guide Phase 4): Docker, Compose, AVX2, RAM, disk, free ports."""
import errno
import shutil
import socket
import sys
from pathlib import Path

from .settings import extra_lan_ports
from .util import SynedaraError

MIN_PYTHON = (3, 10)
DOCKER_TIMEOUT = 60  # docker info and compose version answer at once from a working daemon


def python_ok(version=sys.version_info):
    if tuple(version[:2]) < MIN_PYTHON:
        raise SynedaraError(f"Python {'.'.join(map(str, MIN_PYTHON))} or newer is required")


def cpu_flags(cpuinfo="/proc/cpuinfo"):
    text = Path(cpuinfo).read_text()
    for line in text.splitlines():
        if line.startswith("flags"):
            return set(line.split(":", 1)[1].split())
    return set()


def mem_total_mb(meminfo="/proc/meminfo"):
    for line in Path(meminfo).read_text().splitlines():
        if line.startswith("MemTotal:"):
            return int(line.split()[1]) // 1024
    raise SynedaraError(f"cannot read MemTotal from {meminfo}")


def port_free(bind, port):
    family = socket.AF_INET6 if ":" in bind else socket.AF_INET
    with socket.socket(family, socket.SOCK_STREAM) as s:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            s.bind((bind, int(port)))
        except OSError as e:
            if e.errno in (errno.EADDRINUSE, errno.EACCES):
                return False
            raise SynedaraError(f"cannot test {bind}:{port}: {e}")
    return True


def listeners(settings):
    pairs = [("LAN listener", settings["SYNEDARA_LAN_BIND"], settings["SYNEDARA_LAN_PORT"])]
    pairs += [("extra LAN port", bind, port) for bind, port in extra_lan_ports(settings)]
    pairs.append(("Synedara Console", settings["SYNEDARA_CONSOLE_BIND"], settings["SYNEDARA_CONSOLE_PORT"]))
    pairs.append(("enrollment listener", settings["SYNEDARA_ENROLL_BIND"], settings["SYNEDARA_ENROLL_PORT"]))
    if settings["SYNEDARA_ACCESS"] == "online":
        pairs += [("public listener", settings["SYNEDARA_PUBLIC_BIND"], settings["SYNEDARA_PUBLIC_PORT"]),
                  ("auth admin listener", settings["SYNEDARA_AUTH_ADMIN_BIND"], settings["SYNEDARA_AUTH_ADMIN_PORT"])]
    return pairs


def run(settings, runner, *, cpuinfo="/proc/cpuinfo", meminfo="/proc/meminfo", skip_ports=False, skip=(),
        held=()):
    """Every problem found, as a list; empty means ready. `held`: ports the install's own stack and Console
    already listen on (on whatever address), so they are not checked as free."""
    problems = []
    try:
        python_ok()
    except SynedaraError as e:
        problems.append(str(e))
    docker = bool(shutil.which("docker"))
    if not docker:
        problems.append("docker is not installed")
    elif not problems:
        for command, problem in ((["docker", "info", "--format", "{{.ServerVersion}}"],
                                  "the Docker daemon is not reachable (docker info failed)"),
                                 (["docker", "compose", "version", "--short"],
                                  "Docker Compose v2 (docker compose) is not available")):
            try:
                if runner.run(command, check=False, timeout=DOCKER_TIMEOUT).returncode != 0:
                    problems.append(problem)
            except SynedaraError as e:  # a daemon that does not answer
                problems.append(f"{problem}: {e}")
    try:
        if "avx2" not in cpu_flags(cpuinfo):
            problems.append("the CPU does not report AVX2 (needed by the engine's local models)")
    except OSError as e:
        problems.append(f"cannot read CPU flags: {e}")
    mode = settings["SYNEDARA_ACCESS"].upper()
    need_ram = int(settings[f"SYNEDARA_MIN_RAM_MB_{mode}"])
    try:
        have = mem_total_mb(meminfo)
        if have < need_ram:
            problems.append(f"RAM {have} MB < {need_ram} MB required for access={settings['SYNEDARA_ACCESS']}")
    except (OSError, SynedaraError) as e:
        problems.append(str(e))
    need_disk = int(settings[f"SYNEDARA_MIN_DISK_GB_{mode}"])
    docker_root = "/var/lib/docker"
    if docker:
        try:
            root = runner.run(["docker", "info", "--format", "{{.DockerRootDir}}"], check=False, timeout=DOCKER_TIMEOUT)
            docker_root = (root.stdout or "").strip() or docker_root
        except SynedaraError as e:
            problems.append(f"cannot read Docker's data folder (docker info): {e}")
    probe = Path(docker_root)
    while not probe.exists() and probe != probe.parent:
        probe = probe.parent
    free_gb = shutil.disk_usage(probe).free // 1024**3
    if free_gb < need_disk:
        problems.append(f"free disk {free_gb} GB at {docker_root} < {need_disk} GB required")
    if not skip_ports:
        for name, bind, port in listeners(settings):
            if name in skip or port in held:
                continue  # e.g. the Synedara Console holds its own port while it completes a bare install
            if not port_free(bind, port):
                problems.append(f"{name} port {bind}:{port} is in use")
    return problems
