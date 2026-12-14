import json
import os
import re
import sys

from pathlib import Path
from typing import List

from ceph_devstack import config, DEFAULT_CONFIG_PATH, logger
from ceph_devstack.host import host
from ceph_devstack.resources.container import Container


ARCHIVE_MOUNT_SUFFIX = "" if sys.platform == "darwin" else ":z"
LOOP_DEVICE_RE = re.compile(r"/dev/loop\d+")


class Postgres(Container):
    create_cmd = [
        "podman",
        "container",
        "create",
        "-i",
        "--network",
        "ceph-devstack",
        "-p",
        "5432:5432",
        "--health-cmd",
        "CMD pg_isready -q -d paddles -U admin",
        "--health-interval",
        "10s",
        "--health-retries",
        "2",
        "--health-timeout",
        "5s",
        "--name",
        "{name}",
        "{image}",
    ]
    env_vars = {
        "POSTGRES_USER": "root",
        "POSTGRES_PASSWORD": "password",
        "APP_DB_USER": "admin",
        "APP_DB_PASS": "password",
        "APP_DB_NAME": "paddles",
    }

    def __init__(self, name: str = ""):
        super().__init__(name)
        username = self.env_vars["APP_DB_USER"]
        password = self.env_vars["APP_DB_PASS"]
        db_name = self.env_vars["APP_DB_NAME"]
        self.paddles_sqla_url = (
            f"postgresql+psycopg2://{username}:{password}@postgres:5432/{db_name}"
        )


class Beanstalk(Container):
    _name = "beanstalk"
    create_cmd = [
        "podman",
        "container",
        "create",
        "-i",
        "--network",
        "ceph-devstack",
        "-p",
        "11300:11300",
        "--name",
        "{name}",
        "{image}",
    ]


class Paddles(Container):
    create_cmd = [
        "podman",
        "container",
        "create",
        "-i",
        "--network",
        "ceph-devstack",
        "-p",
        "8080:8080",
        "--health-cmd",
        "CMD curl -f http://0.0.0.0:8080",
        "--health-interval",
        "10s",
        "--health-retries",
        "30",
        "--health-timeout",
        "5s",
        "--name",
        "{name}",
        "{image}",
    ]
    env_vars = {
        "PADDLES_SERVER_HOST": "0.0.0.0",
        "PADDLES_JOB_LOG_HREF_TEMPL": f"http://{host.hostname()}:8000"
        "/{run_name}/{job_id}/teuthology.log",
    }


class Archive(Container):
    cmd_vars = Container.cmd_vars + ["archive_dir"]
    create_cmd = [
        "podman",
        "container",
        "create",
        "-i",
        "--network",
        "ceph-devstack",
        "-p",
        "8000:8000",
        "-v",
        "{archive_dir}:/archive" + ARCHIVE_MOUNT_SUFFIX,
        "--name",
        "{name}",
        "{image}",
        "python3",
        "-m",
        "http.server",
        "-d",
        "/archive",
    ]

    @property
    def archive_dir(self):
        return (Path(config["data_dir"]) / "archive").expanduser()


class Pulpito(Container):
    create_cmd = [
        "podman",
        "container",
        "create",
        "-i",
        "--network",
        "ceph-devstack",
        "-p",
        "8081:8081",
        "--health-cmd",
        "CMD curl -f http://0.0.0.0:8081",
        "--health-interval",
        "10s",
        "--health-retries",
        "10",
        "--health-timeout",
        "5s",
        "--name",
        "{name}",
        "{image}",
    ]
    env_vars = {
        "PULPITO_PADDLES_ADDRESS": "http://paddles:8080",
        "VITE_MACHINE_TYPE": "testnode",
    }


class TestNode(Container):
    _image_name = "teuthology-testnode"
    capabilities = [
        "SYS_ADMIN",
        "NET_ADMIN",
        "SYS_TIME",
        "SYS_RAWIO",
        "MKNOD",
        "NET_RAW",
        "SETUID",
        "SETGID",
        "CHOWN",
        "SYS_PTRACE",
        "SYS_TTY_CONFIG",
        "AUDIT_WRITE",
        "AUDIT_CONTROL",
    ]
    env_vars = {
        "SSH_PUBKEY": "",
        "CEPH_VOLUME_ALLOW_LOOP_DEVICES": "true",
    }

    def __init__(self, name: str = ""):
        super().__init__(name=name)
        self.index = 0
        if "_" in self.name:
            self.index = int(self.name.split("_")[-1])
        self.loop_device_count = config["containers"]["testnode"].get(
            "loop_device_count", 1
        )
        # Loop devices attached to this testnode's image files. The kernel
        # picks the numbers, so they are only known after attaching or
        # after asking losetup (see attached_loop_devices()).
        self.devices: List[str] = []

    @property
    def loop_img_dir(self):
        return (Path(config["data_dir"]) / "disk_images").expanduser()

    @property
    def loop_images(self) -> List[str]:
        """Paths of this testnode's backing image files."""
        first = self.loop_device_count * self.index
        return [
            os.path.join(self.loop_img_dir, f"{self.name}-{first + i}")
            for i in range(self.loop_device_count)
        ]

    @property
    def create_cmd(self):
        return [
            "podman",
            "container",
            "create",
            "--rm",
            "-i",
            "--network",
            "ceph-devstack",
            "--systemd=always",
            "--cgroupns=host",
            "--secret",
            "id_rsa.pub",
            "-p",
            "22",
            "--cap-add",
            ",".join(self.capabilities),
            "--security-opt",
            "unmask=/sys/dev/block",
            # With this container's /proc paths masked, crun inside it fails
            # to mask them for nested containers (e.g. "mount `tmpfs` to
            # `proc/acpi`: Permission denied", seen with podman 5.8/crun 1.29).
            "--security-opt",
            "unmask=/proc/*",
            "-v",
            "/sys/dev/block:/sys/dev/block",
            "-v",
            "/sys/fs/cgroup:/sys/fs/cgroup",
            "-v",
            "/dev/fuse:/dev/fuse",
            "-v",
            "/dev/disk:/dev/disk",
            "-v",
            "/run/udev:/run/udev:ro",
            *self._get_available_dmi_mounts(),
            *self.additional_volumes,
            "--device",
            "/dev/net/tun",
            *[f"--device={device}" for device in self.devices],
            "--name",
            "{name}",
            "{image}",
        ]

    @property
    def additional_volumes(self):
        volumes = []
        if (
            sshd_config := DEFAULT_CONFIG_PATH.parent.joinpath(
                "sshd_config"
            ).expanduser()
        ) and sshd_config.exists():
            volumes.extend(
                [
                    "-v",
                    f"{sshd_config}:/etc/ssh/sshd_config.d/teuthology.conf:z",
                ]
            )
        return volumes

    async def create(self):
        if await self.exists():
            self.devices = await self.attached_loop_devices()
        else:
            await self.create_loop_devices()
        await super().create()

    async def remove(self):
        await super().remove()
        await self.remove_loop_devices()

    async def attached_loop_devices(self) -> List[str]:
        """Loop devices currently attached to this testnode's image files.

        Ownership is decided by backing file, never by device number, so loop
        devices used by anything else on the host are left alone.
        """
        proc = await self.cmd(
            ["losetup", "--list", "--json", "--output", "NAME,BACK-FILE"],
            check=True,
        )
        assert proc.stdout is not None
        out = (await proc.stdout.read()).decode().strip()
        if not out:
            # losetup prints nothing when no loop devices are attached
            return []
        images = set(self.loop_images)
        images |= {os.path.realpath(image) for image in images}
        devices = []
        for entry in json.loads(out).get("loopdevices", []):
            back_file = (entry.get("back-file") or "").removesuffix(" (deleted)")
            if back_file in images:
                devices.append(entry["name"])
        return devices

    async def detach_loop_devices(self, devices: List[str]):
        for device in devices:
            await self.cmd(["sudo", "losetup", "-d", device])

    async def create_loop_devices(self) -> None:
        size = config["containers"]["testnode"]["loop_device_size"]
        os.makedirs(self.loop_img_dir, exist_ok=True)
        proc = await self.cmd(["bash", "-c", "lsmod | grep -q loop"])
        if proc and await proc.wait() != 0:
            await self.cmd(["sudo", "modprobe", "loop"])
        # Leftovers from a crashed or interrupted run
        await self.detach_loop_devices(await self.attached_loop_devices())
        attached: List[str] = []
        try:
            for loop_img_name in self.loop_images:
                await self.cmd(
                    [
                        "sudo",
                        "dd",
                        "if=/dev/null",
                        f"of={loop_img_name}",
                        "bs=1",
                        "count=0",
                        f"seek={size}",
                    ],
                    check=True,
                )
                attached.append(await self.attach_loop_device(loop_img_name))
        except BaseException:
            await self.detach_loop_devices(attached)
            raise
        self.devices = attached

    async def attach_loop_device(self, loop_img_name: str) -> str:
        # Let the kernel pick a free device: asking for a specific one races
        # with anything else on the host that sets up loop devices.
        proc = await self.cmd(
            ["sudo", "losetup", "--find", "--show", loop_img_name],
            check=True,
        )
        assert proc.stdout is not None
        device = (await proc.stdout.read()).decode().strip()
        if not LOOP_DEVICE_RE.fullmatch(device):
            raise RuntimeError(
                f"{self.name}: unexpected losetup output for {loop_img_name}: "
                f"{device!r}"
            )
        try:
            await self.cmd(
                ["sudo", "chown", f"{os.getuid()}:{os.getgid()}", device],
                check=True,
            )
            await self.cmd(["chcon", "-t", "fixed_disk_device_t", device])
        except BaseException:
            await self.detach_loop_devices([device])
            raise
        return device

    async def remove_loop_devices(self):
        await self.detach_loop_devices(await self.attached_loop_devices())
        self.devices = []
        for loop_img_name in self.loop_images:
            if host.path_exists(loop_img_name):
                os.remove(loop_img_name)

    def _get_available_dmi_mounts(self) -> List[str]:
        """Return volume mount args for DMI files that exist on the host.

        cephadm tries to access DMI-related files, and by default they have 600
        permissions on the host. We mount /dev/null to make them accessible but empty.
        However, in nested virtualization these files may not exist at all, so we
        only mount them if they're present on the host.
        """
        dmi_files = [
            "board_serial",
            "chassis_serial",
            "product_serial",
        ]
        mounts = []
        for dmi_file in dmi_files:
            dmi_path = f"/sys/class/dmi/id/{dmi_file}"
            if host.path_exists(dmi_path):
                mounts.extend(["-v", f"/dev/null:{dmi_path}"])
        return mounts


class Teuthology(Container):
    cmd_vars: List[str] = ["name", "image", "image_tag", "archive_dir"]

    build_cmd: List[str] = [
        "podman",
        "build",
        "-t",
        "{name}:{image_tag}",
        "-f",
        "./containers/teuthology-dev/Dockerfile",
        ".",
    ]

    @property
    def create_cmd(self):
        cmd = [
            "podman",
            "container",
            "create",
            "-i",
            "--label",
            f"testnode_count={config['containers']['testnode']['count']}",
            "--network",
            "ceph-devstack",
            "--secret",
            "id_rsa",
            "-v",
            "{archive_dir}:/archive_dir" + ARCHIVE_MOUNT_SUFFIX,
        ]
        ansible_inv = os.environ.get("ANSIBLE_INVENTORY_PATH")
        if ansible_inv:
            cmd += [
                "-v",
                f"{ansible_inv}/inventory:/etc/ansible/hosts",
                "-v",
                f"{ansible_inv}/secrets:/etc/ansible/secrets",
            ]
        ssh_auth_socket = os.environ.get("SSH_AUTH_SOCK")
        if ssh_auth_socket and host.path_exists(ssh_auth_socket):
            cmd += [
                "-v",
                f"{ssh_auth_socket}:{ssh_auth_socket}",
                "-e",
                f"SSH_AUTH_SOCK={ssh_auth_socket}",
            ]
        custom_conf = os.environ.get("TEUTHOLOGY_CONF")
        if custom_conf:
            cmd += [
                "-v",
                f"{custom_conf}:/tmp/conf.yaml",
                "-e",
                "TEUTHOLOGY_CONF=/tmp/conf.yaml",
            ]
        teuthology_yaml = os.environ.get("TEUTHOLOGY_YAML")
        if teuthology_yaml:
            cmd += [
                "-v",
                f"{teuthology_yaml}:/root/.teuthology.yaml",
            ]
        cmd += [
            "--name",
            "{name}",
            "{image}",
        ]
        return cmd

    env_vars = {
        "SSH_PRIVKEY": "",
        "SSH_PRIVKEY_FILE": "",
        "TEUTHOLOGY_MACHINE_TYPE": "",
        "TEUTHOLOGY_TESTNODES": "",
        "TEUTHOLOGY_BRANCH": "",
        "TEUTHOLOGY_CEPH_BRANCH": "",
        "TEUTHOLOGY_CEPH_REPO": "",
        "TEUTHOLOGY_SUITE": "",
        "TEUTHOLOGY_SUITE_BRANCH": "",
        "TEUTHOLOGY_SUITE_REPO": "",
        "TEUTHOLOGY_SUITE_EXTRA_ARGS": "",
    }

    @property
    def archive_dir(self) -> Path:
        return (Path(config["data_dir"]) / "archive").expanduser()

    async def create(self):
        self.archive_dir.expanduser().resolve().mkdir(parents=True, exist_ok=True)
        # The container keeps the environment it was created with: the
        # TEUTHOLOGY_* settings and an SSH agent socket that may be gone by
        # its next start. A stopped one holds nothing the archive does not,
        # so replace it with one built from the current environment.
        if await self.exists() and not await self.is_running():
            logger.info(f"{self.name}: recreating from the current environment")
            await self.remove()
        await super().create()
