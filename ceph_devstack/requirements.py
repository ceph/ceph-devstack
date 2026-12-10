import logging
import shlex

from packaging.version import parse as parse_version, Version
from typing import List

from ceph_devstack import config, logger, VERBOSE
from ceph_devstack.host import Host, host, local_host


def builtin_cmd(name: str, *args: str) -> List[str]:
    """Run a shell builtin such as `test` or `command` through bash.

    Don't exec these as programs: Ubuntu has no `command` binary, and its
    /usr/bin/test (uutils coreutils before 0.13.0, as in Ubuntu 26.10)
    ignored supplementary groups for -r/-w/-x. bash's builtin test asks the
    kernel via access(2).
    """
    return ["bash", "-c", f'{name} "$@"', name, *args]


class Requirement:
    host: Host = host
    check_cmd: List[str]
    suggest_msg: str
    # Level for suggest_msg. Use WARNING for checks whose failure has a
    # fallback and so isn't fatal on its own.
    suggest_level: int = logging.ERROR

    @property
    def label(self) -> str:
        return type(self).__name__

    async def evaluate(self) -> bool:
        result = await self._evaluate()
        logger.log(VERBOSE, f"{self.label}: {'passed' if result else 'failed'}")
        return result

    async def _evaluate(self) -> bool:
        if await self.check():
            return True
        await self.suggest()
        return False

    async def suggest(self):
        if msg := getattr(self, "suggest_msg", None):
            logger.log(self.suggest_level, msg)

    async def check(self) -> bool:
        proc = await self.host.arun(self.check_cmd)
        return await proc.wait() == 0


class FixableRequirement(Requirement):
    fix_cmd: List[str]

    async def _evaluate(self) -> bool:
        if await self.check() is True:
            return True
        if config["args"].get("fix", False):
            return await self.fix()
        else:
            await self.suggest()
            return False

    async def suggest(self):
        if not (msg := getattr(self, "suggest_msg", None)):
            return
        if self.fix_cmd:
            msg = f"{msg}. Try: {shlex.join(self.fix_cmd)}"
        logger.log(self.suggest_level, msg)

    async def fix(self) -> bool:
        assert self.fix_cmd, "Attempted to fix without a fix command"
        stream_output = config["args"].get("verbose", False)
        proc = await self.host.arun(self.fix_cmd, stream_output=stream_output)
        return await proc.wait() == 0


class LocalRequirement(Requirement):
    host = local_host


class LocalFixableRequirement(FixableRequirement):
    host = local_host


class PodmanPlatform(LocalFixableRequirement):
    suggest_msg = "podman not found"

    @property
    def fix_cmd(self):
        host_os = self.host.os_type
        if host_os == "darwin":
            return ["brew", "install", "podman"]
        return ["sudo", host.package_manager(), "install", "-y", "podman"]

    async def check(self):
        try:
            await self.host.podman_info()
            return True
        except FileNotFoundError:
            return False


class PodmanMachinePresent(FixableRequirement):
    suggest_msg = "podman machine (VM) not present"
    fix_cmd = ["podman", "machine", "init", "--now"]

    async def check(self):
        machine_infos = await host.podman_machine_info()
        if machine_infos and (machine_info := machine_infos[-1]):
            return machine_info.get("Created") is not None
        return False


class PodmanMachineRunning(LocalFixableRequirement):
    suggest_msg = "podman machine (VM) not running"
    fix_cmd = ["podman", "machine", "start"]

    async def check(self):
        machine_infos = await host.podman_machine_info()
        if machine_infos and (machine_info := machine_infos[-1]):
            return machine_info.get("Running", False)
        return False


class PodmanGraphDriver(Requirement):
    async def check(self):
        podman_info = await self.host.podman_info()
        storage_conf_path = podman_info["store"].get("configFile", "storage.conf")
        graph_driver = podman_info["store"]["graphDriverName"]
        if graph_driver == "overlay":
            return True
        else:
            self.suggest_msg = (
                f"The configured graph driver is '{graph_driver}'. "
                f"It must be set to 'overlay' in {storage_conf_path}."
            )
            return False


class KernelVersionForOverlay(Requirement):
    # Without native overlay support we fall back to fuse-overlayfs.
    suggest_level = logging.WARNING

    async def check(self):
        kernel_version = self.host.kernel_version()
        version_for_overlay = Version("5.12")
        if kernel_version < version_for_overlay:
            self.suggest_msg = (
                f"Kernel version ({kernel_version}) is too old to support native rootless "
                f"overlayfs (needs {version_for_overlay})"
            )
            return False
        return True


class KernelVersionForCgroupV2(Requirement):
    async def check(self):
        version_for_cgroup = Version("4.15")
        kernel_version = self.host.kernel_version()
        if not kernel_version >= version_for_cgroup:
            self.suggest_msg = (
                f"Kernel version ({kernel_version}) is too old to support cgroup v2 "
                f"(needs {version_for_cgroup})"
            )
            return False
        return True


class CgroupV2(FixableRequirement):
    suggest_msg = "cgroup v2 is not enabled"
    fix_cmd = [
        "sudo",
        "grubby",
        "--update-kernel=ALL",
        "--args='systemd.unified_cgroup_hierarchy=1'",
    ]

    async def check(self):
        podman_info = await self.host.podman_info()
        return podman_info["host"]["cgroupVersion"] == "v2"


class PodmanVersion(Requirement):
    def __init__(self, version: str, msg: str = ""):
        self.required_version = parse_version(version)
        self.msg = msg

    @property
    def label(self) -> str:
        return f"{super().label}(>={self.required_version})"

    async def check(self):
        podman_info = await self.host.podman_info()
        podman_version = parse_version(podman_info["version"]["Version"])
        if podman_version < self.required_version:
            if self.msg:
                logger.warning(self.msg)
            return False
        return True


class PodmanRuntime(FixableRequirement):
    suggest_msg = "Could not find the 'crun' container runtime"

    @property
    def fix_cmd(self):
        if self.host.os_type != "darwin":
            return ["sudo", self.host.package_manager(), "install", "-y", "crun"]
        return []

    async def check(self):
        podman_info = await self.host.podman_info()
        runtime = podman_info["host"]["ociRuntime"]["name"]
        return runtime == "crun"


class SELinuxBoolean(FixableRequirement):
    def __init__(self, boolean_name: str):
        super().__init__()
        self.boolean_name = boolean_name
        self.fix_cmd = ["sudo", "setsebool", "-P", f"{self.boolean_name}=true"]
        self.suggest_msg = f"SELinux boolean '{self.boolean_name}' must be enabled"

    @property
    def label(self) -> str:
        return f"{super().label}({self.boolean_name})"

    async def check(self):
        return await self.host.check_selinux_bool(self.boolean_name)


class SysctlValue(FixableRequirement):
    def __init__(self, name: str, min_value: int):
        super().__init__()
        self.key = name
        self.min_value = min_value
        self.fix_cmd = ["sudo", "sysctl", f"{name}={min_value}"]

    @property
    def label(self) -> str:
        return f"{super().label}({self.key})"

    async def check(self):
        current_value = await self.host.get_sysctl_value(self.key)
        self.suggest_msg = f"sysctl setting {self.key} ({current_value}) is too low"
        return current_value >= self.min_value


class PodmanDNSPlugin(FixableRequirement):
    suggest_msg = "Could not find the podman DNS plugin"

    @property
    def dns_plugin_path(self):
        os_type = self.host.os_type
        if os_type in ["ubuntu", "debian"]:
            return "/usr/lib/cni/dnsname"
        return "/usr/libexec/cni/dnsname"

    @property
    def check_cmd(self):
        return builtin_cmd("test", "-x", self.dns_plugin_path)

    @property
    def fix_cmd(self):
        os_type = self.host.os_type
        if os_type == "centos":
            return ["sudo", "dnf", "install", "-y", self.dns_plugin_path]
        elif os_type in ["ubuntu", "debian"]:
            return [
                "sudo",
                "apt",
                "install",
                "-y",
                "golang-github-containernetworking-plugin-dnsname",
            ]
        return []


class FuseOverlayfsPresence(FixableRequirement):
    check_cmd = builtin_cmd("command", "-v", "fuse-overlayfs")
    suggest_msg = "Could not find fuse-overlayfs"
    fix_cmd = ["sudo", "dnf", "install", "-y", "fuse-overlayfs"]


class AppArmorProfile(FixableRequirement):
    _profile_path = "/etc/apparmor.d/local/unix-chkpwd"
    _profile_content = '"capability dac_override,"'
    check_cmd = builtin_cmd("test", "-f", _profile_path)
    suggest_msg = "Did not find required apparmor profile"
    fix_cmd = [
        "sudo",
        "bash",
        "-c",
        f"echo -e {_profile_content} > {_profile_path} && systemctl reload apparmor",
    ]


async def check_requirements():
    if not await PodmanPlatform().evaluate():
        return False
    if local_host.os_type == "darwin":
        if not await PodmanMachinePresent().evaluate():
            return False
        if not await PodmanMachineRunning().evaluate():
            return False

    # Evaluate every check rather than stopping at the first failure, so one
    # run reports (or with --fix, fixes) everything that's wrong.
    results = []
    # kernel and podman versions for native overlay filesystem
    results.append(await PodmanGraphDriver().evaluate())
    podman_overlay_version = "3.10"
    podman_version_overlay = await PodmanVersion(
        podman_overlay_version,
        f"Podman version is too old for rootless native overlayfs (needs {podman_overlay_version})",
    ).evaluate()
    needs_fuse = not (
        await KernelVersionForOverlay().evaluate() and podman_version_overlay
    )
    # if not using native overlay, we need fuse-overlayfs
    if needs_fuse:
        results.append(await FuseOverlayfsPresence().evaluate())

    # cgroup v2
    if not await CgroupV2().evaluate():
        results.append(await KernelVersionForCgroupV2().evaluate())

    # runtime
    results.append(await PodmanRuntime().evaluate())

    # SELinux
    if await host.selinux_enforcing():
        results.append(await SELinuxBoolean("container_manage_cgroup").evaluate())
        results.append(await SELinuxBoolean("container_use_devices").evaluate())

    # AppArmor
    if await host.apparmor_enabled():
        results.append(await AppArmorProfile().evaluate())

    # podman DNS plugin
    if not await PodmanVersion("5.0").evaluate():
        results.append(await PodmanDNSPlugin().evaluate())

    # sysctl settings for OSD
    results.append(await SysctlValue("fs.aio-max-nr", 2097152).evaluate())
    results.append(await SysctlValue("kernel.pid_max", 4194304).evaluate())
    # Every nested container gets a session keyring charged to the rootless
    # user; the defaults (200 keys, 20000 bytes) run out with a few
    # cephadm clusters ("crun: join keyctl ...: Disk quota exceeded").
    results.append(await SysctlValue("kernel.keys.maxkeys", 20000).evaluate())
    results.append(await SysctlValue("kernel.keys.maxbytes", 2000000).evaluate())

    return all(results)
