# A headless GNOME Shell for the live tests: see scripts/gnome/run.sh
ARG BASE=ubuntu:24.04
FROM ${BASE}
ENV DEBIAN_FRONTEND=noninteractive
# a closer mirror, e.g. --build-arg MIRROR=http://kz.archive.ubuntu.com/ubuntu
ARG MIRROR=
RUN if [ -n "$MIRROR" ]; then sed -i "s#http://archive.ubuntu.com/ubuntu#$MIRROR#" /etc/apt/sources.list.d/ubuntu.sources; fi
RUN apt-get update && apt-get install -y --no-install-recommends \
      gnome-shell mutter dbus dbus-daemon dbus-user-session \
      pipewire pipewire-bin wireplumber gstreamer1.0-pipewire gstreamer1.0-plugins-base gstreamer1.0-tools \
      python3 python3-venv python3-gi python3-gi-cairo python3-pyatspi gir1.2-gst-plugins-base-1.0 \
      gir1.2-gtk-3.0 gir1.2-gtk-4.0 gir1.2-atspi-2.0 at-spi2-core \
      gsettings-desktop-schemas adwaita-icon-theme fonts-dejavu-core libgl1-mesa-dri libegl1 \
      wl-clipboard gnome-text-editor libglib2.0-bin xkb-data xwayland tesseract-ocr procps \
 && rm -rf /var/lib/apt/lists/*
RUN (id 1000 || useradd -m -u 1000 tester) && mkdir -p /home/tester /run/user/1000 && chown 1000 /home/tester /run/user/1000 && chmod 700 /run/user/1000
RUN python3 -m venv --system-site-packages /venv && /venv/bin/pip install --no-cache-dir "mcp>=1.9,<2" "mss>=9,<11" "pillow>=9" pytest pytest-timeout
USER 1000
ENV HOME=/home/tester XDG_RUNTIME_DIR=/run/user/1000
WORKDIR /src
