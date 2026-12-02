"""POSIX ``sh`` scripts that run a process inside a kosa8 sandbox over buffered execs.

kosa8 Cloud answers a buffered exec with the command's whole output, within 90 seconds.
verifiers needs more from a runtime: processes that outlive one request, stdin that can be
written while the process runs, and stdout and stderr read as they grow. These scripts
build that on top of buffered execs, with no agent installed in the image:

- ``START`` creates a run directory, starts ``MON`` detached (``setsid``), and, when asked,
  waits for the process and prints its result in the same request. A short command
  therefore costs one request.
- ``MON`` runs the command in a process group of its own, with stdout and stderr in files
  and stdin from a FIFO (or ``/dev/null``). It records the process id, waits for it and
  writes the exit code. The command script reaches the process through fd 3 and is never
  put in its environment or on its command line.
- ``READ`` waits up to a given time for new output (or for the exit), then prints a status
  line and the new bytes of each stream in base64. A finished run can remove its directory.
- ``WRITE`` writes bytes to the process's stdin. ``SIGNAL`` signals its process group.
  ``STATUS`` prints the exit code once there is one.

Every script works with busybox ``sh`` (Alpine) as well as dash and bash.
"""

from __future__ import annotations

# $1 run dir, $2 user ("" for the sandbox's own), $3 stdin mode (1: FIFO, 0: /dev/null).
MON = r"""
r=$1; u=$2; i=$3; k=
if [ "$i" = 1 ]; then sleep 999999999 > "$r/in" & k=$!; in="$r/in"; else in=/dev/null; fi
set -- sh -c 'c=$(cat <&3); exec 3<&-; eval "$c"' k8
if [ -n "$u" ]; then
  g=$(id -g "$u" 2>/dev/null)
  if [ -z "$g" ]; then
    echo "verifiers-kosa8: no user $u in this sandbox" > "$r/e"
    [ -n "$k" ] && kill "$k" 2>/dev/null
    rm -f "$r/in" "$r/cmd"; echo 126 > "$r/rc.t"; mv "$r/rc.t" "$r/rc"; exit 0
  fi
  h=$(awk -F: -v u="$u" '$1 == u { print $6; exit }' /etc/passwd 2>/dev/null)
  HOME=${h:-/}; USER=$u; LOGNAME=$u; export HOME USER LOGNAME
  if setpriv --reuid=0 --regid=0 --init-groups true 2>/dev/null; then
    set -- setpriv --reuid="$u" --regid="$g" --init-groups -- "$@"
  else
    # busybox setpriv cannot change ids; busybox su can (and keeps fd 3 open).
    set -- su -s /bin/sh "$u" -c 'c=$(cat <&3); exec 3<&-; eval "$c"' k8
  fi
fi
if command -v setsid >/dev/null 2>&1; then
  setsid "$@" < "$in" > "$r/o" 2> "$r/e" 3< "$r/cmd" &
else
  set -m; "$@" < "$in" > "$r/o" 2> "$r/e" 3< "$r/cmd" &
fi
p=$!; echo "$p" > "$r/pid.t"; mv "$r/pid.t" "$r/pid"
wait "$p"; rc=$?
[ -n "$k" ] && kill "$k" 2>/dev/null
rm -f "$r/in" "$r/cmd"
echo "$rc" > "$r/rc.t"; mv "$r/rc.t" "$r/rc"
"""

# $1 run dir, $2 offset into stdout, $3 offset into stderr, $4 tenths of a second to wait,
# $5 what to wait for (o: any new output, x: the exit), $6 most bytes of each stream to
# print, $7 1: remove the run dir once everything is printed.
# Prints "K8 <exit code or -> <stdout size> <stderr size>", then the new stdout bytes in
# base64, a K8SEP line, and the new stderr bytes in base64. "K8GONE": no such run.
READ = r"""
r=$1; a=$2; b=$3; t=$4; m=$5; n=$6; x=$7; j=0
[ -d "$r" ] || { echo K8GONE; exit 0; }
while :; do
  d=; [ -f "$r/rc" ] && d=$(cat "$r/rc")
  so=$(wc -c < "$r/o" 2>/dev/null); se=$(wc -c < "$r/e" 2>/dev/null)
  so=$((so + 0)); se=$((se + 0))
  [ -n "$d" ] && break
  if [ "$m" = o ]; then
    { [ "$so" -gt "$a" ] || [ "$se" -gt "$b" ]; } && break
  else
    { [ $((so - a)) -ge "$n" ] || [ $((se - b)) -ge "$n" ]; } && break
  fi
  [ "$j" -ge "$t" ] && break
  sleep 0.1; j=$((j + 1))
done
echo "K8 ${d:--} $so $se"
if [ "$so" -gt "$a" ]; then tail -c +$((a + 1)) "$r/o" | head -c "$n" | base64; fi
echo K8SEP
if [ "$se" -gt "$b" ]; then tail -c +$((b + 1)) "$r/e" | head -c "$n" | base64; fi
if [ "$x" = 1 ] && [ -n "$d" ] && [ $((so - a)) -le "$n" ] && [ $((se - b)) -le "$n" ]; then rm -rf "$r"; fi
"""

# $1 run dir, $2 user, $3 stdin mode, $4 tenths of a second to wait for the exit (0: do not
# wait), $5 most bytes of each stream to print, $6 the command script ("" when it was
# staged in $1/cmd), $7 MON, $8 READ.
# Prints "K8FAIL <reason>", or READ's answer, or "K8STARTED" when it does not wait.
START = r"""
r=$1; u=$2; i=$3; w=$4; n=$5; c=$6
umask 077
mkdir -p "$r" && chmod 700 "$r" || { echo "K8FAIL cannot create $r"; exit 0; }
if [ -n "$c" ]; then printf '%s' "$c" > "$r/cmd" || { echo "K8FAIL cannot write $r/cmd"; exit 0; }; fi
[ -f "$r/cmd" ] || { echo "K8FAIL no command in $r"; exit 0; }
if [ "$i" = 1 ]; then mkfifo "$r/in" || { echo "K8FAIL cannot create a FIFO in $r"; exit 0; }; fi
: > "$r/o"; : > "$r/e"
if command -v setsid >/dev/null 2>&1; then
  setsid sh -c "$7" k8mon "$r" "$u" "$i" < /dev/null > /dev/null 2>&1 &
else
  ( sh -c "$7" k8mon "$r" "$u" "$i" < /dev/null > /dev/null 2>&1 & )
fi
if [ "$w" -gt 0 ]; then exec sh -c "$8" k8read "$r" 0 0 "$w" x "$n" 1; fi
echo K8STARTED
"""

# $1 run dir; data in $2 (base64). Opened read-write, so a FIFO whose reader has gone
# never blocks the write.
WRITE = r"""
r=$1
[ -p "$r/in" ] || { echo "verifiers-kosa8: stdin is closed" >&2; exit 3; }
exec 3<> "$r/in" || exit 3
printf '%s' "$2" | base64 -d >&3
"""

# $1 run dir, $2 signal name. Waits up to 5 s for the process id.
SIGNAL = r"""
r=$1; s=$2; j=0
while [ ! -f "$r/pid" ] && [ ! -f "$r/rc" ] && [ "$j" -lt 50 ]; do sleep 0.1; j=$((j + 1)); done
[ -f "$r/rc" ] && exit 0
p=$(cat "$r/pid" 2>/dev/null) || exit 0
kill -"$s" -- -"$p" 2>/dev/null || kill -"$s" "$p" 2>/dev/null
exit 0
"""

# $1 run dir. Prints the exit code, "-" while it runs, or K8GONE.
STATUS = r"""
r=$1
[ -d "$r" ] || { echo K8GONE; exit 0; }
if [ -f "$r/rc" ]; then cat "$r/rc"; else echo -; fi
"""
