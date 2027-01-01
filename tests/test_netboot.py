"""The network install: the boot menu that netboot.py makes, its web server, and early.sh with an ISO in memory.
Run: python3 -m unittest discover tests"""

import contextlib
import http.client
import importlib.util
import io
import os
import re
import shutil
import subprocess
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock

import test_installer

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("netboot", ROOT / "netboot/netboot.py")
netboot = importlib.util.module_from_spec(spec)
spec.loader.exec_module(netboot)
GRUB = (ROOT / "stick/grub.cfg").read_text().replace("@RELEASE@", "Alpha Release 0.0.9, 719de94")
PC, OTHER = "52-54-00-12-34-56", "52-54-00-00-00-01"


def grub(extra=""):
    return GRUB.replace("@EXTRA_CMDLINE@", extra)


def menu(extra="", text=None):
    return netboot.menu(grub() if text is None else text, 3 << 30, extra)


def commands(script):
    """{entry: kernel arguments} of boot.ipxe."""
    return dict(re.findall(r"^:(\w+)\nkernel \$\{base\}vmlinuz initrd=initrd (.*) \|\| goto failed$", script, flags=re.M))


class Quiet(unittest.TestCase):
    def setUp(self):
        self.out, self.err = io.StringIO(), io.StringIO()
        for redirect in (contextlib.redirect_stdout(self.out), contextlib.redirect_stderr(self.err)):
            redirect.__enter__()
            self.addCleanup(redirect.__exit__, None, None, None)

    def stops(self, text, function, *args):
        with self.assertRaises(SystemExit) as stop:
            function(*args)
        self.assertIn(text, f"{stop.exception.code} {self.err.getvalue()}")


class MenuTests(Quiet):
    def test_linux_gets_the_flags_of_the_usb_stick_and_the_iso(self):
        script = menu(text=grub("console=ttyS0"))
        self.assertEqual(commands(script), {
            kind: f"autoinstall t3os.{kind} quiet console=tty9 console=ttyS0 ${{args}} --- quiet" for kind in ("auto", "erase")})
        # casper also takes url=, but then cloud-init downloads the ISO a second time.
        self.assertRegex(script, r"(?m)^set args ip=dhcp BOOTIF=01-\$\{netX/mac:hexhyp\} iso-url=\$\{base\}t3os\.iso initramfs_options=size=4096m$")
        self.assertNotRegex(script, r"@[A-Z_]+@")
        self.assertIn("item auto Install t3os on an empty disk (Alpha Release 0.0.9, 719de94)\n", script)
        self.assertIn("item erase Install t3os and ERASE the internal disk, even if it has data\n", script)

    def test_only_a_choice_erases(self):
        script = menu()
        self.assertIn("\nset default auto\n", script)
        self.assertEqual(re.findall(r"(?:default|goto) erase", script), [])
        self.assertIn("|| goto local\ngoto ${entry}", script)  # Esc
        self.assertTrue(script.endswith(":local\nexit 1\n"))

    def test_extra_flags(self):
        script = menu(text=grub("console=ttyS0"), extra="console=ttyS0 console=ttyS1,115200n8")
        for args in commands(script).values():  # once each, and not in the installed system
            self.assertEqual(args.split(" --- ")[0].split()[3:], ["console=tty9", "console=ttyS0", "${args}", "console=ttyS1,115200n8"])
        for extra in ("t3os.erase", "a ---", "url=http://x/y.iso", "ip=off", "a || shell", "${x}", "a;b", "a#b", 'a="b'):
            with self.subTest(extra=extra):
                self.stops("EXTRA_CMDLINE", menu, extra)

    def test_stops_when_the_menu_of_the_iso_is_another_one(self):
        ubuntu = 'menuentry "Try or Install Ubuntu Server" {\n    linux  /casper/vmlinuz  --- \n}\n'
        self.stops("unexpected entry", menu, "", ubuntu)
        self.stops("does not have the boot menu of t3os", menu, "", "")
        for old, new in (("t3os.auto", "t3os.erase"), ("t3os.auto", "t3os.auto t3os.erase"), ("--- quiet", ""), ("t3os.erase", "")):
            with self.subTest(new=new):
                self.stops("unexpected entry", menu, "", grub().replace(old, new))

    def test_plain_pxe_starts_the_menu_or_the_disk(self):
        self.assertEqual(netboot.autoexec("http://192.0.2.1:8080"), "#!ipxe\n# Written by netboot.py serve\n"
                         "dhcp && chain http://192.0.2.1:8080/${netX/mac:hexhyp}/boot.ipxe ||\nexit 1\n")


class ArgumentTests(Quiet):
    def test_mac_addresses(self):
        for text in ("52:54:00:12:34:56", "52-54-00-12-34-56", "52:54:00:12:34:56".upper()):
            self.assertEqual(netboot.parse(["serve", "--erase-once", text]).erase_once, [PC])
        for text in ("", "all", "52:54:00:12:34", "52:54:00:12:34:5g", "52:54:00:12:34:56:78"):
            self.stops("is not a MAC address", netboot.parse, ["serve", "--erase-once", text])
        self.assertEqual(netboot.parse(["serve"]).erase_once, [])

    def test_the_address_is_one_address(self):
        self.assertEqual(netboot.parse(["serve", "--bind", "192.0.2.1"]).bind, "192.0.2.1")
        for text in ("0.0.0.0", "", "localhost", "::"):
            self.stops("is not one IPv4 address", netboot.parse, ["serve", "--bind", text])

    def test_finds_the_iso(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(netboot, "CACHE", Path(tmp)):
            Path(tmp, "ubuntu-26.04-live-server-amd64.iso").touch()
            self.stops("found 0 ISOs", netboot.find_iso, None)
            iso = Path(tmp, "t3os-1.iso")
            iso.touch()
            self.assertEqual(netboot.find_iso(None), iso)
            Path(tmp, "t3os-2.iso").touch()
            self.stops("found 2 ISOs", netboot.find_iso, None)
            self.stops("there is no file", netboot.find_iso, Path(tmp, "other.iso"))


class BuildTests(Quiet):
    @unittest.skipUnless(shutil.which("xorriso"), "needs xorriso")
    def test_makes_the_files_from_an_iso(self):
        with tempfile.TemporaryDirectory() as tmp:
            tree, iso, out = Path(tmp, "tree"), Path(tmp, "t3os-test.iso"), Path(tmp, "out")
            files = {"casper/vmlinuz": "linux", "casper/initrd": "ubuntu", "boot/grub/grub.cfg": grub(), "t3os/build-id": "20270101-000000\n"}
            for name, text in files.items():
                (tree / name).parent.mkdir(parents=True, exist_ok=True)
                (tree / name).write_text(text)
                (tree / name).chmod(0o444)
            subprocess.run(["xorriso", "-as", "mkisofs", "-quiet", "-R", "-o", iso, tree], check=True, capture_output=True)
            with mock.patch.object(netboot, "add_ipxe"):
                (out / "www").mkdir(parents=True)
                (out / "www/other").write_text("not ours")
                for _ in range(2):  # again over the old files
                    netboot.build(iso, out)
                self.assertEqual((out / "www/other").read_text(), "not ours")
                (out / "www/other").unlink()
                self.assertIn("build 20270101-000000", self.out.getvalue())
                self.assertEqual(sorted(path.name for path in (out / "www").iterdir()), ["boot.ipxe", "initrd", "t3os.iso", "vmlinuz"])
                self.assertEqual((out / "www/boot.ipxe").read_text(), netboot.menu(grub(), iso.stat().st_size))
                self.assertEqual((out / "www/t3os.iso").read_bytes(), iso.read_bytes())
                initrd = (out / "www/initrd").read_bytes()
                self.assertEqual(initrd[:8], b"ubuntu\0\0")
                self.assertEqual(initrd[8:14], b"070701")
                (tree / "t3os/build-id").unlink()
                iso.unlink()
                subprocess.run(["xorriso", "-as", "mkisofs", "-quiet", "-R", "-o", iso, tree], check=True, capture_output=True)
                self.stops("is not a t3os ISO", netboot.build, iso, out)

    def build(self, iso, out):
        """netboot.build, with an ISO that is not a real one."""
        def extract(_, files):
            for source, target in files.items():
                target.write_text(grub() if source.endswith("grub.cfg") else "x")

        with mock.patch.object(netboot, "add_ipxe"), mock.patch.object(netboot, "extract", extract):
            netboot.build(iso, out)

    def test_never_deletes_the_iso(self):
        with tempfile.TemporaryDirectory() as tmp:
            out, iso = Path(tmp, "out"), Path(tmp, "t3os-1.iso")
            (out / "www").mkdir(parents=True)
            link = Path(tmp, "link")
            link.symlink_to(out)
            # The ISO is in the folder for the files: by its name, by another name of the folder, and
            # where another of our files goes. The last one is there, but it is not the input.
            iso.write_text("the iso")
            for folder, name, given in ((out, "www/t3os.iso", None), (link, "www/t3os.iso", None),
                                        (out, "www/vmlinuz", None), (out, "www/t3os.iso", iso)):
                with self.subTest(folder=folder.name, name=name):
                    (out / "www/boot.ipxe").write_text("the last build")
                    file = out / name
                    file.write_text("the iso")
                    self.stops("is not a file from this script", self.build, given or folder / name, out)
                    self.assertEqual(file.read_text(), "the iso")
                    self.assertEqual((out / "www/boot.ipxe").read_text(), "the last build")
                    file.unlink()
            # Our own link from the last build is good as the input.
            self.build(iso, out)
            for given in (out / "www/t3os.iso", link / "www/t3os.iso", netboot.find_iso(out / "www/t3os.iso")):
                self.build(given, out)
                self.assertEqual(iso.read_text(), "the iso")
                self.assertEqual((out / "www/t3os.iso").resolve(), iso.resolve())

    def test_the_script_of_the_user_stays(self):
        with tempfile.TemporaryDirectory() as tmp:
            out, iso = Path(tmp, "out"), Path(tmp, "t3os-1.iso")
            iso.touch()
            self.build(iso, out)
            script = out / "tftp/autoexec.ipxe"
            netboot.write_autoexec(script, "http://192.0.2.1:8080")
            netboot.write_autoexec(script, "http://192.0.2.1:8081")  # ours, so serve replaces it
            self.assertEqual(script.read_text(), netboot.autoexec("http://192.0.2.1:8081"))
            script.write_text("#!ipxe\nmine\n")
            self.build(iso, out)
            self.stops("is your own script", netboot.write_autoexec, script, "http://192.0.2.1:8080")
            self.assertEqual(script.read_text(), "#!ipxe\nmine\n")

    @unittest.skipUnless(shutil.which("cpio"), "needs cpio")
    def test_the_installer_gets_no_network(self):
        script = (ROOT / "netboot/offline.sh").read_bytes()
        name = "scripts/casper-bottom/58server_network"
        with tempfile.TemporaryDirectory() as tmp:
            subprocess.run(["cpio", "-idm"], input=netboot.cpio({name: script}), cwd=tmp, check=True, capture_output=True)
            self.assertEqual(Path(tmp, name).read_bytes(), script)
            self.assertTrue(os.access(Path(tmp, name), os.X_OK))


class ServerTests(Quiet):
    def setUp(self):
        super().setUp()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        www = Path(tmp.name, "www")
        www.mkdir()
        for name in ("vmlinuz", "initrd", "t3os.iso"):
            (www / name).write_text(f"this is {name}")
        Path(tmp.name, "secret").write_text("secret")
        (www / "other").write_text("other")
        self.www, files = www, netboot.open_files(www, (www / "t3os.iso").stat())
        for file in files.values():
            self.addCleanup(file.close)
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), netboot.handler(files, netboot.Menus(menu(), [PC])))
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def get(self, path):
        connection = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=10)
        try:
            connection.request("GET", path)
            answer = connection.getresponse()
            return answer.status, answer.read().decode()
        finally:
            connection.close()

    def starts(self, pc):
        status, script = self.get(f"/{pc}/boot.ipxe")
        self.assertEqual(status, 200)
        return re.findall(r"^set default (\w+)$", script, flags=re.M)

    def test_serves_only_its_files(self):
        for name in ("vmlinuz", "initrd", "t3os.iso"):
            for path in (f"/{name}", f"/{PC}/{name}"):
                self.assertEqual(self.get(path), (200, f"this is {name}"))
        for path in ("/", "/other", "/../secret", "/%2e%2e/secret", f"/{PC}/", f"/{PC}/../../secret", "/x/vmlinuz", "/vmlinuz?x"):
            with self.subTest(path=path):
                self.assertEqual(self.get(path)[0], 404)

    def test_a_new_iso_does_not_mix_with_the_old_files(self):
        old = (self.www / "t3os.iso").stat()
        for name in ("vmlinuz", "initrd", "t3os.iso"):  # as stick/build.sh and netboot.py do it
            (self.www / "new").write_text("for another PC")
            (self.www / "new").replace(self.www / name)
            self.assertEqual(self.get(f"/{name}"), (200, f"this is {name}"))
        self.stops("the ISO changed", netboot.open_files, self.www, old)

    def test_erases_once_and_installs_once(self):
        self.assertEqual(self.starts(OTHER), ["auto"])  # another PC does not use it up
        self.assertEqual(self.starts(PC), ["erase"])
        self.assertEqual(self.starts(PC), ["auto"])  # also when the PC did not get the ISO
        self.get(f"/{PC}/t3os.iso")
        for _ in range(3):
            self.assertEqual(self.starts(PC), ["local"])
        self.assertEqual(self.starts(OTHER), ["auto"])

    def test_knows_a_pc_without_its_mac_address_by_its_ip_address(self):
        self.assertIn("\nset default auto\n", self.get("/boot.ipxe")[1])
        self.get("/t3os.iso")
        self.assertIn("\nset default local\n", self.get("/boot.ipxe")[1])


class IsoInMemoryTests(unittest.TestCase):
    """casper mounts the ISO that it downloaded from /dev/loop0, so /cdrom is 7:0."""

    def install(self, *disks, flag="t3os.auto", full=""):
        with tempfile.TemporaryDirectory() as tmp:
            loop, config = Path(tmp, "devices/virtual/block/loop0"), Path(tmp, "autoinstall.yaml")
            shutil.copy(ROOT / "stick/autoinstall.yaml", config)
            for folder in (loop, Path(tmp, "dev/block")):
                folder.mkdir(parents=True)
            for link in ("loop0", "dev/block/7:0"):
                Path(tmp, link).symlink_to(loop)
            # As lsblk shows it in the installer. The other loop devices are the layers of Ubuntu.
            devices = "loop0 loop 3112632320 0", "loop1 loop 1206751232 0", "sr0 rom 1073741312 0 sata", *disks
            result = subprocess.run(
                ["sh", "-c", test_installer.PROBES + test_installer.GUARD], input=f"autoinstall {flag} ---\n", text=True,
                capture_output=True, env={"disks": "\n".join(devices), "full": full, "layout": "partitions", "boot": "7:0",
                                          "answers": str(config), "sys": tmp, "room": "", "PATH": os.environ["PATH"]})
            return result.stderr or result.stdout

    def test_every_real_disk_counts(self):
        nvme, ssd = test_installer.NVME, test_installer.SSD
        for options in ({}, {"full": "nvme0n1", "flag": "t3os.erase"}):
            self.assertIn("installing on /dev/nvme0n1 ", self.install(nvme, **options))
        self.assertIn(" DISK-NOT-EMPTY: ", self.install(nvme, full="nvme0n1"))
        self.assertIn(" DISKS-NOT-EMPTY: ", self.install(nvme, ssd, full="nvme0n1"))
        self.assertIn(" SEVERAL-DISKS: ", self.install(nvme, ssd, flag="t3os.erase"))
        self.assertIn(" NO-DISK: ", self.install())


if __name__ == "__main__":
    unittest.main()
