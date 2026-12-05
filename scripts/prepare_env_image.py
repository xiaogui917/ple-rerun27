"""Build a PLE task env image within the 29G sandbox disk limit.

Strategy: build each stage the final stage copies from, export the copied
paths as a compressed tar, prune stage layers, assemble a rootfs (final
stage's base fs + exported paths), docker-import it, then apply the final
stage's non-COPY-from instructions as a thin build. Tagged exactly as
eval/run.py expects (plebench-task-<task>:<tree hash>) so eval skips its
own (disk-overflowing) docker build. Single-stage Dockerfiles build
directly.

Usage: prepare_env_image.py <task> <tasksdir> <model>
"""
import hashlib
import json
import pathlib
import re
import subprocess
import sys

TASK = sys.argv[1]
TASKSDIR = pathlib.Path(sys.argv[2])
MODEL = sys.argv[3]
ENV_DIR = TASKSDIR / TASK / "environment"
DOCKERFILE = ENV_DIR / "Dockerfile"


def sh(cmd, timeout=1800, check=True):
    print(f"$ {cmd[:160]}", flush=True)
    r = subprocess.run(cmd, shell=True, capture_output=True, text=True, timeout=timeout)
    out = (r.stdout or "") + (r.stderr or "")
    print(out[-2500:], flush=True)
    if check and r.returncode != 0:
        raise SystemExit(f"FAILED: {cmd[:120]}")
    return r


def tree_sha256(folder: pathlib.Path) -> str:
    files = sorted(
        (p.relative_to(folder).as_posix(), p)
        for p in folder.rglob("*")
        if p.is_file() and not p.is_symlink()
    )
    listing = "".join(
        f"{hashlib.sha256(p.read_bytes()).hexdigest()}  {rel}\n"
        for rel, p in files
        if "__pycache__" not in rel.split("/")
    )
    return hashlib.sha256(listing.encode()).hexdigest()


def logical_lines(text):
    lines, buf = [], ""
    for raw in text.splitlines():
        buf = f"{buf}{raw}" if buf else raw
        if buf.rstrip().endswith("\\"):
            buf = buf.rstrip()[:-1] + " "
            continue
        lines.append(buf)
        buf = ""
    if buf:
        lines.append(buf)
    return lines


tag = f"plebench-task-{TASK}:{tree_sha256(ENV_DIR)[:20]}"
print("tag:", tag, flush=True)
if subprocess.run(["docker", "image", "inspect", tag], capture_output=True).returncode == 0:
    print("image already present", flush=True)
    sys.exit(0)

lines = logical_lines(DOCKERFILE.read_text())
stages = []  # (name, from_image, start_idx)
for i, ln in enumerate(lines):
    m = re.match(r"FROM\s+(\S+)(?:\s+AS\s+(\S+))?", ln.strip(), re.I)
    if m:
        stages.append((m.group(2), m.group(1), i))
print("stages:", stages, flush=True)
final_name, final_from, final_idx = stages[-1]
stage_names = {n for n, _, _ in stages if n}

copy_refs = []  # (stage, src, dst)
runtime_tail = []
for ln in lines[final_idx + 1:]:
    s = ln.strip()
    m = re.match(r"COPY\s+--from=(\S+)\s+(\S+)\s+(\S+)", s)
    if m:
        copy_refs.append((m.group(1), m.group(2), m.group(3)))
        continue
    if re.match(r"(RUN|ENV|EXPOSE|WORKDIR|USER|CMD|ENTRYPOINT|VOLUME|LABEL|ARG|SHELL|HEALTHCHECK|STOPSIGNAL|COPY|ADD)\b", s):
        runtime_tail.append(ln)
print("copy_refs:", copy_refs, flush=True)
print("runtime_tail lines:", len(runtime_tail), flush=True)

sh("sudo apt-get install -y -qq zstd >/dev/null 2>&1; which zstd", check=False)

def restore_model():
    base_model = MODEL.replace("-capped", "").replace("-", ":", 1)
    sh(f"ollama pull {base_model} >/dev/null 2>&1; "
       f"printf 'FROM {base_model}\\nPARAMETER num_predict 2048\\nPARAMETER num_ctx 8192\\n' > /tmp/Modelfile && "
       f"ollama create {MODEL} -f /tmp/Modelfile >/dev/null 2>&1; ollama list | head -3", timeout=900, check=False)

if not copy_refs:
    sh(f"docker build --progress=plain -t {tag} {ENV_DIR} 2>&1 | tail -15", timeout=1800)
    sh(f"docker image inspect {tag} >/dev/null && echo IMAGE_READY {tag}; df -h / | tail -1")
    restore_model()
    print("PREPARE_DONE", tag, flush=True)
    sys.exit(0)

# base fs image: final stage's FROM (stage target or external image)
if final_from in stage_names:
    base_tag = f"ple-base-{TASK}"
    sh(f"docker build -q --target {final_from} -t {base_tag} {ENV_DIR}", timeout=1800)
else:
    base_tag = final_from
    sh(f"docker pull -q {base_tag}", timeout=900)
sh(f"docker image inspect {base_tag} > /tmp/base-inspect.json")

# build each referenced stage and export its copied paths
sh("rm -f /tmp/paths.tar.zst; touch /tmp/paths.tar.zst")
refs_by_stage = {}
for stage, src, dst in copy_refs:
    refs_by_stage.setdefault(stage, []).append((src, dst))
for stage, refs in refs_by_stage.items():
    if stage not in stage_names:
        print(f"WARN: COPY --from={stage} is not a stage (external image); skipping export", flush=True)
        continue
    stage_tag = f"ple-stage-{stage}-{TASK}"
    sh(f"docker build --progress=plain --target {stage} -t {stage_tag} {ENV_DIR} 2>&1 | tail -8", timeout=1800)
    r = sh(f"docker create {stage_tag}")
    cid = r.stdout.strip().splitlines()[-1].strip()
    for src, dst in refs:
        clean = src.rstrip("/")
        sh(f"docker cp {cid}:{clean} - | zstd -3 -q >> /tmp/paths.tar.zst", timeout=900)
        print(f"exported {stage}:{clean} -> {dst}", flush=True)
    sh(f"docker rm {cid} >/dev/null; docker rmi {stage_tag} >/dev/null; "
       "docker builder prune -af >/dev/null 2>&1; docker image prune -f >/dev/null 2>&1; df -h / | tail -1")

# assemble rootfs: base fs + exported paths (placed at their COPY dst)
sh("sudo rm -rf /tmp/rootfs /tmp/stage && sudo mkdir -p /tmp/rootfs /tmp/stage")
r = sh(f"docker create {base_tag}")
cid2 = r.stdout.strip().splitlines()[-1].strip()
sh(f"docker export {cid2} | sudo tar -xpf - -C /tmp/rootfs")
sh(f"docker rm {cid2} >/dev/null")
if final_from in stage_names:
    sh(f"docker rmi {base_tag} >/dev/null; docker builder prune -af >/dev/null 2>&1")
sh("zstd -dc /tmp/paths.tar.zst | sudo tar -xpf - -C /tmp/stage")
for stage, src, dst in copy_refs:
    if stage not in stage_names:
        continue
    clean_src = src.rstrip("/")
    base_name = clean_src.rsplit("/", 1)[-1]
    clean_dst = dst.rstrip("/")
    dst_parent = clean_dst.rsplit("/", 1)[0] or "/"
    sh(f"sudo mkdir -p /tmp/rootfs{dst_parent} && "
       f"(sudo cp -a /tmp/stage/{base_name} /tmp/rootfs{clean_dst} 2>/dev/null || "
       f"sudo cp -a /tmp/stage/{base_name}/. /tmp/rootfs{clean_dst}/)", check=False)
sh("sudo rm -rf /tmp/stage /tmp/paths.tar.zst; df -h / | tail -1")

changes = []
try:
    cfg = json.load(open("/tmp/base-inspect.json"))[0]["Config"]
    for env in cfg.get("Env") or []:
        changes.append(f"--change 'ENV {env}'")
    if cfg.get("Cmd"):
        changes.append("--change 'CMD " + json.dumps(cfg["Cmd"]) + "'")
    if cfg.get("Entrypoint"):
        changes.append("--change 'ENTRYPOINT " + json.dumps(cfg["Entrypoint"]) + "'")
    if cfg.get("WorkingDir"):
        changes.append(f"--change 'WORKDIR {cfg['WorkingDir']}'")
    if cfg.get("User"):
        changes.append(f"--change 'USER {cfg['User']}'")
except Exception as e:
    print("base config capture failed:", e, flush=True)

sh("sudo tar -C /tmp/rootfs -cf - . | zstd -3 -q > /tmp/rootfs.tar.zst && sudo rm -rf /tmp/rootfs; df -h / | tail -1", timeout=900)
runtime_tag = f"ple-runtime-{TASK}"
sh(f"docker import {' '.join(changes)} /tmp/rootfs.tar.zst {runtime_tag} && rm -f /tmp/rootfs.tar.zst", timeout=900)

final_df = f"FROM {runtime_tag}\n" + "\n".join(runtime_tail) + "\n"
pathlib.Path("/tmp/Dockerfile.runtime").write_text(final_df)
sh(f"docker build --progress=plain -t {tag} -f /tmp/Dockerfile.runtime {ENV_DIR} 2>&1 | tail -15", timeout=1800)
sh(f"docker rmi {runtime_tag} >/dev/null 2>&1; docker builder prune -af >/dev/null 2>&1; "
   f"docker image inspect {tag} >/dev/null && echo IMAGE_READY {tag}; df -h / | tail -1")

restore_model()
print("PREPARE_DONE", tag, flush=True)
