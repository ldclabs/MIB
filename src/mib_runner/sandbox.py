"""Submission sandbox for untrusted external Agent processes.

Security model
--------------
A submission spec is participant-controlled JSON.  Nothing inside it may relax
containment: the environment allowlist, the network policy, the hidden paths,
and the staging roots are decided by the *evaluator* and passed in as a
``SandboxPolicy``.  A submission may only request softer resource limits, and
even those are clamped to server-side maxima (see ``submission.py``).

Containment relies on Linux user/mount/network namespaces via ``unshare``.
Where those are unavailable the policy decides whether to degrade with a
warning (``disabled_best_effort``) or refuse to run (``disabled_strict``).
"""

from __future__ import annotations

import os
import shutil
import signal
import subprocess
import sys
import tempfile
import shlex
from dataclasses import dataclass, field
from pathlib import Path

# Environment variables that must never reach a submission process, even if an
# evaluator misconfigures the allowlist.  Evaluator secrets derive every signing
# key in the service, so a leak here forges scores.
ENV_HARD_DENYLIST = frozenset({
    "MIB_SERVICE_ROOT_SECRET",
    "MIB_EVAL_KEY",
    "MIB_OFFICIAL_PACK",
})

DEFAULT_ENV_ALLOWLIST = ("PATH", "HOME", "LANG", "LC_ALL")
DEFAULT_BWRAP_RO_BINDS = (
    "/usr",
    "/bin",
    "/sbin",
    "/lib",
    "/lib64",
    "/etc/alternatives",
    "/etc/ssl",
    "/etc/ca-certificates",
)
SANDBOX_BACKENDS = frozenset({"auto", "bwrap", "oci", "unshare"})
MEMORY_LIMIT_MODES = frozenset({"auto", "cgroup_v2", "rlimit_as", "none"})


class SandboxPolicyError(ValueError):
    """Raised when a sandbox policy or staging request is not containable."""


@dataclass(slots=True)
class SandboxPolicy:
    """Evaluator-controlled containment policy.

    ``memory_mb``/``cpu_seconds``/``file_size_mb``/``nofile``/``nproc`` are
    resource limits a submission may influence (clamped by the caller).  Every
    other field is evaluator-only and must never be taken from a submission.
    """

    memory_mb: int = 1024
    cpu_seconds: int = 120
    file_size_mb: int = 128
    nofile: int = 128
    nproc: int = 64
    # Evaluator-only below this line.
    network: str = "disabled_best_effort"  # inherit | disabled_best_effort | disabled_strict
    env_allowlist: list[str] = field(default_factory=lambda: list(DEFAULT_ENV_ALLOWLIST))
    hide_paths: list[str] = field(default_factory=list)
    # When non-empty, staging sources must resolve inside one of these roots.
    # Empty means "no additional root restriction"; the hide_paths rule and the
    # workdir-containment rule always apply regardless.
    stage_roots: list[str] = field(default_factory=list)
    # Isolation backend preference: auto (bwrap -> unshare), bwrap, oci, unshare.
    backend: str = "auto"
    oci_runtime: str | None = None
    oci_image: str | None = None
    # Physical memory (cgroups v2 memory.max / OCI --memory) avoids killing
    # runtimes like V8/JVM/Go/Rust that reserve large virtual address space.
    memory_limit_mode: str = "auto"  # auto | cgroup_v2 | rlimit_as | none
    ro_bind_paths: list[str] = field(default_factory=lambda: list(DEFAULT_BWRAP_RO_BINDS))


@dataclass(slots=True)
class SandboxProcess:
    process: subprocess.Popen
    workdir: str
    network_isolated: bool
    filesystem_isolated: bool
    warnings: list[str]
    isolation_backend: str = "none"
    memory_enforcement: str = "advisory"

    def terminate(self) -> None:
        try:
            if self.process.poll() is None:
                try:
                    os.killpg(self.process.pid, signal.SIGTERM)
                except Exception:
                    try:
                        self.process.terminate()
                    except Exception:
                        pass
                try:
                    self.process.wait(timeout=2)
                except Exception:
                    try:
                        os.killpg(self.process.pid, signal.SIGKILL)
                    except Exception:
                        pass
                    try:
                        self.process.wait(timeout=2)
                    except Exception:
                        pass
        finally:
            # One process is created per causal condition in hosted evaluation.
            # Always remove its staged/generated files, including when the child
            # exited by itself before ``terminate`` was called.
            shutil.rmtree(self.workdir, ignore_errors=True)


def _mb(n) -> int:
    return max(1, int(n)) * 1024 * 1024


def _preexec(policy: SandboxPolicy, *, apply_rlimit_as: bool | None = None, apply_nproc: bool = True):
    import resource

    # RLIMIT_AS is unusable on macOS and can prematurely kill runtimes (V8/JVM/
    # Go/Rust) that reserve large virtual address spaces. Prefer physical cgroups
    # v2 memory.max or OCI --memory whenever available.
    if apply_rlimit_as is None:
        apply_rlimit_as = sys.platform.startswith("linux") and policy.memory_limit_mode in {"auto", "rlimit_as"}

    def fn() -> None:
        os.setsid()
        if apply_rlimit_as:
            resource.setrlimit(resource.RLIMIT_AS, (_mb(policy.memory_mb), _mb(policy.memory_mb)))
        resource.setrlimit(resource.RLIMIT_CPU, (policy.cpu_seconds, policy.cpu_seconds + 1))
        resource.setrlimit(resource.RLIMIT_FSIZE, (_mb(policy.file_size_mb), _mb(policy.file_size_mb)))
        resource.setrlimit(resource.RLIMIT_NOFILE, (policy.nofile, policy.nofile))
        if apply_nproc and hasattr(resource, "RLIMIT_NPROC"):
            resource.setrlimit(resource.RLIMIT_NPROC, (policy.nproc, policy.nproc))

    return fn


def _bwrap_supported() -> bool:
    if os.name != "posix" or not sys.platform.startswith("linux") or not shutil.which("bwrap"):
        return False
    try:
        with tempfile.TemporaryDirectory() as workdir:
            r = subprocess.run(
                build_bwrap_command(["/usr/bin/true"], workdir=workdir, policy=SandboxPolicy()),
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=2,
            )
        return r.returncode == 0
    except Exception:
        return False


def _unshare_pid_ipc_supported() -> bool:
    if os.name != "posix" or not shutil.which("unshare"):
        return False
    try:
        r = subprocess.run(
            ["unshare", "--user", "--map-root-user", "--mount", "--net", "--pid", "--ipc", "--fork", "--mount-proc", "true"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=2,
        )
        return r.returncode == 0
    except Exception:
        return False


def _unshare_basic_supported() -> bool:
    if os.name != "posix" or not shutil.which("unshare"):
        return False
    try:
        r = subprocess.run(
            ["unshare", "--user", "--map-root-user", "--mount", "--net", "--ipc", "true"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=2,
        )
        return r.returncode == 0
    except Exception:
        return False


def _cgroup_v2_supported(env: dict[str, str]) -> bool:
    if os.name != "posix" or not sys.platform.startswith("linux") or not shutil.which("systemd-run"):
        return False
    try:
        r = subprocess.run(
            wrap_cgroup_v2_memory(["true"], memory_mb=64),
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=3,
        )
        return r.returncode == 0
    except Exception:
        return False


def _oci_runtime(policy: SandboxPolicy) -> str | None:
    if policy.oci_runtime:
        return shutil.which(policy.oci_runtime)
    return shutil.which("podman") or shutil.which("docker")


def _namespace_supported() -> bool:
    return _bwrap_supported() or _unshare_pid_ipc_supported() or _unshare_basic_supported()


def build_bwrap_command(
    command: list[str],
    *,
    workdir: str,
    policy: SandboxPolicy,
    extra_ro_paths: list[str] | None = None,
) -> list[str]:
    """Build a whitelist-rootfs bubblewrap invocation with full namespace isolation."""
    cmd = [
        "bwrap",
        "--unshare-all",
        "--die-with-parent",
        "--new-session",
        "--proc", "/proc",
        "--dev", "/dev",
        "--tmpfs", "/tmp",
        "--dir", "/work",
        "--bind", str(Path(workdir).resolve()), "/work",
        "--chdir", "/work",
    ]
    seen: set[str] = set()
    candidates = list(policy.ro_bind_paths) + list(extra_ro_paths or [])
    for raw in candidates:
        p = Path(raw)
        if not p.exists():
            continue
        resolved = str(p.resolve())
        destination = str(p.absolute())
        if destination in seen:
            continue
        if _overlaps_hidden(p, policy.hide_paths) is not None:
            continue
        seen.add(destination)
        cmd.extend(["--ro-bind", resolved, destination])
    cmd.extend(["--", *command])
    return cmd


def build_oci_command(
    command: list[str],
    *,
    workdir: str,
    policy: SandboxPolicy,
    runtime: str,
) -> list[str]:
    """Build a rootless OCI container invocation with physical memory limits."""
    if not policy.oci_image:
        raise SandboxPolicyError("OCI sandbox backend requires policy.oci_image")
    return [
        runtime,
        "run",
        "--rm",
        "-i",
        "--network=none",
        "--read-only",
        "--cap-drop=ALL",
        "--security-opt=no-new-privileges",
        f"--pids-limit={max(1, int(policy.nproc))}",
        f"--memory={max(1, int(policy.memory_mb))}m",
        f"--memory-swap={max(1, int(policy.memory_mb))}m",
        "--tmpfs",
        "/tmp:rw,noexec,nosuid,size=64m",
        "--volume",
        f"{Path(workdir).resolve()}:/work:rw",
        "--workdir",
        "/work",
        policy.oci_image,
        *command,
    ]


def build_unshare_command(
    command: list[str],
    *,
    policy: SandboxPolicy,
    pid_ipc_proc: bool = True,
) -> tuple[list[str], bool]:
    """Build a Linux unshare command, including --pid --ipc --fork --mount-proc when available."""
    hides = [p for p in policy.hide_paths if Path(p).exists()]
    mount_cmds = "; ".join(
        (f"mount -t tmpfs tmpfs {shlex.quote(str(Path(p).resolve()))}"
         if Path(p).is_dir()
         else f"mount --bind /dev/null {shlex.quote(str(Path(p).resolve()))}")
        for p in hides
    )
    script = "set -e; mount --make-rprivate /"
    if mount_cmds:
        script += "; " + mount_cmds
    script += '; exec "$@"'
    flags = ["--user", "--map-root-user", "--mount", "--net"]
    if pid_ipc_proc:
        flags.extend(["--pid", "--ipc", "--fork", "--mount-proc"])
    else:
        flags.append("--ipc")
    return ["unshare", *flags, "sh", "-c", script, "mib-sandbox", *command], bool(hides)


def wrap_cgroup_v2_memory(command: list[str], *, memory_mb: int) -> list[str]:
    """Wrap command in a user cgroups v2 scope enforcing physical memory.max."""
    return [
        "systemd-run",
        "--user",
        "--scope",
        "--quiet",
        "-p",
        f"MemoryMax={max(1, int(memory_mb))}M",
        "-p",
        "MemorySwapMax=0",
        "--",
        *command,
    ]


def _clean_env(policy: SandboxPolicy, extra: dict[str, str] | None) -> dict[str, str]:
    allow = {k for k in policy.env_allowlist if k not in ENV_HARD_DENYLIST}
    env = {k: v for k, v in os.environ.items() if k in allow}
    for k, v in (extra or {}).items():
        key = str(k)
        if key in ENV_HARD_DENYLIST:
            raise SandboxPolicyError(f"submission may not set protected environment variable: {key}")
        env[key] = str(v)
    env["PYTHONUNBUFFERED"] = "1"
    return env


def _resolved_under(path: Path, roots: list[str]) -> bool:
    target = path.resolve()
    for root in roots:
        r = Path(root).resolve()
        if target == r or r in target.parents:
            return True
    return False


def _overlaps_hidden(src: Path, hide_paths: list[str]) -> str | None:
    """Return the hidden path a staging source would expose, if any.

    Both directions matter: staging the evaluation store itself exposes it, and
    so does staging any ancestor directory that contains it.  Staging runs on the
    host before the mount namespace exists, so the tmpfs mask cannot help here.
    """
    target = src.resolve()
    for hidden in hide_paths:
        h = Path(hidden).resolve()
        if target == h or h in target.parents or target in h.parents:
            return str(h)
    return None


def _stage(workdir: str, stage: list[dict] | None, policy: SandboxPolicy) -> None:
    """Copy declared files into the sandbox workdir.

    This runs in the *parent* process before any namespace exists, so both ends
    are validated here: ``source`` may not escape the evaluator-approved staging
    roots (otherwise a submission could copy the private evaluation store into
    its own workdir), and ``dest`` may not escape the workdir.
    """
    rows = list(stage or [])
    if not rows:
        return
    work = Path(workdir).resolve()
    for row in rows:
        raw_dest = str(row["dest"])
        if os.path.isabs(raw_dest) or Path(raw_dest).is_absolute():
            raise SandboxPolicyError(f"staging dest must be relative to the sandbox workdir: {raw_dest!r}")
        dst = (work / raw_dest).resolve()
        if dst != work and work not in dst.parents:
            raise SandboxPolicyError(f"staging dest escapes the sandbox workdir: {raw_dest!r}")
        src = Path(row["source"]).resolve()
        # Hidden evaluator content may never be staged, under any policy.
        exposed = _overlaps_hidden(src, policy.hide_paths)
        if exposed is not None:
            raise SandboxPolicyError(
                f"staging source {src} would expose evaluator-only path {exposed}"
            )
        # An explicit root list further confines staging; the evaluation service
        # sets it so an untrusted submission bundle must be self-contained.
        if policy.stage_roots and not _resolved_under(src, policy.stage_roots):
            raise SandboxPolicyError(f"staging source is outside the approved staging roots: {src}")
        if not src.exists():
            raise SandboxPolicyError(f"staging source does not exist: {src}")
        dst.parent.mkdir(parents=True, exist_ok=True)
        if src.is_dir():
            shutil.copytree(src, dst, dirs_exist_ok=True, symlinks=False)
        else:
            shutil.copy2(src, dst, follow_symlinks=True)


def spawn_sandboxed_stdio(
    command: list[str],
    *,
    policy: SandboxPolicy | None = None,
    env: dict[str, str] | None = None,
    stage: list[dict] | None = None,
) -> SandboxProcess:
    policy = policy or SandboxPolicy()
    if policy.backend not in SANDBOX_BACKENDS:
        raise SandboxPolicyError(f"unsupported sandbox backend: {policy.backend!r}")
    if policy.memory_limit_mode not in MEMORY_LIMIT_MODES:
        raise SandboxPolicyError(f"unsupported memory_limit_mode: {policy.memory_limit_mode!r}")
    if os.name != "posix" and policy.network != "inherit":
        raise SandboxPolicyError("stdio submission isolation requires POSIX resource controls")
    warnings: list[str] = []
    workdir = tempfile.mkdtemp(prefix="mib-submission-")
    try:
        _stage(workdir, stage, policy)

        want_isolation = policy.network in {"disabled_best_effort", "disabled_strict"}
        launcher: list[str] = []
        net_isolated = False
        fs_isolated = False
        chosen_backend = "none"
        memory_enforcement = "advisory"
        apply_rlimit_as = False

        if policy.network == "inherit":
            warnings.append(
                "Sandbox policy inherits host network and filesystem visibility; "
                "this must never be used for untrusted submissions."
            )
        elif want_isolation:
            if policy.backend == "oci":
                runtime = _oci_runtime(policy)
                if not runtime or not policy.oci_image:
                    if policy.network == "disabled_strict":
                        raise SandboxPolicyError("strict OCI container isolation unavailable")
                    warnings.append("OCI runtime/image unavailable; using resource/environment isolation only.")
                else:
                    launcher = build_oci_command([], workdir=workdir, policy=policy, runtime=runtime)
                    net_isolated = True
                    fs_isolated = True
                    chosen_backend = "oci"
                    memory_enforcement = "oci_cgroup"
            elif policy.backend in {"auto", "bwrap"} and _bwrap_supported():
                extra_ro = [str(Path(sys.prefix).resolve()), str(Path(sys.base_prefix).resolve())]
                launcher = build_bwrap_command([], workdir=workdir, policy=policy, extra_ro_paths=extra_ro)
                net_isolated = True
                fs_isolated = True
                chosen_backend = "bwrap"
            elif policy.backend in {"auto", "unshare"} and ((pid_ipc := _unshare_pid_ipc_supported()) or _unshare_basic_supported()):
                if not pid_ipc:
                    warnings.append("unshare --pid --fork --mount-proc unavailable; falling back to basic mount/net/ipc namespaces.")
                launcher, fs_isolated = build_unshare_command([], policy=policy, pid_ipc_proc=pid_ipc)
                net_isolated = True
                chosen_backend = "unshare"
                if policy.hide_paths and not fs_isolated:
                    warnings.append("No hide_paths existed on disk; no evaluator path was masked.")
            elif policy.network == "disabled_strict":
                raise SandboxPolicyError("strict user/mount/network namespace isolation unavailable")
            else:
                warnings.append("User/mount/network namespace unavailable; using resource/environment isolation only.")

        child_env = _clean_env(policy, env)
        manager_env = _clean_env(policy, None)
        for key in ("XDG_RUNTIME_DIR", "DBUS_SESSION_BUS_ADDRESS"):
            if key in os.environ:
                manager_env[key] = os.environ[key]
        if chosen_backend != "oci":
            if policy.memory_limit_mode == "cgroup_v2":
                if _cgroup_v2_supported(manager_env):
                    memory_enforcement = "cgroup_v2"
                elif policy.network == "disabled_strict":
                    raise SandboxPolicyError("cgroups v2 physical memory enforcement unavailable")
                else:
                    warnings.append("cgroups v2 physical memory unavailable; memory_mb is advisory.")
            elif policy.memory_limit_mode == "auto":
                if _cgroup_v2_supported(manager_env):
                    memory_enforcement = "cgroup_v2"
                elif sys.platform.startswith("linux"):
                    apply_rlimit_as = True
                    memory_enforcement = "rlimit_as"
                    warnings.append(
                        "cgroups v2 unavailable; using RLIMIT_AS fallback, which may terminate "
                        "runtimes that reserve large virtual address space (V8/JVM/Go/Rust)."
                    )
                else:
                    warnings.append(f"Address-space limit not enforced on {sys.platform}; memory_mb is advisory.")
            elif policy.memory_limit_mode == "rlimit_as":
                if sys.platform.startswith("linux"):
                    apply_rlimit_as = True
                    memory_enforcement = "rlimit_as"
                else:
                    warnings.append(f"Address-space limit not enforced on {sys.platform}; memory_mb is advisory.")
            else:
                memory_enforcement = "advisory"

        in_namespace = chosen_backend in {"bwrap", "unshare"}
        if in_namespace or memory_enforcement == "cgroup_v2":
            # Apply participant variables after the supervisor and namespace setup.
            participant = ["/usr/bin/env", "-i", *(f"{k}={v}" for k, v in child_env.items()), *command]
            if in_namespace:
                # During namespace creation RLIMIT_NPROC still counts the host
                # runner's threads. Install both limits before the participant execs.
                participant = ["/usr/bin/prlimit", f"--nproc={policy.nproc}:{policy.nproc}", "--", *participant]
            cmd = [*launcher, *participant]
            child_env = manager_env
        else:
            cmd = [*launcher, *command]
        if memory_enforcement == "cgroup_v2":
            cmd = wrap_cgroup_v2_memory(cmd, memory_mb=policy.memory_mb)
        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            bufsize=1,
            cwd=workdir,
            env=child_env,
            preexec_fn=_preexec(policy, apply_rlimit_as=apply_rlimit_as, apply_nproc=not in_namespace) if os.name == "posix" else None,
        )
        return SandboxProcess(
            proc,
            workdir,
            net_isolated,
            fs_isolated,
            warnings,
            isolation_backend=chosen_backend,
            memory_enforcement=memory_enforcement,
        )
    except BaseException:
        shutil.rmtree(workdir, ignore_errors=True)
        raise
