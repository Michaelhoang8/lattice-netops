# The whole lab in one container. Routers are network namespaces inside it, so it needs --privileged:
#   docker build -t lattice . && docker run --rm --privileged -p 8080:8080 lattice
FROM ubuntu:24.04
RUN apt-get update && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
      frr frr-pythontools iproute2 nftables iputils-ping python3 python3-venv \
 && apt-get upgrade -y && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY pyproject.toml README.md ./
COPY src ./src
RUN python3 -m venv /opt/venv && /opt/venv/bin/pip install --no-cache-dir . && rm -rf /root/.cache
COPY intent ./intent
COPY changes ./changes
ENV PATH=/opt/venv/bin:$PATH HOST=0.0.0.0 PORT=8080 LATTICE_STATE=/var/lib/lattice
EXPOSE 8080
HEALTHCHECK --interval=10s --timeout=3s --start-period=60s CMD python3 -c "import urllib.request;urllib.request.urlopen('http://127.0.0.1:8080/healthz')"
CMD ["lattice", "serve"]
