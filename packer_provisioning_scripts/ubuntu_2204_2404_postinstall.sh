#!/bin/bash
#
# AMI hardening
#

echo "$(date): ### Starting ubuntu_2204_2404_postinstall.sh ###"

# TODO failtoban

# Update the AMI tools before using them
# https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/building-shared-amis.html#public-amis-update-ami-tools
# More details
# https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/set-up-ami-tools.html
# http://www.dowdandassociates.com/blog/content/howto-install-aws-cli-amazon-elastic-compute-cloud-ec2-ami-tools/
mkdir -p /tmp/aws
mkdir -p /opt/aws
curl https://s3.amazonaws.com/ec2-downloads/ec2-ami-tools.zip -o /tmp/aws/ec2-ami-tools.zip
unzip -d /tmp/aws /tmp/aws/ec2-ami-tools.zip
mv /tmp/aws/ec2-ami-tools-* /opt/aws/ec2-ami-tools
rm -f /tmp/aws/ec2-ami-tools.zip
cat <<'EOF' > /etc/profile.d/ec2-ami-tools.sh
export EC2_AMITOOL_HOME=/opt/aws/ec2-ami-tools
export PATH=$PATH:$EC2_AMITOOL_HOME/bin
EOF
cat <<'EOF' >> /etc/bash.bashrc

# https://askubuntu.com/a/1139138
if [ -d /etc/profile.d ]; then
  for i in /etc/profile.d/*.sh; do
    if [ -r $i ]; then
      . $i
    fi
  done
  unset i
fi
EOF

# Disable password-based remote logins for root
# https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/building-shared-amis.html#public-amis-disable-password-logins-for-root
# install ssh...
apt-get -y install ssh
# Default in Ubuntu already is PermitRootLogin prohibit-password...

# Disable local root access
# https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/building-shared-amis.html#restrict-root-access
passwd -l root

# Remove SSH host key pairs
# https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/building-shared-amis.html#remove-ssh-host-key-pairs
shred -u /etc/ssh/*_key /etc/ssh/*_key.pub

# Install public key credentials
# https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/building-shared-amis.html#public-amis-install-credentials
# Default in Ubuntu already does this...

# Disabling sshd DNS checks (optional)
# https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/building-shared-amis.html#public-amis-disable-ssh-dns-lookups
# Default in Ubuntu already is UseDNS no

# AWS Marketplace Security Checklist
# https://docs.aws.amazon.com/marketplace/latest/userguide/product-and-ami-policies.html#security
sed -i 's/#PasswordAuthentication yes/PasswordAuthentication no/' /etc/ssh/sshd_config

# Purge superseded kernels. The preinstall's full-upgrade installs the kernel ABI the linux-aws
# metapackage now points at, but the build instance is still running the source AMI's kernel,
# and autoremove always keeps the running kernel. Without this the AMI would ship the old
# linux-image/linux-modules/linux-headers packages and their CVEs.
# Every installed linux-* package named for an ABI version other than the one kept is purged:
# linux-{image,image-unsigned,modules,modules-extra,headers,tools,cloud-tools}-<ver>-aws and
# linux-aws[-<series>]-{headers,tools}-<ver>. The metapackages carry no version in their names,
# so they always stay.
# The kept version is the newest installed image, by sort -V (6.8.0-1016 < 6.8.0-1100; plain
# sort gets that wrong), and must be the one linux-image-aws depends on.
# No-op unless linux-image-aws is installed (containers and non-AWS kernels are left alone).
# The image prerm's linux-check-removal skips its "removing the running kernel?" debconf prompt
# when DEBIAN_FRONTEND=noninteractive. The kernel postrm hooks rerun update-grub and update the
# /boot/vmlinuz{,.old} symlinks, so GRUB is left with only the kept kernel.
export DEBIAN_FRONTEND=noninteractive
if dpkg-query -W -f='${db:Status-Abbrev}\n' linux-image-aws 2>/dev/null | grep -q '^ii'; then
    KERNEL_RE='^linux-.*-([0-9]+\.[0-9]+\.[0-9]+-[0-9]+)(-aws)?$'
    KERNEL_PKGS=$(dpkg-query -W -f='${db:Status-Abbrev} ${Package}\n' 'linux-*' 2>/dev/null \
        | awk '$1 ~ /^(ii|rc)$/ {print $2}' | grep -E "$KERNEL_RE")
    KEEP_KERNEL=$(dpkg-query -W -f='${db:Status-Abbrev} ${Package}\n' 'linux-image-[0-9]*-aws' 2>/dev/null \
        | awk '$1=="ii" {print $2}' | sed -E 's/^linux-image-(.*)-aws$/\1/' | sort -V | tail -1)
    META_KERNEL=$(dpkg-query -W -f='${Depends}\n' linux-image-aws \
        | grep -oE 'linux-image-[0-9][^ ,]*-aws' | sed -E 's/^linux-image-(.*)-aws$/\1/' | head -1)
    if [ -z "$KEEP_KERNEL" ] || [ "$KEEP_KERNEL" != "$META_KERNEL" ]; then
        echo "ERROR: newest installed kernel '$KEEP_KERNEL' is not the one linux-image-aws depends on ('$META_KERNEL')"
        exit 1
    fi
    mapfile -t OLD_KERNEL_PKGS < <(echo "$KERNEL_PKGS" | sed -E "s/$KERNEL_RE/\1 &/" \
        | awk -v keep="$KEEP_KERNEL" 'NF == 2 && $1 != keep {print $2}')
    echo "Keeping kernel $KEEP_KERNEL; superseded kernel packages: ${OLD_KERNEL_PKGS[*]:-none}"
    if [ "${#OLD_KERNEL_PKGS[@]}" -gt 0 ]; then
        apt-get -y -o DPkg::Lock::Timeout=600 purge "${OLD_KERNEL_PKGS[@]}" \
            || { echo "ERROR: purging superseded kernel packages failed"; exit 1; }
    fi
fi

# apt cleanup
apt-get -y autoremove
apt-get -y update

# https://aws.amazon.com/articles/how-to-share-and-use-public-amis-in-a-secure-manner/
find / -name "authorized_keys" -exec rm -f {} \;

echo "$(date): ### Finished ubuntu_2204_2404_postinstall.sh ###"
