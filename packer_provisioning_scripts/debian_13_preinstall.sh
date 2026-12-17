#!/bin/bash -ex

echo "$(date): ### Starting debian_13_preinstall.sh ###"

# parsing command line options
INSTALL_CODE_DEPLOY_AGENT=false
INSTALL_EFS_UTILS=false
USE_GRAVITON=false
while [[ $# -gt 0 ]]; do
    key="$1"
    case $key in
        --install-code-deploy-agent) INSTALL_CODE_DEPLOY_AGENT=true; shift ;;
        --install-efs-utils) INSTALL_EFS_UTILS=true; shift ;;
        --use-graviton) USE_GRAVITON=true; shift ;;
        *) echo "Unknown option: $key"; exit 1 ;;
    esac
done

if [ "$USE_GRAVITON" = true ]; then ARCH=arm64; else ARCH=amd64; fi

# wait for cloud-init to be done, then keep the apt timers from racing us for the dpkg lock
if [ ! "$IN_DOCKER" = true ]; then
    # cloud-init 25.x exits 2 for "recoverable errors"; treat that as done
    cloud-init status --wait || [ $? -eq 2 ]
    systemctl stop apt-daily.timer apt-daily-upgrade.timer
    # oneshot units report "activating" while running, so is-active would not wait
    while systemctl show -p ActiveState --value apt-daily.service apt-daily-upgrade.service | grep -qx activating; do sleep 5; done
fi

export DEBIAN_FRONTEND=noninteractive
APT="apt-get -y -o DPkg::Lock::Timeout=600 -o Dpkg::Options::=--force-confdef -o Dpkg::Options::=--force-confold"
# full-upgrade, not upgrade: a new kernel ABI is a new package, which plain `upgrade` holds back
# (the AMI would then ship the old kernel, with its CVEs, next to a newer one pulled in later).
$APT update && $APT full-upgrade

# helpful utilities. The Debian cloud AMI ships without rsyslog, cron and logrotate;
# every pattern's CloudWatch config tails /var/log/syslog and /var/log/auth.log, and
# several patterns install crontabs and logrotate configs.
# --no-install-recommends everywhere in this script: Recommends would pull in exim4 (via cron),
# openjdk and libvirt (via collectd) and bloat the AMI vulnerability-scan surface. Pattern
# appinstall scripts are unaffected and still get Recommends.
# Time sync: the AMI's systemd-timesyncd is used, pointed at the Amazon Time Sync Service.
$APT install --no-install-recommends ca-certificates curl git gnupg jq lsb-release unzip vim wget zip xfsprogs \
    rsyslog cron logrotate gettext-base python3-venv
mkdir -p /etc/systemd/timesyncd.conf.d
printf '[Time]\nNTP=169.254.169.123 fd00:ec2::123\n' > /etc/systemd/timesyncd.conf.d/50-aws.conf
if [ ! "$IN_DOCKER" = true ]; then
    systemctl enable rsyslog cron
    systemctl restart systemd-timesyncd
    timedatectl show-timesync -p ServerName || true   # log only
fi

# CloudFormation helper scripts (cfn-init, cfn-signal, ...) in a venv: Debian 13's
# python is PEP 668 "externally managed". Symlinks keep bare `cfn-signal` calls working.
python3 -m venv /opt/aws/cfn-bootstrap
/opt/aws/cfn-bootstrap/bin/pip install --no-cache-dir \
    https://s3.amazonaws.com/cloudformation-examples/aws-cfn-bootstrap-py3-latest.tar.gz
ln -sf /opt/aws/cfn-bootstrap/bin/cfn-* /usr/local/bin/

# AWS CLI v2 (replaces the AMI's Debian-packaged awscli to keep the scan surface small)
$APT purge awscli
cd /tmp
if [ "$USE_GRAVITON" = true ]; then
  curl -fsSL https://awscli.amazonaws.com/awscli-exe-linux-aarch64.zip -o awscliv2.zip
else
  curl -fsSL https://awscli.amazonaws.com/awscli-exe-linux-x86_64.zip -o awscliv2.zip
fi
unzip -q -o awscliv2.zip
./aws/install --update
rm -rf /tmp/aws /tmp/awscliv2.zip
cd -

# CloudWatch agent
curl -fsSL "https://s3.amazonaws.com/amazoncloudwatch-agent/debian/$ARCH/latest/amazon-cloudwatch-agent.deb" \
    -o /tmp/amazon-cloudwatch-agent.deb
dpkg -i -E /tmp/amazon-cloudwatch-agent.deb
rm -f /tmp/amazon-cloudwatch-agent.deb
# collectd for metrics
$APT install --no-install-recommends collectd

# SSM agent: the Debian AMI does not include it (Ubuntu ships it as a snap)
curl -fsSL "https://s3.us-east-1.amazonaws.com/amazon-ssm-us-east-1/latest/debian_$ARCH/amazon-ssm-agent.deb" \
    -o /tmp/amazon-ssm-agent.deb
dpkg -i /tmp/amazon-ssm-agent.deb
rm -f /tmp/amazon-ssm-agent.deb
if [ ! "$IN_DOCKER" = true ]; then
    systemctl enable amazon-ssm-agent
fi

# CodeDeploy agent (v2 is a native package, no Ruby needed)
if [ "$INSTALL_CODE_DEPLOY_AGENT" = true ]; then
    # Agent v2 ("latestv2") is a native package with no Ruby dependency. The v1.8 installer
    # ("latest") rejects Ruby 3.3, which is what Debian 13 ships. The installer needs gdebi.
    $APT install --no-install-recommends gdebi-core
    cd /tmp
    curl -fsSL https://aws-codedeploy-us-west-1.s3.us-west-1.amazonaws.com/latestv2/install -o install
    chmod +x ./install
    ./install auto
    rm -f ./install
    $APT purge gdebi-core
    cd -
fi

# EFS mount helper, built from source (same steps as the Ubuntu script; verified on trixie)
if [ "$INSTALL_EFS_UTILS" = true ]; then
    $APT install --no-install-recommends cmake git binutils golang-go pkg-config libssl-dev gcc libc6-dev make
    # Packer runs provisioners via `sudo -E`, which keeps HOME=/home/admin while euid is root.
    # rustup then complains "$HOME differs from euid-obtained home directory" and installs
    # root-owned files into admin's home. Build in a subshell with root's own HOME, so rustup,
    # cargo and the build all use /root (and the rest of this script keeps its environment).
    (
        export HOME=/root
        # --no-modify-path: ~/.cargo is deleted afterwards, so no '. $HOME/.cargo/env' in .profile/.bashrc
        curl --proto '=https' --tlsv1.2 -sSf https://sh.rustup.rs | sh -s -- -q -y --no-modify-path --default-toolchain stable
        export PATH="/root/.cargo/bin:$PATH"
        git clone https://github.com/aws/efs-utils /tmp/efs-utils
        cd /tmp/efs-utils
        ./build-deb.sh
    )
    ls /tmp/efs-utils/build/amazon-efs-utils*.deb >/dev/null 2>&1 || { echo "ERROR: amazon-efs-utils .deb not produced by build-deb.sh"; exit 1; }
    $APT install --no-install-recommends /tmp/efs-utils/build/amazon-efs-utils*deb
    # remove the build toolchain so it isn't baked into the AMI (scanner surface); git stays (base utility)
    rm -rf /tmp/efs-utils /root/.cargo /root/.rustup
    $APT purge golang-go cmake gcc libc6-dev make binutils pkg-config libssl-dev
fi

# RDS SSL CA for Aurora
mkdir -p /opt/aws/rds
cd /opt/aws/rds
wget -q https://www.amazontrust.com/repository/AmazonRootCA1.pem
cd -

echo "$(date): ### Finished debian_13_preinstall.sh ###"
