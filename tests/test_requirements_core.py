import asyncio
import subprocess
from logging import ERROR, WARNING
import pytest
from packaging.version import parse as parse_version
from unittest.mock import AsyncMock, MagicMock, patch, PropertyMock


from ceph_devstack import config, requirements, VERBOSE
from tests.requirement_mocks import fail, passing_requirements


@pytest.fixture(scope="class")
def cls():
    return requirements.Requirement


@pytest.fixture(scope="class")
def req(cls):
    return cls()


@pytest.fixture(scope="class", params=["centos", "ubuntu", "debian"])
def os_type(request):
    return request.param


class TestRequirement:
    @pytest.fixture(scope="class")
    @classmethod
    def cls(self):
        class TestReq(requirements.Requirement):
            check_cmd = ["test", "command"]

        return TestReq

    async def test_check_returns_true_on_zero_rc(self, req):
        mock_proc = AsyncMock()
        mock_proc.wait = AsyncMock(return_value=0)
        with patch.object(req.host, "arun", return_value=mock_proc):
            result = await req.check()
            assert result is True

    async def test_check_returns_false_on_nonzero_rc(self, req):
        mock_proc = AsyncMock()
        mock_proc.wait = AsyncMock(return_value=1)
        with patch.object(req.host, "arun", return_value=mock_proc):
            result = await req.check()
            assert result is False

    async def test_evaluate_delegates_to_check(self, req):
        with patch.object(req, "check", return_value=True) as mock_check:
            result = await req.evaluate()
            mock_check.assert_called_once()
            assert result is True


def messages(caplog, level):
    return [r.getMessage() for r in caplog.records if r.levelno == level]


class TestRequirementLogging:
    @pytest.fixture(autouse=True)
    def setup(self, caplog):
        caplog.set_level(VERBOSE)
        config.setdefault("args", {})["fix"] = False

    async def test_plain_requirement_failure_says_why(self, caplog):
        # Requirements without a fix used to fail without printing anything.
        req = requirements.PodmanGraphDriver()
        info = {"store": {"graphDriverName": "vfs", "configFile": "storage.conf"}}
        with patch.object(req.host, "podman_info", return_value=info):
            assert await req.evaluate() is False
        (error,) = messages(caplog, ERROR)
        assert "'vfs'" in error

    async def test_probe_failure_logs_no_error(self, caplog):
        # PodmanVersion("5.0") failing only decides whether to check for the
        # DNS plugin; it isn't a problem by itself.
        req = requirements.PodmanVersion("5.0")
        info = {"version": {"Version": "4.9.3"}}
        with patch.object(req.host, "podman_info", return_value=info):
            assert await req.evaluate() is False
        assert messages(caplog, ERROR) == messages(caplog, WARNING) == []

    async def test_kernel_overlay_logs_warning(self, caplog):
        # Not fatal: doctor falls back to fuse-overlayfs.
        req = requirements.KernelVersionForOverlay()
        with patch.object(
            req.host, "kernel_version", return_value=parse_version("5.4")
        ):
            assert await req.evaluate() is False
        assert messages(caplog, ERROR) == []
        (warning,) = messages(caplog, WARNING)
        assert "5.12" in warning

    async def test_no_fix_cmd_omits_try(self, caplog):
        class NoFix(requirements.FixableRequirement):
            suggest_msg = "no crun"
            fix_cmd: list = []

        req = NoFix()
        with patch.object(req, "check", return_value=False):
            await req.evaluate()
        assert messages(caplog, ERROR) == ["no crun"]

    async def test_podman_missing_reported_once(self, caplog):
        req = requirements.PodmanPlatform()
        with (
            patch.object(req.host, "podman_info", side_effect=FileNotFoundError),
            patch(
                "ceph_devstack.host.Host.os_type",
                new_callable=PropertyMock,
                return_value="darwin",
            ),
        ):
            assert await req.evaluate() is False
        assert messages(caplog, ERROR) == ["podman not found. Try: brew install podman"]

    @pytest.mark.parametrize("value,word", [[4194304, "passed"], [32768, "failed"]])
    async def test_logs_result_with_label(self, caplog, value, word):
        req = requirements.SysctlValue("kernel.pid_max", 4194304)
        with patch.object(req.host, "get_sysctl_value", return_value=value):
            await req.evaluate()
        assert messages(caplog, VERBOSE) == [f"SysctlValue(kernel.pid_max): {word}"]


class TestFixableRequirement:
    @pytest.fixture(scope="class")
    @classmethod
    def cls(self):
        class TestReq(requirements.FixableRequirement):
            check_cmd = ["test", "-f", "/tmp/testfile"]
            fix_cmd = ["touch", "/tmp/testfile"]
            suggest_msg = "Test file missing"

        return TestReq

    async def test_evaluate_returns_true_when_check_passes(self, req):
        with patch.object(req, "check", return_value=True):
            result = await req.evaluate()
            assert result is True

    async def test_evaluate_returns_false_when_check_fails(self, req):
        config.setdefault("args", {})
        config["args"]["fix"] = False
        with (
            patch.object(req, "check", return_value=False),
            patch.object(req, "suggest") as mock_suggest,
        ):
            result = await req.evaluate()
            assert result is False
            mock_suggest.assert_called_once()

    async def test_evaluate_calls_fix_when_fix_flag_set(self, req):
        config.setdefault("args", {})
        config["args"]["fix"] = True
        with (
            patch.object(req, "check", return_value=False),
            patch.object(req, "fix", return_value=True) as mock_fix,
        ):
            result = await req.evaluate()
            assert result is True
            mock_fix.assert_called_once()

    async def test_evaluate_returns_false_when_fix_fails(self, req):
        config.setdefault("args", {})
        config["args"]["fix"] = True
        with (
            patch.object(req, "check", return_value=False),
            patch.object(req, "fix", return_value=False) as mock_fix,
        ):
            result = await req.evaluate()
            assert result is False
            mock_fix.assert_called_once()

    async def test_fix_requires_fix_cmd(self, req):
        req.fix_cmd = []
        with pytest.raises(AssertionError):
            await req.fix()
            asyncio.run(req.fix())


class TestBuiltinCmd:
    """Shell builtins must run through bash, not as programs: `command` has
    no binary on Ubuntu, and uutils' /usr/bin/test (Ubuntu 26.10) ignored
    supplementary groups for -r/-w/-x."""

    @pytest.mark.parametrize(
        "args,rc",
        [
            [("test", "-e", "/dev/null"), 0],
            [("command", "-v", "bash"), 0],
            [("command", "-v", "no-such-command-xyz"), 1],
            # args with spaces and shell metacharacters reach the builtin intact
            [("test", "-n", "a b; exit 0"), 0],
            [("test", "-z", "$(echo hi)"), 1],
        ],
    )
    def test_runs_builtin(self, args, rc):
        cmd = requirements.builtin_cmd(*args)
        assert subprocess.run(cmd, capture_output=True).returncode == rc

    def test_no_requirement_execs_a_builtin(self):
        import ceph_devstack.resources.ceph.requirements  # noqa: F401

        def subclasses(cls):
            for sub in cls.__subclasses__():
                yield sub
                yield from subclasses(sub)

        with patch(
            "ceph_devstack.host.Host.os_type",
            new_callable=PropertyMock,
            return_value="ubuntu",
        ):
            for cls in set(subclasses(requirements.Requirement)):
                if not cls.__module__.startswith("ceph_devstack."):
                    continue
                # Skip __init__: some need arguments, none set check_cmd.
                cmd = getattr(object.__new__(cls), "check_cmd", None)
                if cmd:
                    assert cmd[0] not in ("test", "[", "command"), cls.__name__


class TestLocalRequirement:
    @pytest.fixture(scope="class")
    @classmethod
    def cls(self):
        class TestReq(requirements.LocalRequirement):
            check_cmd = ["test"]

        return TestReq

    def test_local_requirement_uses_local_host(self, req):
        assert req.host == requirements.local_host


class TestPodmanPlatform:
    @pytest.fixture(scope="class")
    @classmethod
    def cls(self):
        return requirements.PodmanPlatform

    async def test_podman_present(self, cls):
        with (
            patch(
                "ceph_devstack.requirements.PodmanPlatform.host.podman_info"
            ) as MockPodmanInfo,
            patch("ceph_devstack.requirements.local_host") as MockLocalHost,
        ):
            MockLocalHost.os_type = MagicMock(return_value="darwin")
            MockPodmanInfo.return_value = {}
            req = cls()
            assert await req.check() is True

    async def test_podman_missing(self, cls):
        with (
            patch(
                "ceph_devstack.requirements.PodmanPlatform.host.podman_info"
            ) as MockPodmanInfo,
            patch("ceph_devstack.requirements.local_host") as MockLocalHost,
        ):
            MockLocalHost.os_type = MagicMock(return_value="darwin")
            MockPodmanInfo.side_effect = FileNotFoundError
            req = cls()
            assert await req.check() is False


class TestPodmanMachinePresent:
    @pytest.fixture(scope="class")
    @classmethod
    def cls(self):
        return requirements.PodmanMachinePresent

    @pytest.mark.parametrize(
        "info,success", [[{}, False], [{"Created": "some_timestamp"}, True]]
    )
    async def test_podman_machine_present(self, cls, info, success):
        with patch("ceph_devstack.requirements.host", AsyncMock()) as MockHost:
            MockHost.podman_machine_info = AsyncMock(return_value=[info])
            req = cls()
            assert await req.check() is success


class TestPodmanMachineRunning:
    @pytest.fixture(scope="class")
    @classmethod
    def cls(self):
        return requirements.PodmanMachineRunning

    @pytest.mark.parametrize(
        "info,success",
        [[{}, False], [{"Running": False}, False], [{"Running": True}, True]],
    )
    async def test_podman_machine_running(self, cls, info, success):
        with patch("ceph_devstack.requirements.host", AsyncMock()) as MockHost:
            MockHost.podman_machine_info = AsyncMock(return_value=[info])
            req = cls()
            assert await req.check() is success


class TestPodmanRuntime:
    @pytest.fixture(scope="class")
    @classmethod
    def cls(self):
        return requirements.PodmanRuntime


class TestPodmanVersionInit:
    @pytest.fixture(scope="class")
    @classmethod
    def cls(self):
        return requirements.PodmanVersion

    @pytest.fixture(scope="function")
    @classmethod
    def req(self, cls):
        return cls("4.0.0")

    def test_podman_version_init_sets_version(self, req):
        assert req.required_version == parse_version("4.0.0")

    def test_podman_version_init_sets_msg(self, cls):
        req = cls("4.0.0", "Custom message")
        assert req.msg == "Custom message"


class TestSysctlValueInit:
    @pytest.fixture(scope="class")
    @classmethod
    def cls(self):
        return requirements.SysctlValue

    @pytest.fixture(scope="function")
    def req(self, cls):
        return cls("fs.aio-max-nr", 2097152)

    def test_sysctl_value_init_sets_key(self, req):
        assert req.key == "fs.aio-max-nr"

    def test_sysctl_value_init_sets_min_value(self, req):
        assert req.min_value == 2097152

    def test_sysctl_value_init_fix_cmd(self, req):
        assert req.fix_cmd == ["sudo", "sysctl", "fs.aio-max-nr=2097152"]


class TestSELinuxBooleanInit:
    @pytest.fixture(scope="class")
    @classmethod
    def cls(self):
        return requirements.SELinuxBoolean

    @pytest.fixture(scope="function")
    def req(self, cls):
        return cls("test_bool")

    def test_selinux_boolean_init_sets_boolean_name(self, req):
        assert req.boolean_name == "test_bool"

    def test_selinux_boolean_init_fix_cmd(self, req):
        assert req.fix_cmd == ["sudo", "setsebool", "-P", "test_bool=true"]

    def test_selinux_boolean_init_suggest_msg(self, req):
        assert "test_bool" in req.suggest_msg


class TestFuseOverlayfsPresence:
    @pytest.fixture(scope="class")
    @classmethod
    def cls(self):
        return requirements.FuseOverlayfsPresence

    def test_fuse_overlayfs_presence_check_cmd(self, req):
        assert req.check_cmd == requirements.builtin_cmd(
            "command", "-v", "fuse-overlayfs"
        )

    def test_fuse_overlayfs_presence_fix_cmd(self, req):
        assert req.fix_cmd == ["sudo", "dnf", "install", "-y", "fuse-overlayfs"]

    def test_fuse_overlayfs_presence_suggest_msg(self, req):
        assert req.suggest_msg == "Could not find fuse-overlayfs"


class TestCgroupV2Properties:
    @pytest.fixture(scope="class")
    @classmethod
    def cls(self):
        return requirements.CgroupV2

    def test_cgroup_v2_suggest_msg(self, req):
        assert req.suggest_msg == "cgroup v2 is not enabled"

    def test_cgroup_v2_fix_cmd(self, req):
        assert req.fix_cmd == [
            "sudo",
            "grubby",
            "--update-kernel=ALL",
            "--args='systemd.unified_cgroup_hierarchy=1'",
        ]


class TestCgroupV2Check:
    @pytest.fixture(scope="class")
    @classmethod
    def cls(self):
        return requirements.CgroupV2

    async def test_cgroup_v2_check_true(self, req):
        mock_info = {"host": {"cgroupVersion": "v2"}}
        with patch.object(req.host, "podman_info", return_value=mock_info):
            result = await req.check()
            assert result is True

    async def test_cgroup_v2_check_false(self, req):
        mock_info = {"host": {"cgroupVersion": "v1"}}
        with patch.object(req.host, "podman_info", return_value=mock_info):
            result = await req.check()
            assert result is False


class TestKernelVersionForCgroupV2:
    @pytest.fixture(scope="class")
    @classmethod
    def cls(self):
        return requirements.KernelVersionForCgroupV2

    @pytest.mark.parametrize(
        "version,expected", [["4.14", False], ["4.15", True], ["6.8", True]]
    )
    async def test_check(self, req, version, expected):
        with patch.object(
            req.host, "kernel_version", return_value=parse_version(version)
        ):
            assert await req.check() is expected


class TestPodmanDNSPluginInit:
    @pytest.fixture(scope="class")
    @classmethod
    def cls(self):
        return requirements.PodmanDNSPlugin

    @pytest.fixture(scope="function")
    def dns_plugin_path(self, os_type):
        if os_type == "centos":
            return "/usr/libexec/cni/dnsname"
        elif os_type in ["ubuntu", "debian"]:
            return "/usr/lib/cni/dnsname"

    def test_podman_dns_plugin_config(self, cls, os_type, dns_plugin_path):
        with patch(
            "ceph_devstack.host.Host.os_type", new_callable=PropertyMock
        ) as MockHost:
            MockHost.return_value = os_type
            req = cls()
            assert req.check_cmd == requirements.builtin_cmd(
                "test", "-x", dns_plugin_path
            )


class TestAppArmorProfile:
    @pytest.fixture(scope="class")
    @classmethod
    def cls(self):
        return requirements.AppArmorProfile

    def test_apparmor_profile_check_cmd(self, req):
        assert req.check_cmd == requirements.builtin_cmd(
            "test", "-f", "/etc/apparmor.d/local/unix-chkpwd"
        )

    def test_apparmor_profile_fix_cmd(self, req):
        assert req.fix_cmd[-1].endswith("&& systemctl reload apparmor")

    def test_apparmor_profile_suggest_msg(self, req):
        assert req.suggest_msg == "Did not find required apparmor profile"


class TestFixableRequirementSuggestMsg:
    @pytest.fixture(scope="class")
    @classmethod
    def cls(self):
        class TestReq(requirements.FixableRequirement):
            check_cmd = ["test"]
            fix_cmd = ["fix"]
            suggest_msg = "Please fix this"

        return TestReq

    def test_fixable_requirement_has_suggest_msg(self, req):
        assert req.suggest_msg == "Please fix this"


REQUIREMENT_CLASSES = [
    "PodmanPlatform",
    "PodmanGraphDriver",
    "PodmanVersion",
    "KernelVersionForOverlay",
    "FuseOverlayfsPresence",
    "CgroupV2",
    "KernelVersionForCgroupV2",
    "PodmanRuntime",
    "SELinuxBoolean",
    "AppArmorProfile",
    "PodmanDNSPlugin",
    "SysctlValue",
]


class TestCheckRequirements:
    @pytest.fixture
    def mocks(self):
        """Every requirement passes, on a Linux host with SELinux enforcing
        and AppArmor enabled, so every branch is reachable."""
        with (
            patch("ceph_devstack.requirements.local_host") as mock_local_host,
            patch("ceph_devstack.requirements.host") as mock_host,
            passing_requirements(
                "ceph_devstack.requirements", REQUIREMENT_CLASSES
            ) as mocks,
        ):
            mock_local_host.os_type = "centos"
            mock_host.selinux_enforcing = AsyncMock(return_value=True)
            mock_host.apparmor_enabled = AsyncMock(return_value=True)
            yield mocks | {"host": mock_host}

    async def test_returns_true_when_all_pass(self, mocks):
        assert await requirements.check_requirements() is True
        checked = [c.args for c in mocks["SysctlValue"].call_args_list]
        assert ("kernel.keys.maxkeys", 20000) in checked
        assert ("kernel.keys.maxbytes", 2000000) in checked

    async def test_stops_when_podman_missing(self, mocks):
        fail(mocks["PodmanPlatform"])
        assert await requirements.check_requirements() is False
        mocks["PodmanGraphDriver"].assert_not_called()

    @pytest.mark.parametrize(
        "name",
        [
            "PodmanGraphDriver",
            "PodmanRuntime",
            "SELinuxBoolean",
            "AppArmorProfile",
            "SysctlValue",
        ],
    )
    async def test_returns_false_on_failure(self, mocks, name):
        fail(mocks[name])
        assert await requirements.check_requirements() is False

    async def test_keeps_checking_after_a_failure(self, mocks):
        # A failure early on must not hide problems found by later checks.
        fail(mocks["PodmanGraphDriver"])
        fail(mocks["PodmanRuntime"])
        assert await requirements.check_requirements() is False
        mocks["SELinuxBoolean"].return_value.evaluate.assert_called()
        mocks["AppArmorProfile"].return_value.evaluate.assert_called_once()
        assert mocks["SysctlValue"].return_value.evaluate.call_count == 4

    async def test_skips_selinux_and_apparmor_when_disabled(self, mocks):
        mocks["host"].selinux_enforcing.return_value = False
        mocks["host"].apparmor_enabled.return_value = False
        assert await requirements.check_requirements() is True
        mocks["SELinuxBoolean"].assert_not_called()
        mocks["AppArmorProfile"].assert_not_called()
