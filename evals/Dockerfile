# Where eval agents run: no login but the model's, no other repos, and not the finished solution.
FROM node:24-slim
RUN apt-get update -q && apt-get install -qy git python3 python3-venv jq perl curl ca-certificates procps util-linux ripgrep make \
    && rm -rf /var/lib/apt/lists/* \
    && curl -LsSf https://astral.sh/uv/install.sh | env UV_INSTALL_DIR=/usr/local/bin INSTALLER_NO_MODIFY_PATH=1 sh
# The agent CLI(s) to measure, e.g. --build-arg AGENT="bun @oh-my-pi/pi-coding-agent"
ARG AGENT
RUN npm install -g --allow-scripts=bun $AGENT || npm install -g $AGENT
