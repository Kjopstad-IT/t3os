#!/usr/bin/env python3
"""Installs t3os over the network, from the ISO that stick/build.sh made. See README.md.

    netboot/netboot.py serve [ISO]    make the files below and serve them, until Ctrl-C
    netboot/netboot.py build [ISO]    only make them, for a web server that you already have

ISO is the one in stick/.cache by default. The files go to stick/.cache/netboot:
    www/   boot.ipxe, vmlinuz, initrd, t3os.iso    for HTTP
    tftp/  snponly.efi, ipxe.efi, autoexec.ipxe    for a PC that starts with plain PXE
The ISO has secrets, and everyone who reaches the web server can download it.

EXTRA_CMDLINE adds kernel flags, as in stick/build.sh. Flags that the ISO has already stay.
Needs xorriso and curl. Works on Linux and macOS."""

import argparse
import hashlib
import ipaddress
import os
import re
import socket
import subprocess
import sys
import tarfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HERE = Path(__file__).resolve().parent
CACHE = HERE.parent / "stick" / ".cache"
# The official build. It runs autoexec.ipxe from the TFTP folder that it came from.
IPXE_URL = "https://github.com/ipxe/ipxe/releases/download/v2.0.0/ipxeboot.tar.gz"
IPXE_SHA256 = "01a526d4cc791fc30362259c609d6c506cc64a7bdff51b9a5eb788354e17eee1"
MAC = r"[0-9a-f]{2}(?:-[0-9a-f]{2}){5}"
DEFAULT = "set default auto\n"
OURS = "# Written by netboot.py serve\n"


def fail(message):
    sys.exit(f"netboot: {message}")


def find_iso(path):
    if path:
        return path.resolve() if path.is_file() else fail(f"there is no file {path}")
    found = sorted(CACHE.glob("t3os*.iso"))
    if len(found) != 1:
        fail(f"found {len(found)} ISOs in {CACHE}. Run stick/build.sh first, or name the ISO")
    return found[0]


def check_extra(text):
    """The extra kernel flags as a list. iPXE reads characters such as $ and | itself."""
    flags = text.split()
    for flag in flags:
        if not re.fullmatch(r"[A-Za-z0-9_.,:=/+@%-]+", flag):
            fail(f"EXTRA_CMDLINE: iPXE cannot pass on {flag!r}")
        if flag == "---" or re.match(r"(t3os\.|autoinstall|url=|iso-url=|ip=|BOOTIF=)", flag):
            fail(f"EXTRA_CMDLINE cannot have {flag}")
    return flags


def menu(grub, iso_size, extra=""):
    """boot.ipxe for the GRUB menu of an ISO. Stops when it is not the menu that we know."""
    entries = {}
    for title, body in re.findall(r'^menuentry "([^"\n]*)" \{\n(.*?)^\}', grub, flags=re.M | re.S):
        for line in re.findall(r"^\s*linux\s+/casper/vmlinuz\s+(.*)$", body, flags=re.M):
            args = line.split()
            kinds = [kind for kind in ("auto", "erase") if f"t3os.{kind}" in args]
            if len(kinds) != 1 or kinds[0] in entries or args[0] != "autoinstall" or args.count("---") != 1:
                fail(f"unexpected entry in the boot menu of the ISO: {title}")
            # Everything after --- also goes to the installed system, so our flags come before it.
            end = args.index("---")
            args[end:end] = ["${args}"] + [flag for flag in check_extra(extra) if flag not in args[:end]]
            entries[kinds[0]] = title, " ".join(args)
    if set(entries) != {"auto", "erase"}:
        fail("this ISO does not have the boot menu of t3os. Use the one from stick/build.sh")
    # Room for the ISO and for the initrd itself, which takes about 200 MB.
    text = (HERE / "boot.ipxe").read_text().replace("@SIZE@", str((iso_size >> 20) + 1024))
    for kind, (title, args) in entries.items():
        text = text.replace(f"@{kind.upper()}_TITLE@", title).replace(f"@{kind.upper()}_ARGS@", args)
    return text


def extract(iso, files):
    """Copies files out of an ISO: {path in the ISO: new file}."""
    command = ["xorriso", "-osirrox", "on", "-indev", str(iso)]
    for source, target in files.items():
        command += ["-extract", source, str(target)]
    try:
        result = subprocess.run(command, stdin=subprocess.DEVNULL, capture_output=True, text=True)
    except FileNotFoundError:
        fail("install xorriso first, as for stick/build.sh")
    if result.returncode or not all(target.is_file() for target in files.values()):
        fail(f"{iso} is not a t3os ISO from stick/build.sh, or it is damaged:\n{result.stderr[-1000:]}")


def cpio(files):
    """An initramfs archive of {name: content}, all of them programs."""
    data = b""
    for number, (name, content) in enumerate([*files.items(), ("TRAILER!!!", b"")], 1):
        name = name.encode() + b"\0"
        mode = 0o100755 if content else 0
        fields = (number, mode, 0, 0, 1, 0, len(content), 0, 0, 0, 0, len(name), 0)
        data += b"070701" + b"".join(b"%08X" % field for field in fields) + name
        data += bytes(-len(data) % 4) + content
        data += bytes(-len(data) % 4)
    return data


def add_offline(initrd):
    """Linux unpacks the archives of an initrd one after the other, and a later file wins."""
    script = (HERE / "offline.sh").read_bytes()
    initrd.chmod(0o600)
    with open(initrd, "ab") as file:
        file.write(bytes(-file.tell() % 4) + cpio({"scripts/casper-bottom/58server_network": script}))


def add_ipxe(tftp):
    """iPXE for PCs that start with plain PXE. Without it, the files for HTTP still work."""
    archive = CACHE / "ipxeboot-2.0.0.tar.gz"
    if not archive.is_file():
        part = archive.with_suffix(".part")
        CACHE.mkdir(exist_ok=True)  # not there when the ISO was built somewhere else
        if subprocess.run(["curl", "-fsSL", "--connect-timeout", "30", "-o", str(part), IPXE_URL]).returncode:
            print("netboot: WARNING: could not download iPXE. A PC cannot start with plain PXE. Run this again "
                  "to try again", file=sys.stderr)
            return
        part.replace(archive)
    if hashlib.sha256(archive.read_bytes()).hexdigest() != IPXE_SHA256:
        archive.unlink()
        fail("iPXE has the wrong checksum; run again")
    with tarfile.open(archive) as tar:
        for name in ("snponly.efi", "ipxe.efi"):
            (tftp / name).write_bytes(tar.extractfile(f"ipxeboot/x86_64/{name}").read())
            (tftp / name).chmod(0o644)  # not secret, and as root, dnsmasq sends only files that all can read


def build(iso, out, extra=""):
    """Returns the os.stat of the ISO that the files are from."""
    check_extra(extra)
    iso = iso.resolve()  # it can be our own link from the last time, which goes away below
    source = iso.stat()
    www, tftp = out / "www", out / "tftp"
    grub, build_id = out / "grub.cfg", out / "build-id"
    # Only our own files. The folder can be one that somebody else uses too. autoexec.ipxe is not
    # here, because for another web server the user writes it.
    ours = (grub, build_id, *(www / name for name in ("boot.ipxe", "vmlinuz", "initrd", "t3os.iso")),
            *(tftp / name for name in ("snponly.efi", "ipxe.efi")))
    for old in ours:
        # We only make a link to an ISO. A real one is the user's, and can be the one to read now.
        if old.exists() and not old.is_symlink() and (old.name == "t3os.iso" or old.samefile(iso)):
            fail(f"{old} is not a file from this script, so it stays. Move it, or use another --out")
    for old in ours:
        old.parent.mkdir(parents=True, exist_ok=True)
        if old.is_symlink() or old.exists():
            old.unlink()
    extract(iso, {"/casper/vmlinuz": www / "vmlinuz", "/casper/initrd": www / "initrd",
                  "/boot/grub/grub.cfg": grub, "/t3os/build-id": build_id})
    add_offline(www / "initrd")
    (www / "boot.ipxe").write_text(menu(grub.read_text(), source.st_size, extra))
    (www / "t3os.iso").symlink_to(iso)
    add_ipxe(tftp)
    print(f"netboot: {out} is ready, from {iso.name} (build {build_id.read_text().strip()})")
    return source


class Menus:
    """Which entry starts by itself on which PC. A PC that got the whole ISO starts from its disk
    the next time, so a PC that always starts from the network does not install again and again."""

    def __init__(self, text, erase=()):
        if text.count(DEFAULT) != 1:
            fail("boot.ipxe has no default entry")
        self.text, self.erase, self.installed = text, set(erase), set()
        self.lock = threading.Lock()

    def entry(self, pc):
        with self.lock:
            if pc in self.erase:
                self.erase.remove(pc)  # before the answer, so it can never happen twice
                return "erase"
            return "local" if pc in self.installed else "auto"

    def script(self, entry):
        return self.text.replace(DEFAULT, f"set default {entry}\n").encode()

    def sent_iso(self, pc):
        with self.lock:
            self.installed.add(pc)


def open_files(www, source):
    """Keeps the files of one build open. Otherwise a PC could get the kernel of this build and the
    ISO of the next one, for another PC, when somebody runs stick/build.sh while this serves."""
    files = {name: open(www / name, "rb") for name in ("vmlinuz", "initrd", "t3os.iso")}
    if not os.path.samestat(os.fstat(files["t3os.iso"].fileno()), source):
        fail("the ISO changed just now. Run this again")
    return files


def handler(files, menus):
    class Handler(BaseHTTPRequestHandler):
        timeout = 60  # a PC that was turned off does not keep its download open

        def do_GET(self):
            # Only these files. /<MAC address>/ in front says which PC asks.
            match = re.fullmatch(rf"/(?:({MAC})/)?(boot\.ipxe|vmlinuz|initrd|t3os\.iso)", self.path)
            if not match:
                return self.send_error(404)
            pc, name = match[1] or self.client_address[0], match[2]
            if name == "boot.ipxe":
                entry = menus.entry(pc)
                self.answer(len(body := menus.script(entry)))
                self.wfile.write(body)
                return self.say(f"{pc}: menu, starts {entry!r} by itself")
            file, sent = files[name].fileno(), 0  # several PCs can read it at the same time
            self.answer(os.fstat(file).st_size)
            while block := os.pread(file, 1 << 20, sent):
                self.wfile.write(block)
                sent += len(block)
            self.say(f"{pc}: sent {name}")
            if name == "t3os.iso":
                menus.sent_iso(pc)
                self.say(f"{pc}: the install starts. From now on, its menu starts its own disk by itself")

        def answer(self, size):
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Length", str(size))
            self.end_headers()

        def handle(self):
            try:
                super().handle()
            except OSError as error:
                self.say(f"{self.client_address[0]}: the download stopped: {error}")

        def say(self, text):
            print(time.strftime("%H:%M:%S"), text, flush=True)

        def log_request(self, code="-", size="-"):
            pass

        def log_message(self, form, *args):
            self.say(f"{self.client_address[0]}: " + form % args)

    return Handler


def lan_address():
    """This computer's address on the network that it reaches the internet through. That is usually
    the home network, but it can be a VPN. Sends nothing."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
        try:
            probe.connect(("192.0.2.1", 9))
            address = probe.getsockname()[0]
        except OSError:
            fail("this computer has no network. Name its address with --bind")
    if not ipaddress.ip_address(address).is_private:
        fail(f"{address} is not an address of a home network. If you are sure, use --bind {address}")
    return address


def autoexec(url):
    """What iPXE from tftp/ runs. With no server or no menu, the PC starts from its disk."""
    return f"#!ipxe\n{OURS}dhcp && chain {url}/${{netX/mac:hexhyp}}/boot.ipxe ||\nexit 1\n"


def write_autoexec(path, url):
    if path.exists() and OURS not in path.read_text():
        fail(f"{path} is your own script, so it stays. Use another --out")
    path.write_text(autoexec(url))
    path.chmod(0o644)


def serve(out, source, bind, port, erase):
    www, tftp = out / "www", out / "tftp"
    menus = Menus((www / "boot.ipxe").read_text(), erase)
    try:
        server = ThreadingHTTPServer((bind, port), handler(open_files(www, source), menus))
    except OSError as error:
        fail(f"cannot use {bind}:{port}: {error.strerror}")
    server.daemon_threads = True
    url = f"http://{bind}:{server.server_port}"
    write_autoexec(tftp / "autoexec.ipxe", url)
    mac = erase[0].replace("-", ":") if erase else "MAC-ADDRESS-OF-THE-PC"
    print(f"""
WARNING: the ISO has the SSH host key of the PC, and the Wi-Fi password, Tailscale key and
password hash if you gave them. Until you stop this, everyone who reaches {bind} can download it.

CHECK that {bind} is this computer's address on the network of the PC, and not one of a VPN.
If it is wrong, press Ctrl-C and name the right one with --bind.

If the PC runs iPXE already:
  dhcp
  chain {url}/${{netX/mac:hexhyp}}/boot.ipxe

If it starts with plain PXE (UEFI), run this in another terminal. The router stays as it is:
  sudo dnsmasq --no-daemon --conf-file=/dev/null --leasefile-ro --port=0 --user={os.environ.get("USER", "nobody")} \\
    --dhcp-range={bind},proxy --dhcp-host={mac},set:t3os --dhcp-ignore='tag:!t3os' \\
    --pxe-service=x86-64_EFI,t3os,snponly.efi --pxe-service=BC_EFI,t3os,snponly.efi \\
    --enable-tftp --tftp-root='{tftp}'

Serving {url}. Press Ctrl-C when the PC has restarted after the install.""", flush=True)
    for pc in erase:
        print(f"The next start of {pc} from the network ERASES its internal disk, even if it has data.", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print()


def mac_address(text):
    mac = text.lower().replace(":", "-")
    if not re.fullmatch(MAC, mac):
        raise argparse.ArgumentTypeError(f"{text!r} is not a MAC address such as 52:54:00:12:34:56")
    return mac


def bind_address(text):
    try:
        address = ipaddress.IPv4Address(text)
    except ValueError:
        address = None
    if address is None or address.is_unspecified:
        raise argparse.ArgumentTypeError(f"{text!r} is not one IPv4 address of this computer")
    return text


def parse(argv):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("build", "serve"):
        command = commands.add_parser(name)
        command.add_argument("iso", nargs="?", type=Path, help="default: the one in stick/.cache")
        command.add_argument("--out", type=Path, default=CACHE / "netboot", help="default: %(default)s")
    command.add_argument("--bind", type=bind_address, help="this computer's address on the network of the PC (default: the one "
                         "that it reaches the internet with, which can be a VPN)")
    command.add_argument("--port", type=int, default=8080, help="default: %(default)s")
    command.add_argument("--erase-once", type=mac_address, action="append", default=[], metavar="MAC",
                         help="for a PC without a screen: the next start of this PC from the network ERASES its "
                              "internal disk and installs. Only the next one")
    return parser.parse_args(argv)


def main(argv=None):
    options = parse(argv)
    os.umask(0o077)
    bind = options.command == "serve" and (options.bind or lan_address())
    source = build(find_iso(options.iso), options.out.resolve(), os.environ.get("EXTRA_CMDLINE", ""))
    if options.command == "serve":
        serve(options.out.resolve(), source, bind, options.port, options.erase_once)


if __name__ == "__main__":
    main()
