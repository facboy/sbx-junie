# syntax=docker/dockerfile:1
FROM scratch
COPY --chown=0:0 --chmod=0755 files/home/.local/bin/ /usr/local/share/agent-sbx/
ENV JUNIE_SKIP_UPDATE_CHECK=1
