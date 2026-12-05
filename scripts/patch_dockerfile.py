"""Patch a PLE task environment Dockerfile to reduce docker build disk peak.

Transforms (build-process only; final image content equivalent):
1. Add ENV PIP_NO_CACHE_DIR=1 UV_NO_CACHE=1 to the base stage so pip/uv do
   not retain wheel caches inside layers.
2. Replace COPY --from=svc_install_<svc> fan-in lines with sequential
   `uv sync` installs of each svc venv inside the builder stage, removing
   the duplicate stage layers + fan-in copy duplication. The svc stages
   become unreferenced and BuildKit skips them.
"""
import re
import sys

path = sys.argv[1]
lines = open(path).read().splitlines()

out = []
svcs = []
fanin_re = re.compile(r"^COPY --from=svc_install_(\S+)\s+(\S+)\s+(\S+)\s*$")
for ln in lines:
    m = fanin_re.match(ln.strip())
    if m:
        svc, src, dst = m.groups()
        svcs.append((svc, src, dst))
        continue  # drop fan-in copy
    out.append(ln)
    if ln.startswith("FROM python:") and "AS base" in ln:
        out.append("ENV PIP_NO_CACHE_DIR=1 UV_NO_CACHE=1")

if svcs:
    installs = []
    for svc, src, dst in svcs:
        # src like /app/tools/mcp_servers/mail/.venv/ -> server dir
        server_dir = src.rstrip("/").rsplit("/.venv", 1)[0]
        installs.append(
            "RUN --mount=type=secret,id=github_token,required=false "
            "export UV_GITHUB_TOKEN=$(cat /run/secrets/github_token 2>/dev/null) && "
            'if [ -n "$UV_GITHUB_TOKEN" ]; then git config --global '
            'url."https://x-access-token:${UV_GITHUB_TOKEN}@github.com/".insteadOf "https://github.com/"; fi '
            f"&& ( cd {server_dir} && uv sync --frozen --all-extras ) && rm -f ~/.gitconfig"
        )
    # insert after the start.sh chmod anchor (tools tree already copied)
    anchor = "RUN chmod +x /app/tools/start.sh"
    idx = next((i for i, ln in enumerate(out) if ln.strip() == anchor), None)
    if idx is None:
        idx = next(i for i, ln in enumerate(out) if ln.strip().startswith("COPY tools/ /app/tools/"))
    out[idx + 1:idx + 1] = ["", "# Sequential svc venv installs (disk-peak patch)"] + installs

open(path, "w").write("\n".join(out) + "\n")
print(f"patched {path}: {len(svcs)} svc installs inlined")
