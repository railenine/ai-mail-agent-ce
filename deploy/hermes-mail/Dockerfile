# syntax=docker/dockerfile:1.19
# Flatten the official linux/amd64 release. Keep its tested Python interpreter,
# provider deps, native model picker, PM store and CLI. Browser/media tooling
# and unrelated desktop/channel frontends are unused in this mail profile.
FROM nousresearch/hermes-agent@sha256:1baa7699ef3578af3292b740558f413459adb486b546192367da782877e7d547 AS official
FROM scratch
COPY --from=official --exclude=opt/hermes/tools/chromium-* --exclude=opt/hermes/tools/ffmpeg-* --exclude=opt/hermes/tools/node-*/include --exclude=opt/hermes/plugins/platforms/photon/sidecar/node_modules --exclude=opt/hermes/apps --exclude=opt/hermes/uv-cache --exclude=opt/hermes/contributors --exclude=usr/share/man / /
ENV PATH=/opt/hermes/bin:/opt/hermes/.venv/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin \
    HERMES_HOME=/opt/data HOME=/home/hermes HERMES_RUNTIME_DIR=/opt/hermes/tools \
    HERMES_PYTHON=/opt/hermes/.venv/bin/python HERMES_WRITE_SAFE_ROOT=/opt/data \
    PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PYTHONPYCACHEPREFIX=/tmp/pycache
WORKDIR /workspace
USER 10000:10000
ENTRYPOINT ["/opt/hermes/bin/hermes"]
CMD ["gateway", "run"]
