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
$APT autoremove
$APT clean
$APT update

# don't bake the build instance's logs into the AMI
if [ ! "$IN_DOCKER" = true ]; then
    journalctl --rotate
    journalctl --vacuum-time=1s
fi
rm -f /var/log/cloud-init*.log

# https://aws.amazon.com/articles/how-to-share-and-use-public-amis-in-a-secure-manner/
# must be the last step that relies on SSH: Packer cannot reconnect after this
find / -xdev -name authorized_keys -delete

# each instance must generate its own machine-id
truncate -s 0 /etc/machine-id   # empty, not removed: rm would trigger systemd first-boot presets

echo "$(date): ### Finished debian_13_postinstall.sh ###"
