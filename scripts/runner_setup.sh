#!/bin/bash
# GitHub Actions runner setup for PLE eval: Docker GC cap + Harbor + Ollama capped model.
# Adapted from e2b_setup.sh (runner ships Docker CE; no install needed).
set -x
export DEBIAN_FRONTEND=noninteractive
MODEL="${MODEL:?MODEL env required}"   # e.g. qwen2.5-3b-capped
BASE_MODEL=$(echo "$MODEL" | sed 's/-capped$//' | sed 's/-/:/')

# --- Docker: cap BuildKit cache so env image builds fit the runner disk ---
sudo mkdir -p /etc/docker
ROOT_FREE=$(df -B1 / | awk 'NR==2{print $4}')
MNT_FREE=$(df -B1 /mnt 2>/dev/null | awk 'NR==2{print $4}')
echo "disk free: root=$ROOT_FREE mnt=$MNT_FREE"
df -h / /mnt 2>/dev/null | while IFS= read -r line; do echo "::notice::df: $line"; done
if [ -n "$MNT_FREE" ] && [ "$MNT_FREE" -gt "$ROOT_FREE" ]; then
  sudo mkdir -p /mnt/docker
  echo '{"builder":{"gc":{"enabled":true,"defaultKeepStorage":"5GB"}},"data-root":"/mnt/docker"}' | sudo tee /etc/docker/daemon.json >/dev/null
  echo "docker data-root -> /mnt/docker"
else
  echo '{"builder":{"gc":{"enabled":true,"defaultKeepStorage":"5GB"}}}' | sudo tee /etc/docker/daemon.json >/dev/null
fi
sudo systemctl restart docker
for i in $(seq 1 60); do docker info >/dev/null 2>&1 && break; sleep 2; done
docker run --rm hello-world >/dev/null 2>&1 || { echo DOCKER_RUN_FAIL; docker run --rm hello-world 2>&1 | tail -5; exit 1; }
echo DOCKER_OK $(docker --version)

# --- uv + Harbor ---
command -v uv >/dev/null 2>&1 || curl -LsSf https://astral.sh/uv/install.sh | sh >/dev/null 2>&1
export PATH="$HOME/.local/bin:$PATH"
uv tool install -q harbor==0.20.0 --with websockets 2>/dev/null || uv tool install harbor==0.20.0 --with websockets
# --- nft fib patch (proven on E2B; harmless on runner kernels) ---
grep -rl "fib daddr type local" $HOME/.local/share/uv/tools/harbor/ 2>/dev/null | while read f; do
  sed -i 's/fib daddr type local return/ip daddr { 127.0.0.0\/8, 172.16.0.0\/12 } return/g; s/fib daddr type local accept/ip daddr { 127.0.0.0\/8, 172.16.0.0\/12 } accept/g' "$f"
  echo "patched $f"
done
echo HARBOR_OK

# --- Ollama ---
if ! command -v ollama >/dev/null 2>&1; then
  curl -fsSL https://ollama.com/install.sh | sudo sh >/dev/null 2>&1
fi
sudo systemctl stop ollama 2>/dev/null; pkill -f "ollama serve" 2>/dev/null; sleep 2
OLLAMA_HOST=0.0.0.0:11434 OLLAMA_NUM_PARALLEL=1 nohup ollama serve > $HOME/ollama.log 2>&1 &
for i in $(seq 1 30); do curl -s http://172.17.0.1:11434/api/version >/dev/null 2>&1 && break; sleep 2; done
curl -s http://172.17.0.1:11434/api/version || { echo OLLAMA_FAIL; tail -20 $HOME/ollama.log; exit 1; }
docker run --rm curlimages/curl -s -m 10 http://172.17.0.1:11434/api/version >/dev/null || { echo OLLAMA_CONTAINER_UNREACHABLE; exit 1; }
echo OLLAMA_OK

# --- model (capped variant: server-side num_predict/num_ctx) ---
ollama pull "$BASE_MODEL"
if ! ollama list | grep -q "$MODEL"; then
  printf 'FROM %s\nPARAMETER num_predict 2048\nPARAMETER num_ctx 8192\n' "$BASE_MODEL" > /tmp/Modelfile.$MODEL
  ollama create "$MODEL" -f /tmp/Modelfile.$MODEL
fi
# --- judge variant: always 3b-based (7b judge timed out at grader's 840s cap
# on 24-criteria grading; 3b judge is faster and uniform across jobs) ---
ollama pull qwen2.5:3b
if ! ollama list | grep -q "qwen2.5-3b-capped-judge"; then
  printf 'FROM qwen2.5:3b\nPARAMETER num_predict 8192\nPARAMETER num_ctx 32768\n' > /tmp/Modelfile.judge
  ollama create qwen2.5-3b-capped-judge -f /tmp/Modelfile.judge
fi
ollama list
echo SETUP_DONE
