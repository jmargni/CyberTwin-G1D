#!/bin/bash
# Switch a running demo (tmux 'g1d-demo' from demo_up.sh) between the autonomous loop and the operator loop without a full restart.
# Twin, sim and adapter keep running; only the :8000 window (replay <-> console) and the prompt page's --loop change.
#
#   bash scripts/demo_loop.sh model     # autonomous loop: replay model packs, the prompt only supervises
#   bash scripts/demo_loop.sh command   # operator loop: command relay, the prompt and the Comandi page drive the arms
#
# The new windows reuse the old windows' start commands (conda env, paths, BIND, LLM URL and model stay as launched).
# Reload the prompt page afterwards; its server restarts.
set -euo pipefail
S=${SESSION:-g1d-demo}
REPLAY="python replay_policy_server.py --cover --loop"                       # same as demo_up.sh
RELAY="python twin_policy_server.py --twin_url http://127.0.0.1:3000"
case "${1:-}" in
  model)   FROM=console TO=replay  OLD=$RELAY  NEW=$REPLAY LOOP=model;;
  command) FROM=replay  TO=console OLD=$REPLAY NEW=$RELAY  LOOP=command;;
  *) echo "usage: $0 model|command"; exit 1;;
esac
tmux has-session -t $S 2>/dev/null || { echo "no tmux session '$S': start it with demo_model.sh or demo_command.sh"; exit 1; }
if ! tmux list-windows -t $S -F '#W' | grep -qx $FROM; then
  tmux list-windows -t $S -F '#W' | grep -qx $TO && { echo "already in loop $LOOP"; exit 0; }
  echo "no '$FROM' or '$TO' window in '$S'"; exit 1
fi
cmd() { tmux display -p -t "$S:$1" '#{pane_start_command}' | sed 's/^"//; s/"$//'; }   # tmux 3.x quotes it

c=$(cmd $FROM); [[ $c == *"$OLD"* ]] || { echo "'$FROM' window doesn't run: $OLD"; exit 1; }
tmux respawn-window -k -t $S:$FROM "${c/"$OLD"/$NEW}"
tmux rename-window -t $S:$FROM $TO
if tmux list-windows -t $S -F '#W' | grep -qx prompt; then
  p=$(cmd prompt); p=${p/--loop command/--loop $LOOP}; p=${p/--loop model/--loop $LOOP}
  tmux respawn-window -k -t $S:prompt "$p"
fi
echo "loop $LOOP: window '$TO' runs: $NEW$(tmux list-windows -t $S -F '#W' | grep -qx prompt && echo "; prompt page --loop $LOOP (reload it)")"
[ $LOOP = command ] && echo 'arm the robot, wait for "console commands now reach the robot" in the console window' || true
