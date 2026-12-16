#!/bin/zsh
# Double-click to start a DataDesk demonstration with fictional data. Press Control-C in this window to stop it.
cd "${0:A:h}/.." || exit 1
python=.venv/bin/python
[ -x $python ] || { echo "DataDesk isn't installed in this folder yet. See Quick start in README.md."; read -r "?Press Return to close. "; exit 1; }
$python scripts/localdb.py || { read -r "?PostgreSQL could not start. Press Return to close. "; exit 1; }
echo
echo "Which fictional business?  1 Seals and gaskets   2 Fasteners   3 Bearings"
read -r "choice?Number [1]: "
case "${choice:-1}" in
  2) business=fasteners; port=8078; accounts=datadesk_synthetic_show_fasteners ;;
  3) business=transmission; port=8079; accounts=datadesk_synthetic_show_transmission ;;
  *) business=seals; port=8077; accounts=datadesk_synthetic_show ;;
esac
read -r "live?Use live AI? It costs a few cents and asks for your OpenAI key. [y/N]: "
echo
echo "Passwords: $PWD/.local/$accounts-accounts.json (open it before the meeting, never on screen)"
echo "When the server has started, open http://127.0.0.1:$port/ in your browser."
launch=(start --business $business --port $port)
[[ "${live:l}" == y* ]] && launch+=(--live)
# Control-C stops the server; this window then says so instead of closing mid-way (Session 32).
trap 'true' INT
$python scripts/demo.py $launch
trap - INT
read -r "?Press Return to close. "
