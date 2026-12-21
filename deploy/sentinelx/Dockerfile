FROM python:3.12-slim@sha256:d348349087e79cfc52b4a3eda389c62ff9cee8f71f01cafb9e0f4e3e7eb70c14 AS packages
WORKDIR /build
COPY fetch.py requirements.txt ./
RUN python -I fetch.py \
    && pip wheel --no-deps --wheel-dir /wheels ./core.tar.gz ./protocol.tar.gz -r requirements.txt

FROM python:3.12-slim@sha256:d348349087e79cfc52b4a3eda389c62ff9cee8f71f01cafb9e0f4e3e7eb70c14
ENV HOME=/var/lib/sentinelx PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
RUN --mount=type=bind,from=packages,source=/wheels,target=/wheels \
    pip install --no-cache-dir --no-index --no-deps /wheels/*.whl && pip check
WORKDIR /opt/chronicle
COPY --from=packages /build/enroll.py /build/LICENSE ./
COPY check_policy.py agent.py ./
COPY --chown=0:0 --chmod=0444 config.yaml /etc/sentinelx/config.yaml
RUN chmod 0755 /etc/sentinelx /opt/chronicle && chmod 0444 /opt/chronicle/* && install -d -o 10001 -g 10001 -m 0700 /var/lib/sentinelx
RUN python -IB - <<'PY'
from pathlib import Path
import yaml
p=Path("/etc/sentinelx")
for name,keys in [("read",["query"]),("plan",["query","preview","apply","status"]),("deliver",["query","preview","apply","status","garmin"])]:
    doc=yaml.safe_load((p/"config.yaml").read_text())
    endpoint=doc["local_apis"]["chronicle"]
    endpoint["actions"]={k:endpoint["actions"][k] for k in keys}
    path=p/(name+".yaml")
    path.write_text(yaml.safe_dump(doc,sort_keys=False))
    path.chmod(0o444)
PY
ENV CHRONICLE_SENTINEL_PROFILE=read
LABEL org.chronicle.sentinel="1"
USER 10001:10001
RUN for mode in read plan deliver; do CHRONICLE_SENTINEL_PROFILE="$mode" python -IB check_policy.py || exit 1; done
ENTRYPOINT ["python","-IB","/opt/chronicle/agent.py"]
CMD ["serve"]
