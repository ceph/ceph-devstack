import json
import os

from pathlib import Path
from subprocess import CalledProcessError
from unittest.mock import patch

import pytest

from ceph_devstack.resources.ceph import TestNode as _TestNode
from ceph_devstack import config

CONTAINERS = "ceph_devstack.resources.ceph.containers"


class TestTestnode:
    @pytest.fixture(scope="class")
    @classmethod
    def cls(self) -> type[_TestNode]:
        return _TestNode

    def test_testnode_loop_device_count_default_to_one(self, cls):
        testnode = cls("testnode_1")
        assert testnode.loop_device_count == 1

    def test_testnode_create_cmd_includes_attached_devices(self, cls):
        testnode = cls("testnode_1")
        testnode.devices = ["/dev/loop17", "/dev/loop3"]
        with patch(
            "ceph_devstack.resources.ceph.containers.host.path_exists",
            return_value=False,
        ):
            create_cmd = testnode.create_cmd
        assert [a for a in create_cmd if a.startswith("--device=")] == [
            "--device=/dev/loop17",
            "--device=/dev/loop3",
        ]

    def test_testnode_has_no_devices_before_attaching(self, cls):
        assert cls("testnode_1").devices == []

    def test_testnode_create_cmd_mounts_run_udev_read_only(self, cls):
        create_cmd = cls("testnode_1").create_cmd
        index = create_cmd.index("/run/udev:/run/udev:ro")
        assert create_cmd[index - 1] == "-v"

    def test_testnode_create_cmd_unmasks_proc_for_nested_containers(self, cls):
        create_cmd = cls("testnode_1").create_cmd
        index = create_cmd.index("unmask=/proc/*")
        assert create_cmd[index - 1] == "--security-opt"

    def test_testnode_loop_images_are_based_on_loop_device_count_config(self, cls):
        config.load(Path(__file__).parent.joinpath("fixtures", "testnode-config.toml"))
        testnode = cls("testnode_1")
        assert testnode.loop_device_count == 4
        assert testnode.loop_images == [
            os.path.join(testnode.loop_img_dir, f"testnode_1-{i}") for i in range(4, 8)
        ]

    def test_get_available_dmi_mounts_with_all_files_present(self, cls):
        testnode = cls("testnode_1")
        with patch(
            "ceph_devstack.resources.ceph.containers.host.path_exists"
        ) as mock_exists:
            mock_exists.return_value = True
            mounts = testnode._get_available_dmi_mounts()
            assert mounts == [
                "-v",
                "/dev/null:/sys/class/dmi/id/board_serial",
                "-v",
                "/dev/null:/sys/class/dmi/id/chassis_serial",
                "-v",
                "/dev/null:/sys/class/dmi/id/product_serial",
            ]

    def test_get_available_dmi_mounts_with_no_files_present(self, cls):
        testnode = cls("testnode_1")
        with patch(
            "ceph_devstack.resources.ceph.containers.host.path_exists"
        ) as mock_exists:
            mock_exists.return_value = False
            mounts = testnode._get_available_dmi_mounts()
            assert mounts == []

    def test_get_available_dmi_mounts_with_partial_files_present(self, cls):
        testnode = cls("testnode_1")
        with patch(
            "ceph_devstack.resources.ceph.containers.host.path_exists"
        ) as mock_exists:
            # Only board_serial exists
            mock_exists.side_effect = lambda path: "board_serial" in path
            mounts = testnode._get_available_dmi_mounts()
            assert mounts == [
                "-v",
                "/dev/null:/sys/class/dmi/id/board_serial",
            ]

    def test_create_cmd_includes_dmi_mounts_when_available(self, cls):
        config.load(Path(__file__).parent.joinpath("fixtures", "testnode-config.toml"))
        testnode = cls("testnode_1")
        with patch(
            "ceph_devstack.resources.ceph.containers.host.path_exists"
        ) as mock_exists:
            mock_exists.return_value = True
            create_cmd = testnode.create_cmd
            assert "/dev/null:/sys/class/dmi/id/board_serial" in " ".join(create_cmd)
            assert "/dev/null:/sys/class/dmi/id/chassis_serial" in " ".join(create_cmd)
            assert "/dev/null:/sys/class/dmi/id/product_serial" in " ".join(create_cmd)

    def test_create_cmd_excludes_dmi_mounts_when_unavailable(self, cls):
        config.load(Path(__file__).parent.joinpath("fixtures", "testnode-config.toml"))
        testnode = cls("testnode_1")
        with patch(
            "ceph_devstack.resources.ceph.containers.host.path_exists"
        ) as mock_exists:
            mock_exists.return_value = False
            create_cmd = testnode.create_cmd
            cmd_str = " ".join(create_cmd)
            assert "/sys/class/dmi/id/board_serial" not in cmd_str
            assert "/sys/class/dmi/id/chassis_serial" not in cmd_str
            assert "/sys/class/dmi/id/product_serial" not in cmd_str


class FakeStream:
    def __init__(self, data: str):
        self.data = data.encode()

    async def read(self):
        return self.data


class FakeProc:
    def __init__(self, returncode: int = 0, stdout: str = ""):
        self.returncode = returncode
        self.stdout = FakeStream(stdout)

    async def wait(self):
        return self.returncode


class FakeLoopHost:
    """Records commands and emulates losetup's view of attached loops.

    Nothing is executed: TestNode.cmd is replaced with self.cmd.
    """

    def __init__(self, attached=None, free=None, fail_on=None):
        # device -> backing file
        self.attached: dict[str, str] = dict(attached or {})
        self.free = list(free or [f"/dev/loop{n}" for n in range(20, 40)])
        self.fail_on = fail_on or (lambda args: False)
        self.calls: list[list[str]] = []
        self.container_exists = False

    async def cmd(self, args, check=False, force_local=False, stream_output=False):
        self.calls.append(list(args))
        rc, out = self._run(list(args))
        if self.fail_on(list(args)):
            rc, out = 1, ""
        if check and rc != 0:
            raise CalledProcessError(rc, args)
        return FakeProc(rc, out)

    def _run(self, args):
        if args[:2] == ["podman", "container"] and args[2] == "inspect":
            return (0 if self.container_exists else 1), ""
        if args[:2] == ["losetup", "--list"]:
            if not self.attached:
                return 0, ""
            return 0, json.dumps(
                {
                    "loopdevices": [
                        {"name": name, "back-file": back}
                        for name, back in self.attached.items()
                    ]
                }
            )
        if args[:4] == ["sudo", "losetup", "--find", "--show"]:
            if self.fail_on(args):
                return 1, ""
            device = self.free.pop(0)
            self.attached[device] = args[4]
            return 0, device + "\n"
        if args[:3] == ["sudo", "losetup", "-d"]:
            back = self.attached.pop(args[3], None)
            return (0 if back else 1), ""
        return 0, ""

    def detached(self):
        return [c[3] for c in self.calls if c[:3] == ["sudo", "losetup", "-d"]]


class TestTestnodeLoopDevices:
    @pytest.fixture
    def testnode(self, tmp_path):
        config.load(Path(__file__).parent.joinpath("fixtures", "testnode-config.toml"))
        config["data_dir"] = str(tmp_path)
        config["containers"]["testnode"]["loop_device_size"] = "1G"
        return _TestNode("testnode_1")

    @pytest.fixture(autouse=True)
    def no_host_paths(self):
        with patch(f"{CONTAINERS}.host.path_exists", return_value=False):
            yield

    def install(self, testnode, fake):
        testnode.cmd = fake.cmd
        return fake

    async def test_create_attaches_with_find_show_and_uses_returned_devices(
        self, testnode
    ):
        free = ["/dev/loop9", "/dev/loop2", "/dev/loop31", "/dev/loop0"]
        fake = self.install(testnode, FakeLoopHost(free=free))
        await testnode.create()

        attach_calls = [c for c in fake.calls if c[:2] == ["sudo", "losetup"]]
        assert attach_calls == [
            ["sudo", "losetup", "--find", "--show", image]
            for image in testnode.loop_images
        ]
        assert not any("mknod" in c for c in fake.calls)
        assert not any(c[:3] == ["sudo", "rm", "-f"] for c in fake.calls)
        assert testnode.devices == free
        create_cmd = next(
            c for c in fake.calls if c[:3] == ["podman", "container", "create"]
        )
        assert [a for a in create_cmd if a.startswith("--device=")] == [
            f"--device={device}" for device in free
        ]
        for device in testnode.devices:
            assert ["sudo", "chown", f"{os.getuid()}:{os.getgid()}", device] in (
                fake.calls
            )
            assert ["chcon", "-t", "fixed_disk_device_t", device] in fake.calls

    async def test_create_checks_loop_module_through_a_shell(self, testnode):
        fake = self.install(testnode, FakeLoopHost())
        await testnode.create_loop_devices()
        assert ["bash", "-c", "lsmod | grep -q loop"] in fake.calls
        assert ["sudo", "modprobe", "loop"] not in fake.calls

    async def test_create_detaches_leftovers_but_not_foreign_loops(self, testnode):
        images = testnode.loop_images
        fake = self.install(
            testnode,
            FakeLoopHost(
                attached={
                    "/dev/loop4": "/var/lib/other/disk.img",
                    "/dev/loop5": images[0],
                    "/dev/loop6": images[1] + " (deleted)",
                    "/dev/loop7": images[2] + "-not-ours",
                },
            ),
        )
        await testnode.create_loop_devices()
        first_attach = next(
            i
            for i, c in enumerate(fake.calls)
            if c[:3] == ["sudo", "losetup", "--find"]
        )
        detach_idx = [
            i for i, c in enumerate(fake.calls) if c[:3] == ["sudo", "losetup", "-d"]
        ]
        assert fake.detached() == ["/dev/loop5", "/dev/loop6"]
        assert all(i < first_attach for i in detach_idx)
        assert fake.attached["/dev/loop4"] == "/var/lib/other/disk.img"
        assert fake.attached["/dev/loop7"] == images[2] + "-not-ours"

    async def test_create_partial_failure_detaches_only_what_it_attached(
        self, testnode
    ):
        images = testnode.loop_images
        fake = self.install(
            testnode,
            FakeLoopHost(
                attached={"/dev/loop0": "/var/lib/other/disk.img"},
                free=["/dev/loop21", "/dev/loop22", "/dev/loop23"],
                fail_on=lambda args: args[:4] == ["sudo", "losetup", "--find", "--show"]
                and args[4] == images[2],
            ),
        )
        with pytest.raises(CalledProcessError):
            await testnode.create()
        assert fake.detached() == ["/dev/loop21", "/dev/loop22"]
        assert fake.attached == {"/dev/loop0": "/var/lib/other/disk.img"}
        assert not any(c[:3] == ["podman", "container", "create"] for c in fake.calls)

    async def test_create_rejects_unexpected_losetup_output(self, testnode):
        fake = self.install(testnode, FakeLoopHost(free=["loop5"]))
        with pytest.raises(RuntimeError, match="unexpected losetup output"):
            await testnode.create_loop_devices()
        assert not any(c[:3] == ["sudo", "chown"] for c in fake.calls)

    async def test_create_existing_container_finds_attached_devices(self, testnode):
        images = testnode.loop_images
        fake = self.install(
            testnode,
            FakeLoopHost(
                attached={
                    "/dev/loop3": "/var/lib/other/disk.img",
                    "/dev/loop11": images[0],
                    "/dev/loop12": images[1],
                }
            ),
        )
        fake.container_exists = True
        await testnode.create()
        assert testnode.devices == ["/dev/loop11", "/dev/loop12"]
        assert not any(c[:2] == ["sudo", "losetup"] for c in fake.calls)

    async def test_remove_detaches_only_owned_loops_and_deletes_images(self, testnode):
        images = testnode.loop_images
        os.makedirs(testnode.loop_img_dir)
        for image in images:
            Path(image).touch()
        fake = self.install(
            testnode,
            FakeLoopHost(
                attached={
                    "/dev/loop0": "/var/lib/other/disk.img",
                    "/dev/loop4": "/somewhere/else/testnode_1-4",
                    "/dev/loop8": images[0],
                    "/dev/loop9": images[3] + " (deleted)",
                }
            ),
        )
        with patch(f"{CONTAINERS}.host.path_exists", side_effect=os.path.exists):
            await testnode.remove()
        assert fake.detached() == ["/dev/loop8", "/dev/loop9"]
        assert set(fake.attached) == {"/dev/loop0", "/dev/loop4"}
        assert not any(os.path.exists(image) for image in images)

    async def test_remove_with_no_loop_devices(self, testnode):
        fake = self.install(testnode, FakeLoopHost())
        await testnode.remove()
        assert fake.detached() == []
