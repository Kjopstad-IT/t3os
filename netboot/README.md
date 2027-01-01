# Install t3os over the network

This folder installs t3os on a PC that starts from the network (PXE), without a USB drive. It is
only in this fork. Upstream t3os installs from a USB drive only
([issue 43](https://github.com/pingdotgg/t3os/issues/43)), so do not report problems with it there.

It uses the same ISO as the USB drive, and the same installer. Only the way to the PC is different.

## Before you start

- **The PC:** x86_64, 8 GB of RAM or more, and an Ethernet cable. It must start with UEFI, not with
  legacy BIOS. Turn Secure Boot off for the install. You can turn it on again after the install.
- **This computer:** Linux or macOS on the same network as the PC, with `xorriso` and `curl`. For a
  PC that has no iPXE of its own, also `dnsmasq`.
- **One internal disk.** The installer never asks which disk to use. If one of several internal
  disks has data, it stops, also when the disk that you want is empty. So to install on a spare
  disk, first disconnect the other disks, or turn them off in the firmware setup.
- **A home network that you trust.** The ISO holds the SSH host key of the PC. If you set them, it
  also holds the Wi-Fi password, the Tailscale key and the password hash. HTTP does not encrypt
  them. While the server runs, everyone who can reach it can download the ISO. Nothing proves to
  the PC that the files are yours. Do not do this on an office or guest network.

## Install

1. **Build the ISO,** as for a USB drive. See [stick/README.md](../stick/README.md).

   ```sh
   T3OS_CONFIG=~/.config/t3os/build.env stick/build.sh
   ```

2. **Serve it.** This takes the files out of the ISO and starts a small web server.

   ```sh
   netboot/netboot.py serve
   ```

   **Check the address that it prints.** It must be this computer's address on the network of the
   PC. `serve` takes the address that this computer reaches the internet with, and with a VPN or
   several networks that can be the wrong one. Then name the right one: `--bind <address>`.
   `--port` changes the port, which is 8080.

   It sends four files only, and lists nothing. But it answers everyone who can reach that address,
   also from another network that is routed to yours, such as a VPN or a guest network. Only a
   firewall limits that. So allow these ports only from the network of the PC, and remove the
   rules after the install:

   - TCP 8080, for the ISO. Limit this one to the addresses of that network.
   - For `dnsmasq` in step 3: UDP 67, 69 and 4011, and the UDP ports that TFTP picks. Limit these
     to the network card, because a PC that asks for an address does not have one yet.

3. **Tell the PC where the files are.** `serve` prints the exact commands.

   - **The PC runs iPXE already,** or your PXE server can start an iPXE script. Chain to
     `http://<this computer>:8080/${netX/mac:hexhyp}/boot.ipxe`. The MAC address in the path tells
     the server which PC asks. Without it, the server uses the IP address.
   - **The PC has only the PXE of its firmware.** Run the `dnsmasq` command that `serve` printed,
     with the MAC address of the PC. Your router stays as it is, and still gives out all
     addresses. `dnsmasq` only adds the name of the boot file (proxyDHCP), and only for this one
     PC. It sends iPXE with TFTP, and iPXE gets the rest from the web server.

4. **Start the PC from the network, one time.** Use the boot menu of the firmware (often F12), or a
   one-time network start in Intel AMT or the BMC. Do not put the network first in the boot order.

5. **Choose.** The menu is also on a serial or remote console, if the firmware shows itself there.

   | Entry | What it does |
   |---|---|
   | Install t3os on an empty disk | Starts by itself after 10 seconds. It stops when an internal disk has data, and erases nothing |
   | Install t3os and ERASE the internal disk | Only if you pick it. It stops when the PC has more than one internal disk |
   | Start from the disk of this PC | Leaves the network start |

   **No screen on the PC?** Then this server can pick ERASE for you, for one PC and one start:

   ```sh
   netboot/netboot.py serve --erase-once 52:54:00:12:34:56
   ```

   Check the MAC address twice. The next time that this PC starts from the network, it ERASES its
   disk.

6. **Wait.** The PC downloads the ISO into memory, installs without network, and restarts from its
   disk. The screens are those of the USB install, so ignore what they say about a USB drive.

7. **Stop both programs** with Ctrl-C, as soon as the PC has restarted. Then nobody else can
   download the ISO. Go on as after a USB install, with `stick/find.sh` or `stick/wait.sh`. To
   remove the files, delete `stick/.cache/netboot` and the ISO.

   `serve` keeps the ISO that it started with. After a new `stick/build.sh`, start it again.

## What if the PC always starts from the network?

It does not install again and again:

- A PC that got the whole ISO gets a menu that starts its own disk. ERASE is still there, but never
  starts by itself.
- `--erase-once` works for one menu. The server forgets it before it answers.
- After you start the server again, the empty-disk entry starts by itself again. The installer then
  finds t3os on the disk and stops. Nothing is lost, but the PC waits at that screen.
- With no server, iPXE ends, and the firmware goes on with the next entry, usually the disk.

Another web server does not remember who installed. There, only the check for an empty disk protects
the PC, and a PC that always starts from the network stops at the installer.

## When something is wrong

| You see | Do |
|---|---|
| The PC finds no boot file | Is `dnsmasq` running, with the right MAC address? Does the firewall allow it? |
| iPXE starts, but finds no network card | Use the drivers of iPXE, not those of the firmware: in the `dnsmasq` command, write `ipxe.efi` for `snponly.efi`, both times |
| `Security Violation` or `Access Denied` | Turn Secure Boot off |
| `No space left on device`, or `Unable to find a live file system on the network` | The PC has too little memory, or the download broke. Restart it. Build with `T3OS_LAYER=none` for a smaller ISO |
| A yellow screen with a code | The installer stopped before it erased anything. Do what the screen says |

For a serial console, set `EXTRA_CMDLINE=console=ttyS0` for `netboot.py`. An ISO that was built with
it has it already.

## Use another web server

`netboot/netboot.py build` makes the files and serves nothing:

```
stick/.cache/netboot/
  www/    boot.ipxe  vmlinuz  initrd  t3os.iso    one folder of any HTTP server
  tftp/   snponly.efi  ipxe.efi                   any TFTP server
```

`t3os.iso` is a link to the ISO. `boot.ipxe` finds the other files next to itself, so the address and
the folder do not matter. Write `autoexec.ipxe` into the TFTP folder. `build` never changes it, and
`serve` stops when it finds one that is not its own:

```
#!ipxe
dhcp && chain http://SERVER/FOLDER/boot.ipxe ||
exit 1
```

Everyone who can reach that server can download the ISO. Run `build` again after each new ISO, and
do not build while a PC downloads.

Only your user can read these files and the ISO, because of the secrets in them. A web server that
runs as another user gets `403`. Do not open `stick/.cache` for it. Copy the files to a folder that
only that user can read, here `www-data`, and delete them after the install:

```sh
sudo install -d -o www-data -m 500 /srv/t3os
sudo install -o www-data -m 400 stick/.cache/netboot/www/* /srv/t3os/
```

## How it works

The scripts of t3os run from `/cdrom/t3os`, and `early.sh` stops when `/cdrom` is not on a block
device. Ubuntu's own start script (casper, in the initrd) does what we need:

1. iPXE loads `vmlinuz` and `initrd`, with the flags from the boot menu in the ISO and these:
   - `ip=dhcp BOOTIF=<MAC>`: an address, from the network card that iPXE used.
   - `iso-url=<address of t3os.iso>`: casper downloads the ISO into memory and mounts it on `/cdrom`.
     `url=` does the same, but cloud-init reads that flag too, and downloads the ISO again.
   - `initramfs_options=size=<size>`: room for the ISO. Linux has this option since 6.18.
2. `/cdrom` is then `/dev/loop0`, with all files of the USB drive. `early.sh` accepts a loop device
   as the drive that it runs from. All real disks count as internal disks.
3. `offline.sh`, which `netboot.py` adds to the initrd, turns the network off again. Without it, the
   installer would take packages from the internet, and from a USB drive it does not.

`netboot.py` stops when the boot menu in the ISO does not have exactly the two known entries. So a
change upstream cannot turn the default entry into one that erases.

**Legacy BIOS** is not supported. It would need `undionly.kpxe` from the same iPXE release, a
`--pxe-service=x86PC,...` line, and a test. The install tests of t3os use only UEFI.

## Tests

```sh
(cd tests && python3 -m unittest test_netboot)
tests/vm-netboot.sh
```

The second one does three real installs and starts in a VM, in about 10 minutes. Run it after each
change here and after each new Ubuntu ISO.

## Keep the fork in sync

Our files are `netboot/`, `tests/test_netboot.py` and `tests/vm-netboot.sh`. We change no file of
upstream, so a rebase has no conflicts.

```sh
git remote add upstream https://github.com/pingdotgg/t3os.git   # once
git fetch upstream
git switch main && git pull --ff-only origin main
git rebase upstream/main
python3 -m unittest discover tests
git push --force-with-lease origin main
```

These parts of upstream matter here. The unit tests read the first two:

- `stick/grub.cfg`: two entries, with `t3os.auto` and `t3os.erase`.
- `stick/early.sh`: how it finds the drive behind `/cdrom`.
- `stick/build.sh`: the Ubuntu version. For a new one, run `tests/vm-netboot.sh`. It fails when
  casper changed `iso-url=` or the script that `offline.sh` replaces.
