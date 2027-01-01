#!/usr/bin/env bash
# The install test for netboot/. tests/vm-install.sh tests the rest of t3os.
#
#   tests/vm-netboot.sh
#
# Builds an ISO with throwaway keys and installs it in a VM with plain UEFI PXE: TFTP, iPXE, HTTP.
# The network is always first in the boot order of the VM, so a wrong default would install again
# and again. It starts three times:
#   1. An empty disk: installs once, without network in the installer, and then starts the disk.
#   2. The same disk, now with data: stops and erases nothing.
#   3. The same disk with --erase-once: erases and installs once.
#
#   T3OS_LAYER     a package layer, as for stick/build.sh (default: none)
#   VM_MEMORY      default 8G, the least that t3os asks for
# Needs KVM, qemu-system-x86, qemu-utils, ovmf, xorriso, curl, 10 GB of free RAM and 20 GB of
# disk. Takes about 10 minutes. It does not need sudo, and opens ports only on this computer.
# It does not test proxyDHCP or a real network card. Logs stay in stick/.cache/vm-netboot/.
set -euo pipefail
umask 077
root=$(cd "$(dirname "$0")/.." && pwd)
work=$root/stick/.cache/vm-netboot
mac=52:54:00:12:34:56
ssh_port=2224
http_port=8098
fail() { echo "vm-netboot: FAIL: $*" >&2; exit 1; }
[[ -w /dev/kvm ]] || fail "no access to /dev/kvm"
for ovmf in /usr/share/OVMF/OVMF_{CODE,VARS}_4M.fd /usr/share/edk2/x64/OVMF_{CODE,VARS}.4m.fd; do
  [[ ! -e $ovmf ]] || case $ovmf in *CODE*) code=$ovmf ;; *) vars=$ovmf ;; esac
done
[[ -n ${code:-} && -n ${vars:-} ]] || fail "install ovmf first"

rm -rf "$work"
mkdir -p "$work"
ssh-keygen -q -t ed25519 -N "" -f "$work/id"
# The journal of the installer goes to the serial port, for the message of early.sh.
env -i HOME="$work" PATH="$PATH" T3OS_HOME="$work/keys" SSH_KEYS_FILE="$work/id.pub" \
  T3OS_USER=tester T3OS_HOSTNAME=t3os-vm T3OS_INSTALL_PING=0 T3OS_TIMEZONE=UTC OUT_ISO="$work/t3os.iso" \
  T3OS_LAYER="${T3OS_LAYER:-none}" EXTRA_CMDLINE="console=tty0 console=ttyS0 systemd.journald.forward_to_console=1" \
  "$root/stick/build.sh" >"$work/build.log" 2>&1 || fail "no ISO. See $work/build.log"
echo "t3os-vm $(cut -d' ' -f1,2 "$work/keys/ssh_host_ed25519_key.pub")" >"$work/known_hosts"
box() {
  ssh -F /dev/null -p $ssh_port -i "$work/id" -o UserKnownHostsFile="$work/known_hosts" -o HostKeyAlias=t3os-vm \
    -o BatchMode=yes -o ConnectTimeout=5 -o LogLevel=ERROR tester@127.0.0.1 "$@"
}

vm='' server=''
stop() { [[ -z $vm ]] || { kill "$vm" 2>/dev/null; wait "$vm"; } || true; vm=; }
trap 'stop; [[ -z $server ]] || kill "$server" 2>/dev/null || true' EXIT
serve() { # serve <name> [<option of netboot.py serve>]...
  log=$work/$1-serve.log serial=$work/$1-serial.log
  shift
  [[ -z $server ]] || { kill "$server"; wait "$server" || true; }
  python3 -u "$root/netboot/netboot.py" serve "$work/t3os.iso" --out "$work/netboot" --bind 127.0.0.1 --port $http_port "$@" >"$log" 2>&1 &
  server=$!
  wait_for 60 "$log" '^Serving '
  # The name of this computer in the network of QEMU.
  sed -i 's/127\.0\.0\.1/192.0.2.2/' "$work/netboot/tftp/autoexec.ipxe"
}
start() {
  stop
  # Without romfile=, QEMU's own iPXE would start, and not the PXE of the firmware.
  qemu-system-x86_64 -enable-kvm -machine q35 -cpu host -smp 4 -m "${VM_MEMORY:-8G}" -display none \
    -drive if=pflash,format=raw,readonly=on,file="$code" -drive if=pflash,format=raw,file="$work/vars.fd" \
    -drive if=none,id=disk,format=qcow2,discard=unmap,file="$work/disk.qcow2" \
    -device nvme,drive=disk,serial=t3ostest,bootindex=2 \
    -netdev user,id=lan,net=192.0.2.0/24,tftp="$work/netboot/tftp",bootfile=snponly.efi,hostfwd=tcp:127.0.0.1:$ssh_port-:22 \
    -device virtio-net-pci,netdev=lan,mac=$mac,romfile=,bootindex=1 -serial file:"$serial" 2>>"$work/qemu.log" &
  vm=$!
}
wait_for() { # wait_for <seconds> <file> <pattern>
  local end=$((SECONDS + $1))
  until grep -aqE "$3" "$2" 2>/dev/null; do
    ((SECONDS < end)) || fail "no '$3' in $2"
    sleep 1
  done
}
on_disk() { # the PC starts from its disk
  local end=$((SECONDS + 240))
  until box true 2>/dev/null; do
    ((SECONDS < end)) || fail "the PC did not start from its disk"
    sleep 3
  done
}
installed() { # installed <entry>: the PC installed once, with this entry, and then started from its disk
  local menus
  wait_for 900 "$log" "menu, starts 'local'"
  on_disk
  menus=$(grep -oE "menu, starts '[a-z]+'|sent t3os.iso" "$log" | tr '\n' ';')
  [[ $menus == "menu, starts '$1';sent t3os.iso;menu, starts 'local';" ]] || fail "not one install: $menus"
  [[ $(box sudo blkid -s UUID -o value /dev/nvme0n1p1) != "${filesystem:-}" ]] || fail "this is the old system"
  filesystem=$(box sudo blkid -s UUID -o value /dev/nvme0n1p1)
  # From a USB drive, the installer has no network either.
  box sudo cat /var/log/installer/subiquity-server-debug.log >"$work/installer.log"
  grep -q 'has_network False' "$work/installer.log" || fail "cannot tell if the installer had a network"
  ! grep 'has_network True' "$work/installer.log" || fail "the installer had a network"
}

qemu-img create -q -f qcow2 "$work/disk.qcow2" 64G
cp "$vars" "$work/vars.fd"
echo "== empty disk"
serve empty
start
installed auto
box 'echo keep | sudo tee /boot/marker && sync'

echo "== disk with data"
serve data
start
wait_for 300 "$serial" 't3os: DISK-NOT-EMPTY: /dev/nvme0n1 .* Nothing was erased'
serial=$work/data-after-serial.log
start # the PC got the ISO, so now its menu starts the disk
on_disk
box cat /boot/marker || fail "the data is gone"

echo "== erase once"
box sync
serve erase --erase-once $mac
start
installed erase
box 'test ! -e /boot/marker' || fail "the old data is still there"
echo "vm-netboot: PASS"
