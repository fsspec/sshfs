import textwrap

from sshfs.config import parse_config


def make_config(tmpdir, host, source):
    with open(tmpdir / "ssh_config", "w") as stream:
        stream.write(textwrap.dedent(source))

    return parse_config(host=host, config_files=[tmpdir / "ssh_config"])


def test_config(tmpdir):
    config = make_config(
        tmpdir,
        "iterative.ai",
        """
    Host iterative.ai
        HostName ssh.iterative.ai
        User batuhan
        Port 888
        HostKeyAlias ssh-alias
        IdentityFile ~/.ssh/id_rsa_it
    """,
    )

    assert config.get("Hostname") == "ssh.iterative.ai"
    assert config.get("User") == "batuhan"
    assert config.get("Port") == 888
    assert config.get("HostKeyAlias") == "ssh-alias"
    assert config.get("IdentityFile") == ["~/.ssh/id_rsa_it"]


def test_config_expansions(tmpdir):
    config = make_config(
        tmpdir,
        "base",
        """
    Host proxy
        User user_proxy
        HostName proxy.dvc.org

    Host base
        User user_base
        HostName base.dvc.org
        Port 222
        ProxyCommand ssh proxy nc %h %p
    """,
    )
    # asyncssh 2.16.0 to 2.24.1 returns a string, other versions a list
    assert config.get("ProxyCommand") in (
        ["ssh", "proxy", "nc", "base.dvc.org", "222"],
        "ssh proxy nc base.dvc.org 222",
    )
