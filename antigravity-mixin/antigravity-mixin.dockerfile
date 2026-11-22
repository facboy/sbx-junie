# syntax=docker/dockerfile:1
FROM scratch
COPY --chown=0:0 --chmod=0755 files/home/.local/bin/ /usr/local/share/junie-sbx/
ENV AGY_CLI_DISABLE_AUTO_UPDATE=1 \
    BROWSER=xdg-open
