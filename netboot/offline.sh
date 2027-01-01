#!/bin/sh
# Runs in the initramfs, in place of Ubuntu's scripts/casper-bottom/58server_network.
#
# The ISO is in memory now, so the PC needs no network until the first boot. Ubuntu's script
# would hand the address over to the installer. The installer then takes packages from the
# internet, and no longer only from the ISO. autoinstall.yaml says that the install is offline,
# and from a USB drive it is. So forget the address, and the install is the same.
case ${1:-} in prereqs) exit 0 ;; esac
rm -f /run/netplan/*.yaml /run/net-*.conf /run/net6-*.conf
for device in /sys/class/net/*; do
  device=${device##*/}
  [ "$device" != lo ] || continue
  ip addr flush dev "$device"
  ip link set dev "$device" down
done
exit 0
