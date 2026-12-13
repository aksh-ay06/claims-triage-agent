# Claims exception triage: the HTTP API with synthetic claims and Project 1's policy index built in.
#   docker build -t claims-triage .
#   docker run --rm -p 127.0.0.1:8000:8000 -e ANTHROPIC_API_KEY claims-triage
# then open http://localhost:8000/docs. Reading claims and the approvals queue is free; POST /triage
# (and a reject with a rerun) calls Claude and needs credentials and "confirm_paid": true.
FROM python:3.12-slim

COPY --from=ghcr.io/astral-sh/uv:latest /uv /bin/uv
ENV UV_SYSTEM_PYTHON=1 \
    UV_NO_CACHE=1 \
    HF_HOME=/opt/hf \
    PYTHONUNBUFFERED=1

# Project 1 (coverage-policy-assistant) is the policy tool. uv.lock points at it as ../coverage-policy-assistant,
# so it goes beside /app. Pinned to a commit; pass --build-arg COVERAGE_REF=<sha> to change it.
ARG COVERAGE_REF=c1f87e0af226f96c9a8dcb04d41638cdb31ad478
RUN python -c "import io, sys, tarfile, urllib.request; \
url = 'https://codeload.github.com/aksh-ay06/coverage-policy-assistant/tar.gz/' + sys.argv[1]; \
tarfile.open(fileobj=io.BytesIO(urllib.request.urlopen(url).read())).extractall('/tmp/p1', filter='data')" "$COVERAGE_REF" \
 && mv /tmp/p1/* /coverage-policy-assistant && rm -rf /tmp/p1

# Dependencies from the lock file, with CPU-only PyTorch: the locked Linux build pulls the CUDA
# libraries (several GB) that a CPU container never uses.
WORKDIR /app
COPY pyproject.toml uv.lock README.md ./
RUN uv export --frozen --no-hashes --no-dev --extra llm --extra api --extra policy --no-emit-project \
        | grep -v -E '^(nvidia-|cuda-|triton)' > /tmp/requirements.txt \
 && TORCH=$(grep -E '^torch==' /tmp/requirements.txt | cut -d';' -f1) \
 && uv pip install --index-url https://download.pytorch.org/whl/cpu "$TORCH" \
 && cd /app && uv pip install -r /tmp/requirements.txt

# Project 1's corpus at build time: download the NCDs from the CMS Coverage API, chunk them and embed
# every chunk, so the first triage doesn't wait. The NCDs are whatever CMS serves on the day of the
# build, so they can differ from the corpus the evals were run on.
RUN cd /coverage-policy-assistant && coverage ingest && coverage chunk \
 && python -c "from coverage_assistant.chunking import read_chunks; from coverage_assistant.cli import CHUNKS; from coverage_assistant.retrieval import build_retriever; build_retriever('hybrid', read_chunks(CHUNKS), cache_dir=CHUNKS.parent)"

# Editable install so the package finds prompts/ under /app. Synthetic claims from the training seed.
COPY src ./src
COPY prompts ./prompts
RUN uv pip install --no-deps -e . && triage data generate --seed 7

RUN useradd --create-home app && mkdir -p logs && chown -R app:app /app /coverage-policy-assistant /opt/hf
USER app
EXPOSE 8000
HEALTHCHECK CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/health')" || exit 1
CMD ["uvicorn", "claims_triage.api:app", "--host", "0.0.0.0", "--port", "8000"]
