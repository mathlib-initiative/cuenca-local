FROM debian:13-slim
ENV container=docker
RUN apt-get update && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
    systemd-sysv dbus openssh-server python3 ca-certificates curl git iproute2 btrfs-progs \
    && rm -f /etc/ssh/ssh_host_* /var/lib/dbus/machine-id \
    && truncate -s 0 /etc/machine-id \
    && ln -s /etc/machine-id /var/lib/dbus/machine-id \
    && printf 'PasswordAuthentication no\nPermitRootLogin prohibit-password\nHostKey /etc/ssh/ssh_host_ed25519_key\n' >/etc/ssh/sshd_config.d/local.conf \
    && systemctl enable ssh.service \
    && systemctl mask systemd-remount-fs.service systemd-modules-load.service systemd-sysctl.service \
        systemd-udevd.service systemd-udev-trigger.service apt-daily.timer apt-daily-upgrade.timer getty@tty1.service \
    && mkdir -p /config /state /deployment /home/cuenca \
    && rm -rf /var/lib/apt/lists/*
STOPSIGNAL SIGRTMIN+3
CMD ["/sbin/init"]
