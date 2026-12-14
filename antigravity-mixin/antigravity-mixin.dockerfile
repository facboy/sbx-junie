# syntax=docker/dockerfile:1
FROM scratch
ENV AGY_CLI_DISABLE_AUTO_UPDATE=1 \
    BROWSER=xdg-open
