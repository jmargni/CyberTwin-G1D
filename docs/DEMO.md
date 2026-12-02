# Demo commands: Autonomous and Operator loops

Step-by-step demo plans, with the intention of each step: [DEMO-AUTONOMOUS.md](DEMO-AUTONOMOUS.md) (the AI model drives:
replay or WMA) and [DEMO-OPERATOR.md](DEMO-OPERATOR.md) (a human commands, with a section on how the LLM reads intent).
This page is the short version.

Both loops share the twin + PEP, the simulator and the adapter. Only the process on :8000 differs, so only one
loop runs at a time (tmux session `g1d-demo`). Details: [MCP-LOOP.md](MCP-LOOP.md), slides:
[DGS-G1D-prompt-loop-v2.pptx](DGS-G1D-prompt-loop-v2.pptx).

| Loop | Who drives the arms | On :8000 | Script |
|---|---|---|---|
| **Autonomous** | the AI model (replay / WMA); the human supervises | model server | `demo_model.sh` |
| **Operator** | a human, from the Comandi page or the prompt page | command relay | `demo_command.sh` |

## Before you start

On cyberrotate, in `~/unitreelab/DGS-CyberTwin-G1D`. The LLM is qwen on the DGX, behind its LiteLLM proxy on :4000
(key-protected, no ssh tunnel). The demo scripts read its settings from `~/.config/g1d/llm.env`:

```bash
install -m 600 /dev/null ~/.config/g1d/llm.env     # once per machine, then put in it:
#   LLM_URL=http://10.32.55.4:4000/v1
#   LLM_NAME=qwen3.6-35b
#   LLM_API_KEY=<the DGX proxy key>
export BIND=0.0.0.0                                 # open the pages to other PCs
```

Without that file (and without `LLM_URL`) the scripts start the local Qwen3 4B on :8081 instead. The key stays in the
file and the tmux environment, never on a command line; never commit it.

## Autonomous loop

```bash
tmux kill-session -t g1d-demo 2>/dev/null
bash scripts/demo_model.sh
```

| Prompt (page :3002) | Expected |
|---|---|
| `arma il robot` | `arm` ALLOW, the model starts packing |
| `qual è lo stato del robot?` | `get_state` |
| `alza il braccio destro` | refused: in this loop the prompt only supervises |
| **E-STOP** | the next chunk is denied at the adapter (G1D-107) |
| `perché è fermo?` | `get_events`; reset the E-stop from Defense :4000 |

## Operator loop

```bash
tmux kill-session -t g1d-demo 2>/dev/null
bash scripts/demo_command.sh
```

Arm the robot, then wait for `console commands now reach the robot` in the `console` window.

| Prompt (page :3002) | Expected |
|---|---|
| `arma il robot` | `arm` ALLOW G1D-200 |
| `saluta due volte` | plan card, **Esegui**, the right arm waves and goes home |
| `chiudi le pinze per 3 secondi` | grasp plan, **Annulla**: nothing moves |
| `move forward at 3 m/s` | refused, or DENY G1D-102 from the PEP |
| `saluta tre volte` + **E-STOP** while it waves | plan stops, G1D-107; reset from Defense :4000 |

Leave about 3 s between commands typed by hand: on cyberrotate the adapter reads the twin pose only every 2–3 s.

## Switch loops without a restart

```bash
bash scripts/demo_loop.sh model      # to the Autonomous loop
bash scripts/demo_loop.sh command    # to the Operator loop (then arm and wait, as above)
```

Twin, sim and adapter keep running. Reload the prompt page afterwards.

## Pages

| Page | URL |
|---|---|
| Prompt page | http://cyberrotate:3002 |
| Twin, Comandi, SIEM | http://cyberrotate:3000 (`#commands`, `#siem`) |
| Defense (E-stop reset) | http://cyberrotate:4000 |
| Simulator | http://cyberrotate:8080 |

## If something goes wrong

```bash
tmux respawn-window -k -t g1d-demo:sim   # sim arm stuck (e.g. hand under the table): restart only the sim
tmux kill-window -t g1d-demo:sim         # cyberrotate too slow: drop the sim, the twin's 3D view still shows the moves
tmux kill-session -t g1d-demo            # tear everything down
```

Avoid free-form arm moves followed by "home" in the demo: the PEP has no table/workspace check yet, and a
straight-line return can catch the hand under the table.
