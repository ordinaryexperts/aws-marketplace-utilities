#!/bin/bash -ex
#
# AMI hardening (Debian 13). Unlike the Ubuntu script this fails loudly (-e).
#

echo "$(date): ### Starting debian_13_postinstall.sh ###"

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
apt-get -y install ssh
passwd -l root
shred -u /etc/ssh/*_key /etc/ssh/*_key.pub
# AWS Marketplace security checklist: no password logins. Debian's sshd_config already
# says so; a drop-in makes it explicit and survives package config updates.
mkdir -p /etc/ssh/sshd_config.d
printf 'PasswordAuthentication no\nKbdInteractiveAuthentication no\nPermitRootLogin prohibit-password\n' \
    > /etc/ssh/sshd_config.d/50-oe-hardening.conf

# Don't bake the build instance's SSM identity into the AMI
if [ ! "$IN_DOCKER" = true ]; then
    systemctl stop amazon-ssm-agent || true
fi
rm -rf /var/lib/amazon/ssm/i-* /var/lib/amazon/ssm/ipc

# apt cleanup. Keep the package lists (Ubuntu script ended with `apt-get update` too):
# Consul's first-boot ansible runs `apt: state=latest`.
apt-get -y autoremove
apt-get -y clean
apt-get -y update

# https://aws.amazon.com/articles/how-to-share-and-use-public-amis-in-a-secure-manner/
find / -xdev -name authorized_keys -delete

# each instance must generate its own machine-id
truncate -s 0 /etc/machine-id   # empty, not removed: rm would trigger systemd first-boot presets

echo "$(date): ### Finished debian_13_postinstall.sh ###"
