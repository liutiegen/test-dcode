# Peer-comm multi-agent system image. Two runtimes on purpose:
#   /opt/venv312 — subagent server (`langgraph dev`, coder+researcher graphs)
#   /opt/venv314 — dcode main agent (deepagents-code requires python >=3.14)
# The main agent runs on the run node via this image copied to the host
# (scripts/stage3e_main.sh), because the node OS only ships python 3.12.
#
# Base: CUDA runtime ubuntu24.04 pre-mirrored into ACR by artifact subscription
# (nvcr.io/nvidia/cuda -> test-llm-compressor/repo-dcode, stage2a). The workload
# needs no GPU (remote model API); this base is used because it is the tag the
# account's subscription rules can actually mirror (deviations D6).
FROM test-acr-business-registry-vpc.cn-shanghai.cr.aliyuncs.com/test-llm-compressor/repo-dcode:12.8.1-cudnn-runtime-ubuntu24.04

ENV DEBIAN_FRONTEND=noninteractive \
    PYTHONUNBUFFERED=1 \
    PIP_INDEX_URL=https://mirrors.aliyun.com/pypi/simple/

RUN sed -i 's|http://archive.ubuntu.com|http://mirrors.aliyun.com|g; s|http://security.ubuntu.com|http://mirrors.aliyun.com|g; s|http://ports.ubuntu.com|http://mirrors.aliyun.com|g' /etc/apt/sources.list.d/*.sources 2>/dev/null || true \
    && apt-get update && apt-get install -y --no-install-recommends \
       python3 python3-venv git curl ca-certificates jq tar \
    && rm -rf /var/lib/apt/lists/*

# Standalone CPython 3.14.9 (same interpreter build as the local main-agent
# runtime), staged in the project's OSS bucket; fetched over the internal
# endpoint with a presigned URL injected by the build script (the bucket
# blocks public ACLs). Relocatable: venv symlinks resolve anywhere mounted.
ARG PY314_URL
RUN curl -fsSL -o /tmp/py314.tar.gz "$PY314_URL" \
    && mkdir -p /opt/py314 \
    && tar xzf /tmp/py314.tar.gz -C /opt/py314 --strip-components=1 \
    && rm /tmp/py314.tar.gz \
    && /opt/py314/bin/python3.14 -m venv /opt/venv314 \
    && python3 -m venv /opt/venv312 \
    && /opt/venv314/bin/python -V && /opt/venv312/bin/python -V

# langgraph-api-core-bin (in-mem dev core) is missing from the tsinghua mirror;
# aliyun carries it. Primary index: aliyun, fallback: tsinghua.
# The venv314 pins mirror the locally validated stack exactly: langchain 1.6 /
# quickjs 0.4.1 break deepagents-code 0.2.19's CostAwareCodeInterpreterMiddleware
# (`deferred` kwarg), so the main-agent stack is frozen to the tested versions.
RUN /opt/venv312/bin/python -m pip install --no-cache-dir \
      --index-url https://mirrors.aliyun.com/pypi/simple/ \
      --extra-index-url https://pypi.tuna.tsinghua.edu.cn/simple/ \
      "langgraph-cli[inmem]>=0.5.0" "langgraph-api[inmem]>=0.20.1" \
      "langfuse>=3.0.0" "hatchling" \
    && /opt/venv314/bin/python -m pip install --no-cache-dir \
      --index-url https://mirrors.aliyun.com/pypi/simple/ \
      --extra-index-url https://pypi.tuna.tsinghua.edu.cn/simple/ \
      "deepagents-code==0.2.19" "langfuse>=3.0.0" "hatchling" \
    && /opt/venv314/bin/python -m pip install --no-cache-dir \
      --index-url https://mirrors.aliyun.com/pypi/simple/ \
      --extra-index-url https://pypi.tuna.tsinghua.edu.cn/simple/ \
      "langchain==1.5.2" "langchain-core==1.9.2" "langgraph==1.2.25" \
      "langchain-quickjs==0.4.0" "langgraph-sdk==0.4.14" \
      "langgraph-checkpoint-sqlite==3.1.3"

# Whole repo is the build context (GitHub tarball = exactly the tree the
# specified ACR-build path would clone). Build the project wheel from source
# and install it into BOTH venvs (subagent graphs + provenance tooling).
COPY . /app/src
RUN cd /app/src \
    && /opt/venv312/bin/python -m hatchling build -t wheel -d /app \
    && /opt/venv312/bin/python -m pip install --no-cache-dir \
       --index-url https://mirrors.aliyun.com/pypi/simple/ \
       --extra-index-url https://pypi.tuna.tsinghua.edu.cn/simple/ \
       /app/deepagents_peer_comm-0.1.0-py3-none-any.whl \
    && /opt/venv314/bin/python -m pip install --no-cache-dir \
       --index-url https://mirrors.aliyun.com/pypi/simple/ \
       --extra-index-url https://pypi.tuna.tsinghua.edu.cn/simple/ \
       /app/deepagents_peer_comm-0.1.0-py3-none-any.whl \
    && /opt/venv312/bin/python -m pip install --no-cache-dir \
      --index-url https://mirrors.aliyun.com/pypi/simple/ \
      --extra-index-url https://pypi.tuna.tsinghua.edu.cn/simple/ \
      "deepagents==0.7.46" "langchain==1.5.2" "langchain-core==1.9.2" \
      "langgraph==1.2.25" "langchain-quickjs==0.4.0" "langgraph-sdk==0.4.14" \
      "langgraph-checkpoint-sqlite==3.1.3" "langgraph-cli==0.5.0" \
      "langgraph-api==0.19.3" "langgraph-api-core-bin==0.19.3" \
    && OPENAI_API_KEY=build-check /opt/venv312/bin/python -c "import deepagents_peer_comm.agents, langfuse; print('server imports ok')" \
    && /opt/venv314/bin/python -c "import deepagents_code, deepagents_peer_comm; print('main imports ok')" \
    && rm -rf /app/src

WORKDIR /app
COPY deploy/langgraph.json ./langgraph.json
COPY benchmark ./benchmark

# Secrets (OPENAI_API_KEY, TAVILY_API_KEY, LANGFUSE_*) come from the k8s Secret.
ENV TRAJECTORY_DIR=/data/out/trajectories \
    PEER_WORKSPACE_ROOT=/data/workspaces \
    MODEL_NAME=qwen4-max \
    OPENAI_BASE_URL=https://llm-dnrau7jbwsz0h5hg.cn-beijing.maas.aliyuncs.com/compatible-mode/v1 \
    PATH="/opt/venv312/bin:/opt/venv314/bin:${PATH}"

EXPOSE 2024
CMD ["langgraph", "dev", "--host", "0.0.0.0", "--port", "2024", "--no-browser"]