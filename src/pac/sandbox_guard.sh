# pac-sandbox mount guard: the first thing that runs in a check's container (pac.sandbox).
#
#   /bin/sh -c "$(this file)" pac-sandbox CHECKOUT HOST_CHECKOUT COMMAND...
#
# Before the check's command runs, every mount in this container must be one PAC expects, by
# destination, filesystem type, source and options; anything else (a mounts.conf entry, an OCI
# hook's mount, a volume nobody asked for) stops the check with exit 126 and the check never
# runs. Then (appended by the launcher) it sets the umask, makes HOME and execs the command.
#
# Trusted: the kernel's /proc/self/mountinfo, and the image's /bin/sh. It uses shell builtins
# only (read, case, test, printf, exit, umask, exec), so nothing on PATH and no other file in
# the image runs before it decides; the launcher starts it with --entrypoint /bin/sh, so no
# image entrypoint runs first, and the environment it sees is the launcher's allowlist
# (dynamic-loader and shell-startup variables are refused in routes.yaml). Nothing in the
# container can change the mounts after it looks: it has no capabilities and no new
# privileges, and every mount must be private (no propagation from the host). Host-side
# configuration is trusted, not checked: an OCI hook (poststart included) runs on the host and
# could enter the container after this guard has looked.
#
# Its name ($0) says how the checkout must be mounted: pac-sandbox (a check, an implementer)
# as the launcher asked; pac-sandbox-ro (a reviewer, a scout: pac.attempt) read-only, or
# nothing runs -- so a launcher that dropped :ro fails closed instead of handing out writes.
w=$1 h=$2 ro=
case "$0" in pac-sandbox-ro) ro=1 ;; esac
shift 2
refuse() { printf 'pac-sandbox: refused to run the check: %s\n' "$1" >&2; exit 126; }
has() { case ",$opts," in *,"$1",*) return 0 ;; esac; return 1; }
need() { for o in "$@"; do has "$o" || refuse "$mp is not mounted $o ($opts)"; done; }
rel="${w%/*}"; rel="${rel##*/}/${w##*/}"      # runs/<run>/<dir> -> <run>/<dir>
seen_w= seen_s= dev_mount= crun_null_dev=
empty_dir() {
  [ -d "$1" ] && [ -x "$1" ] || refuse "$1 is not a searchable directory"
  if [ ! -r "$1" ]; then
    # SELinux may let a type search crun's mask but not list it (container_engine_t, Codex's).
    # Only a tmpfs comes here: an empty tmpfs directory has size 40 (2 entries of 20) and 2 links.
    [ "$(stat -c %s:%h "$1" 2>/dev/null)" = 40:2 ] || refuse "$1 is not empty (unlistable, not an empty tmpfs)"
    return 0
  fi
  for f in "$1"/* "$1"/.[!.]* "$1"/..?*; do
    if [ -e "$f" ] || [ -L "$f" ]; then refuse "$1 is not empty"; fi
  done
}
while read -r _id _parent dev root mp opts rest; do
  case "$mp$root" in *\\*) refuse "a mount path with escaped characters: $mp" ;; esac
  case "$rest" in
    "- "*) rest=${rest#- } ;;
    *) refuse "$mp is not a private mount (${rest%% - *})" ;;
  esac
  fs=${rest%% *}
  case "$mp" in
    /)
      [ "$fs" = overlay ] || refuse "the root is $fs, not the image's overlay"; need ro ;;
    /tmp|/run|/var/tmp|/dev/shm)
      [ "$fs" = tmpfs ] && [ "$root" = / ] || refuse "$mp is $fs $root, not a tmpfs"; need nosuid nodev ;;
    /run/secrets)
      [ "$fs" = tmpfs ] && [ "$root" = / ] || refuse "$mp is $fs $root, not the empty tmpfs"; need ro; seen_s=1 ;;
    /proc)
      [ "$fs" = proc ] && [ "$root" = / ] || refuse "/proc is $fs" ;;
    /sys)
      [ "$fs" = sysfs ] || refuse "/sys is $fs"; need ro ;;
    /sys/fs/cgroup)
      case "$fs" in cgroup2|cgroup) ;; *) refuse "$mp is $fs" ;; esac; need ro ;;
    /dev)
      [ "$fs" = tmpfs ] && [ "$root" = / ] || refuse "/dev is $fs $root"; need nosuid; dev_mount=$dev ;;
    /dev/pts)
      [ "$fs" = devpts ] || refuse "$mp is $fs" ;;
    /dev/mqueue)
      [ "$fs" = mqueue ] || refuse "$mp is $fs" ;;
    /dev/null|/dev/zero|/dev/full|/dev/tty|/dev/random|/dev/urandom)
      [ "$fs" = devtmpfs ] && [ "$root" = "/${mp#/dev/}" ] || refuse "$mp is $fs $root, not the device"; need nosuid ;;
    /dev/console)
      [ "$fs" = devpts ] || refuse "$mp is $fs, not a terminal" ;;
    # crun can bind its empty directory over these directories on a rootful host.
    /proc/acpi|/proc/scsi|/sys/firmware|/sys/fs/selinux|/sys/dev/block|/sys/devices/virtual/powercap)
      need ro
      case "$fs:$root" in
        tmpfs:/|devtmpfs:/null) ;;
        tmpfs:/crun/.empty-directory) need nosuid nodev; empty_dir "$mp" ;;
        *) refuse "$mp masks with $fs $root" ;;
      esac ;;
    /proc/kcore|/proc/keys|/proc/latency_stats|/proc/timer_list|/proc/sched_debug|/proc/interrupts)
      need ro
      case "$fs:$root" in
        tmpfs:/|devtmpfs:/null) ;;
        tmpfs:/null)
          need nosuid
          [ -z "$crun_null_dev" ] || [ "$crun_null_dev" = "$dev" ] || refuse "$mp uses a different null device"
          crun_null_dev=$dev ;;
        *) refuse "$mp masks with $fs $root" ;;
      esac ;;
    # Podman's read-only paths: the same proc subtree, bound read-only over itself.
    /proc/asound|/proc/bus|/proc/fs|/proc/irq|/proc/sys|/proc/sysrq-trigger)
      need ro
      [ "$fs" = proc ] && [ "$root" = "/${mp#/proc/}" ] || refuse "$mp is $fs $root, not /proc${root}" ;;
    /proc/*|/sys/*)
      refuse "unexpected mount at $mp ($fs from $root)" ;;
    /etc/hosts|/etc/hostname|/etc/resolv.conf|/run/.containerenv|/etc/passwd|/etc/group)
      case "$root" in */overlay-containers/*/userdata/"${mp##*/}") ;;
        *) refuse "$mp comes from $root, not from Podman's files for this container" ;; esac ;;
    /etc/crypto-policies/back-ends)
      case "$root" in */crypto-policies/back-ends/FIPS) ;; *) refuse "$mp comes from $root" ;; esac; need ro ;;
    "$w")
      case "$root" in */"$rel") ;; *) refuse "the checkout comes from $root, not from .../$rel" ;; esac
      case "$h" in *"$root") ;; *) refuse "the checkout comes from $root, not from $h" ;; esac
      need nosuid nodev; [ -z "$ro" ] || need ro; seen_w=1 ;;
    *)
      refuse "unexpected mount at $mp ($fs from $root)" ;;
  esac
done < /proc/self/mountinfo
[ -n "$seen_w" ] || refuse "the checkout $w is not mounted"
[ -n "$seen_s" ] || refuse "/run/secrets is not the empty tmpfs"
[ -z "$crun_null_dev" ] || [ "$crun_null_dev" = "$dev_mount" ] || refuse "masked files do not use the container's /dev"
empty_dir /run/secrets
# The launcher appends: umask, HOME's directory, exec "$@".
