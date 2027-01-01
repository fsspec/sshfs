import getpass
import warnings
from contextlib import suppress
from pathlib import Path

import asyncssh
from asyncssh.config import SSHClientConfig

SSH_CONFIG = Path("~", ".ssh", "config").expanduser()


def parse_config(
    *, host, user=(), port=(), local_user=None, config_files=None
):
    warnings.warn(
        "parse_config is deprecated and will be removed in the future.",
        DeprecationWarning,
    )

    if config_files is None:
        config_files = [SSH_CONFIG]

    if local_user is None:
        with suppress(KeyError, OSError):
            local_user = getpass.getuser()

    version = tuple(map(int, asyncssh.__version__.split(".")))
    args = [local_user, user, host, port]
    if version >= (2, 19, 0):
        args = [False, False, *args]  # canonical, final
    if version >= (2, 26, 0):
        args += [(), ()]  # host_key_alias, tunnel: () means not set
    # None and False: no last_config, no reload
    return SSHClientConfig.load(None, config_files, False, *args)
