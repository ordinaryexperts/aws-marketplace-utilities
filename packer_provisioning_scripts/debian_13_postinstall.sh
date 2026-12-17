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
