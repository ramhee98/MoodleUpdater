"""Keep a run going when the terminal goes away (an SSH session drops).

When the connection drops, the terminal sends SIGHUP to its foreground process
group, and sudo relays it to the command. Ignoring it in this script is not
enough: tools like rsync set up their own handler and die. So:

- Every program this script starts runs in its own process group (importing
  this module installs that for subprocess), where neither the terminal nor
  sudo reaches it. Ctrl-C is forwarded to those groups (forward_interrupts), so
  it still stops them. A program that may prompt on the terminal (git in
  interactive mode) passes keep_terminal=True and stays in the foreground.
- From the start of a run (continue_after_hangup), SIGHUP no longer ends this
  script: its input and output go to /dev/null, so writes cannot fail or block
  and questions get their default answer, and the run goes on. The log file
  keeps recording.

Own process groups need Python 3.11 or newer; on older versions the programs
stay in the foreground group and a dropped connection can still end them.
"""
import logging
import os
import signal
import subprocess
import sys
import threading
import weakref

OWN_GROUP_SUPPORTED = sys.version_info >= (3, 11)

_OriginalPopen = subprocess.Popen
_children = weakref.WeakSet()
_children_lock = threading.Lock()
hung_up = False


class _Popen(_OriginalPopen):
    """subprocess.Popen that starts the program in its own process group, unless
    keep_terminal=True or the caller chose a process group or session itself."""

    def __init__(self, *args, keep_terminal=False, **kwargs):
        own_group = (OWN_GROUP_SUPPORTED and not keep_terminal and "process_group" not in kwargs
                     and not kwargs.get("start_new_session"))
        if own_group:
            kwargs["process_group"] = 0
        super().__init__(*args, **kwargs)
        if own_group:
            with _children_lock:
                _children.add(self)


# subprocess.run, check_output etc. create their processes through this name.
subprocess.Popen = _Popen


def _signal_children(signum):
    with _children_lock:
        children = [child for child in _children if child.returncode is None]
    for child in children:
        try:
            os.killpg(child.pid, signum)
        except (ProcessLookupError, PermissionError):
            pass  # already gone


def _on_interrupt(signum, frame):
    # The programs are in their own groups, so the terminal's Ctrl-C does not reach them.
    _signal_children(signum)
    signal.default_int_handler(signum, frame)  # raises KeyboardInterrupt


def forward_interrupts():
    """Make Ctrl-C stop the programs this script started, as before they had their
    own process groups. Call once, from the main thread."""
    signal.signal(signal.SIGINT, _on_interrupt)


def _on_hangup(signum, frame):
    global hung_up
    if hung_up:
        return
    hung_up = True
    # The terminal is gone: writing to it fails or blocks, reading from it fails.
    devnull = os.open(os.devnull, os.O_RDWR)
    for fd in (0, 1, 2):
        os.dup2(devnull, fd)
    os.close(devnull)
    logging.warning("The terminal connection was lost (SIGHUP). The run continues on its own; questions get "
                    "their default answer. Follow it in the log file.")


def continue_after_hangup():
    """From now on a lost terminal does not end the run. Call once the run starts,
    from the main thread."""
    signal.signal(signal.SIGHUP, _on_hangup)
    if not OWN_GROUP_SUPPORTED:
        logging.info("Python older than 3.11: the programs this run starts are not protected from a lost "
                     "connection. Use tmux or screen.")
