"""The ssh options every call of this plugin carries, defined once.

`lease.py` (the rented machine), `doctor.py` (the probes of `DEEP_QA_MAC_SSH` and `DEEP_QA_KVM_SSH`) and `mobile-qa/scripts/kvm.py` (the emulator host and
its tunnel) all build their ssh command lines from `safe_options()`. A command-line option wins over the user's `ssh_config`, so a `Host *` stanza
cannot undo these:

- `ControlMaster=no`, `ControlPath=none`, `ControlPersist=no`: no multiplexing master is left behind in the background, holding forwards or a login that
  nothing tracks or stops;
- `ForwardAgent=no`, `ForwardX11=no`: nothing of this machine's agent or display reaches the host;
- `HashKnownHosts=yes`: a host name written to a known-hosts file is hashed;
- `PermitLocalCommand=no`: a `LocalCommand` of the user's configuration never runs;
- `ClearAllForwardings=yes` (`CLEAR_FORWARDINGS`): every call but the tunnel drops any forward the configuration holds. The tunnel keeps only the forwards it
  names on its own command line.

Any other module that starts ssh adds itself to `tests/test_sshopts.py`'s list, which fails for an ssh command line built anywhere else.
"""
from __future__ import annotations

import sys

sys.dont_write_bytecode = True

from typing import List

SAFE_SETTINGS = ("ControlMaster=no", "ControlPath=none", "ControlPersist=no", "ForwardAgent=no", "ForwardX11=no", "HashKnownHosts=yes", "PermitLocalCommand=no")
CLEAR_FORWARDINGS = "ClearAllForwardings=yes"


def _pairs(settings) -> List[str]:
    words: List[str] = []
    for setting in settings:
        words += ["-o", setting]
    return words


def safe_options(forwards: bool = False) -> List[str]:
    """`-o` pairs of the shared set. `forwards=True` is the tunnel's: everything but `ClearAllForwardings`."""
    return _pairs(SAFE_SETTINGS + (() if forwards else (CLEAR_FORWARDINGS,)))
