#!/bin/bash -ex
#
# AMI hardening (Debian 13). Unlike the Ubuntu script this fails loudly (-e).
#

echo "$(date): ### Starting debian_13_postinstall.sh ###"

export DEBIAN_FRONTEND=noninteractive
APT="apt-get -y -o DPkg::Lock::Timeout=600 -o Dpkg::Options::=--force-confdef -o Dpkg::Options::=--force-confold"

# Source /etc/profile.d in interactive non-login shells too
cat <<'EOF' >> /etc/bash.bashrc

if [ -d /etc/profile.d ]; then
  for i in /etc/profile.d/*.sh; do
    if [ -r $i ]; then
      . $i
    fi
  done
  unset i
fi
EOF

# https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/building-shared-amis.html
$APT install --no-install-recommends ssh
passwd -l root
# AWS Marketplace security checklist: no password logins. Debian's sshd_config already
# says so; a drop-in makes it explicit and survives package config updates.
# Named 01- so it sorts before any cloud-init drop-in (sshd uses the first value it sees).
mkdir -p /etc/ssh/sshd_config.d /run/sshd
printf 'PasswordAuthentication no\nKbdInteractiveAuthentication no\nPermitRootLogin prohibit-password\n' \
    > /etc/ssh/sshd_config.d/01-oe-hardening.conf
# validate before the host keys are removed (sshd -t needs a host key); fail the build on a bad config
sshd -t
shred -u /etc/ssh/*_key /etc/ssh/*_key.pub

# Don't bake the build instance's SSM identity into the AMI
if [ ! "$IN_DOCKER" = true ]; then
    systemctl stop amazon-ssm-agent || true
fi
rm -rf /var/lib/amazon/ssm/i-* /var/lib/amazon/ssm/ipc

# Purge qemu. The Debian 13 EC2 image carries qemu-utils only because cloud-image-utils
# depends on it (cloud-localds, mount-image-callback: workstation tools for building seed and
# disk images), pulled in by the cloud-utils metapackage that cloud-initramfs-growroot depends
# on. Nothing on a pattern instance uses qemu, and it is a large source of scanner findings.
# Root partition growth still happens at first boot: cloud-init's growpart module uses growpart
# from cloud-guest-utils, which stays. The removal runs before the autoremove below, which then
# drops the dependencies only these packages needed (genisoimage, ...).
# Only packages that are installed are named, so this is a no-op on an image without them.
mapfile -t PURGE_PKGS < <(dpkg-query -W -f='${db:Status-Abbrev} ${Package}\n' \
        'qemu*' cloud-image-utils cloud-utils cloud-initramfs-growroot 2>/dev/null \
    | awk '$1 ~ /^.i$/ {print $2}')
if [ "${#PURGE_PKGS[@]}" -gt 0 ]; then
    # refuse to proceed if apt would also take out cloud-init or growpart
    if $APT --simulate purge "${PURGE_PKGS[@]}" | grep -E '^Remv (cloud-init|cloud-guest-utils) '; then
        echo "ERROR: purging qemu would remove cloud-init or cloud-guest-utils"; exit 1
    fi
    $APT purge "${PURGE_PKGS[@]}"
fi
if dpkg-query -W -f='${db:Status-Abbrev} ${Package}\n' 'qemu*' 2>/dev/null | grep -q '^.i'; then
    echo "ERROR: a qemu package is still installed"; exit 1
fi

# apt cleanup. Keep the package lists (Ubuntu script ended with `apt-get update` too):
# Consul's first-boot ansible runs `apt: state=latest`.
# Purge superseded kernel images. autoremove always keeps the running (build-time) kernel,
# which would leave an outdated linux-image-* in the AMI for the vulnerability scanner.
# Kernels are compared with sort -V (6.12.96 < 6.12.122; plain sort gets that wrong).
# No-op unless the cloud kernel metapackage is installed and at least two of its images are.
# linux-check-removal skips its "remove the running kernel?" prompt when
# DEBIAN_FRONTEND=noninteractive, which is exported above.
KARCH=$(dpkg --print-architecture)
if dpkg-query -W -f='${db:Status-Abbrev}\n' "linux-image-cloud-$KARCH" 2>/dev/null | grep -q '^ii'; then
    KERNELS=$(dpkg-query -W -f='${db:Status-Abbrev} ${Package}\n' "linux-image-[0-9]*-cloud-$KARCH" 2>/dev/null \
        | awk '$1=="ii"{print $2}' | sort -V)
    NEWEST_KERNEL=$(echo "$KERNELS" | tail -1)
    for pkg in $KERNELS; do
        [ "$pkg" = "$NEWEST_KERNEL" ] || $APT purge "$pkg"
    done
fi
$APT autoremove
$APT clean
$APT update

# don't bake the build instance's logs into the AMI
if [ ! "$IN_DOCKER" = true ]; then
    journalctl --rotate
    journalctl --vacuum-time=1s
fi
rm -f /var/log/cloud-init*.log
# the build host's syslog/auth.log (rsyslog is new on Debian: it records Packer's own sshd
# session). Stop rsyslog so nothing refills them, then truncate every file it writes to
# (truncate, not delete: rsyslog and logrotate expect them) and drop rotated copies.
if [ ! "$IN_DOCKER" = true ]; then
    systemctl stop rsyslog syslog.socket
fi
find /var/log -type f \( -name '*.gz' -o -name '*.[0-9]' \) -delete
for f in /var/log/syslog /var/log/auth.log /var/log/messages $(grep -rhoE '/var/log/[A-Za-z0-9._/-]+' /etc/rsyslog.conf /etc/rsyslog.d 2>/dev/null); do
    if [ -f "$f" ]; then truncate -s 0 "$f"; fi
done
# build caches: Packer runs provisioners with `sudo -E`, so HOME may be /home/admin
rm -rf /root/.cache /home/*/.cache

# https://aws.amazon.com/articles/how-to-share-and-use-public-amis-in-a-secure-manner/
# must be the last step that relies on SSH: Packer cannot reconnect after this
find / -xdev -name authorized_keys -delete

# each instance must generate its own machine-id
truncate -s 0 /etc/machine-id   # empty, not removed: rm would trigger systemd first-boot presets
# and set its own hostname: with /etc/hostname empty, cloud-init's set_hostname writes the
# instance's name at first boot (otherwise the build host's ip-172-31-... name is used until then)
truncate -s 0 /etc/hostname

echo "$(date): ### Finished debian_13_postinstall.sh ###"
