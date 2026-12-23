"""Tests for netbbs.net.nodeconfig (issues #15/#1)."""

from __future__ import annotations

import ast
import re
import textwrap
from pathlib import Path

import pytest

from netbbs.net.nodeconfig import (
    ConfigError,
    LinkConfig,
    NodeConfig,
    TransportConfig,
    is_loopback_host,
    load_config,
)


# -- defaults / secure-by-default (issue #1) ---------------------------------


def test_default_config_disables_telnet_and_web():
    config = NodeConfig()
    assert config.telnet.enabled is False
    assert config.web.enabled is False


def test_default_config_enables_ssh():
    config = NodeConfig()
    assert config.ssh.enabled is True


def test_default_insecure_transports_bind_loopback_only():
    config = NodeConfig()
    assert is_loopback_host(config.telnet.host)
    assert is_loopback_host(config.web.host)


def test_no_transport_enabled_fails_validation():
    config = NodeConfig(
        telnet=TransportConfig(False, "127.0.0.1", 2323),
        ssh=TransportConfig(False, "0.0.0.0", 2222),
        web=TransportConfig(False, "127.0.0.1", 8080),
    )
    with pytest.raises(ConfigError, match="no transport is enabled"):
        config.validate()


# -- is_loopback_host ---------------------------------------------------------


@pytest.mark.parametrize("host", ["127.0.0.1", "127.5.5.5", "::1", "localhost"])
def test_is_loopback_host_recognizes_loopback_addresses(host):
    assert is_loopback_host(host) is True


@pytest.mark.parametrize("host", ["0.0.0.0", "192.168.1.1", "example.com", "203.0.113.5"])
def test_is_loopback_host_rejects_non_loopback(host):
    assert is_loopback_host(host) is False


# -- non-loopback warnings (issue #1) -----------------------------------------


def test_telnet_on_non_loopback_produces_warning():
    config = NodeConfig(telnet=TransportConfig(True, "0.0.0.0", 2323))
    warnings = config.describe_insecure_bindings()
    assert len(warnings) == 1
    assert "Telnet" in warnings[0]
    assert "0.0.0.0:2323" in warnings[0]


def test_telnet_on_loopback_produces_no_warning():
    config = NodeConfig(telnet=TransportConfig(True, "127.0.0.1", 2323))
    assert config.describe_insecure_bindings() == []


def test_web_on_non_loopback_produces_warning():
    config = NodeConfig(web=TransportConfig(True, "0.0.0.0", 8080))
    warnings = config.describe_insecure_bindings()
    assert len(warnings) == 1
    assert "web" in warnings[0]


def test_ssh_on_non_loopback_produces_no_warning():
    """SSH is encrypted regardless of bind address -- only the two
    plaintext transports (Telnet, plain web) warrant this warning."""
    config = NodeConfig(ssh=TransportConfig(True, "0.0.0.0", 2222))
    assert config.describe_insecure_bindings() == []


def test_disabled_insecure_transport_produces_no_warning():
    config = NodeConfig(telnet=TransportConfig(False, "0.0.0.0", 2323))
    assert config.describe_insecure_bindings() == []


# -- loopback-only listeners and missing public_url (issue #834) --------------


def test_telnet_enabled_on_its_loopback_default_is_explained():
    """F022: `enabled = true` alone leaves Telnet on 127.0.0.1, and callers
    from elsewhere are disconnected with no word in the log."""
    config = NodeConfig(telnet=TransportConfig(True, "127.0.0.1", 2323))
    assert config.describe_loopback_listeners() == [
        'Telnet listens on 127.0.0.1:2323, which only this machine can reach. To let callers '
        'in from elsewhere, set host = "0.0.0.0" under [telnet] and restart.'
    ]


def test_loopback_web_behind_a_proxy_is_not_explained():
    """127.0.0.1 plus a public_url is the recommended reverse-proxy setup."""
    proxied = NodeConfig(web=TransportConfig(True, "127.0.0.1", 8080, public_url="https://bbs.example.org"))
    assert proxied.describe_loopback_listeners() == []
    bare = NodeConfig(web=TransportConfig(True, "127.0.0.1", 8080))
    assert [note.split(" listens")[0] for note in bare.describe_loopback_listeners()] == ["The web transport"]


def test_reachable_or_disabled_listeners_are_not_explained():
    config = NodeConfig(
        telnet=TransportConfig(False, "127.0.0.1", 2323),
        ssh=TransportConfig(True, "0.0.0.0", 2222),
        web=TransportConfig(True, "0.0.0.0", 8080),
    )
    assert config.describe_loopback_listeners() == []


def test_web_without_public_url_warns_that_ssh_callers_get_no_transfer_links():
    """F082: SSH callers could not download at all until the SysOp set
    public_url, and nothing said so until a caller tried."""
    from netbbs.__main__ import _transfer_link_gap

    config = NodeConfig(web=TransportConfig(True, "0.0.0.0", 8080))
    gap = _transfer_link_gap(config)
    assert gap is not None
    assert gap.startswith("[web] public_url is not set, so SSH callers cannot download")
    both = NodeConfig(telnet=TransportConfig(True, "0.0.0.0", 2323), web=TransportConfig(True, "0.0.0.0", 8080))
    assert "SSH and Telnet callers" in _transfer_link_gap(both)


@pytest.mark.parametrize(
    "config",
    [
        NodeConfig(web=TransportConfig(True, "0.0.0.0", 8080, public_url="https://bbs.example.org")),
        # A named bind is taken at its word as the address callers use.
        NodeConfig(web=TransportConfig(True, "bbs.example.org", 8080)),
        NodeConfig(web=TransportConfig(False, "0.0.0.0", 8080)),
        NodeConfig(ssh=TransportConfig(False, "0.0.0.0", 2222), web=TransportConfig(True, "0.0.0.0", 8080)),
    ],
)
def test_no_transfer_link_warning_when_links_work_or_nobody_needs_them(config):
    from netbbs.__main__ import _transfer_link_gap

    assert _transfer_link_gap(config) is None


# -- validation ----------------------------------------------------------------


@pytest.mark.parametrize("port", [0, -1, 65536, 100000])
def test_invalid_port_fails_validation(port):
    config = NodeConfig(telnet=TransportConfig(True, "127.0.0.1", port))
    with pytest.raises(ConfigError, match="port"):
        config.validate()


def test_empty_host_fails_validation():
    config = NodeConfig(telnet=TransportConfig(True, "", 2323))
    with pytest.raises(ConfigError, match="host"):
        config.validate()


def test_nonpositive_throttle_value_fails_validation():
    from dataclasses import replace

    config = NodeConfig(throttle=replace(NodeConfig().throttle, max_attempts_per_connection=0))
    with pytest.raises(ConfigError, match="max_attempts_per_connection"):
        config.validate()


# -- CLI overrides ---------------------------------------------------------


def test_cli_can_enable_telnet_and_set_host():
    config = load_config(["--enable-telnet", "--telnet-host", "0.0.0.0", "--telnet-port", "2000"])
    assert config.telnet == TransportConfig(True, "0.0.0.0", 2000)


def test_cli_can_disable_ssh():
    config = load_config(["--disable-ssh", "--enable-telnet"])
    assert config.ssh.enabled is False


def test_cli_db_path_override():
    config = load_config(["--db", "custom.db", "--enable-telnet"])
    assert config.db_path == Path("custom.db")


def test_cli_identity_dir_and_node_name_override():
    config = load_config(
        ["--identity-dir", "custom-identity", "--node-name", "roanoke", "--enable-telnet"]
    )
    assert config.identity_dir == Path("custom-identity")
    assert config.node_name == "roanoke"


def test_default_identity_dir_and_node_name():
    config = load_config(["--enable-telnet"])
    assert config.identity_dir == Path("netbbs_identity")
    assert config.node_name == "netbbs-node"


def test_cli_missing_config_file_raises_config_error(tmp_path):
    missing = tmp_path / "does-not-exist.toml"
    with pytest.raises(ConfigError, match="not found"):
        load_config(["--config", str(missing)])


# -- TOML file loading ---------------------------------------------------------


def test_toml_file_overrides_defaults(tmp_path):
    config_file = tmp_path / "netbbs.toml"
    config_file.write_text(
        """
        [database]
        path = "custom.db"

        [telnet]
        enabled = true
        host = "127.0.0.1"
        port = 9999

        [throttle]
        max_attempts_per_connection = 7
        """
    )
    config = load_config(["--config", str(config_file)])
    assert config.db_path == Path("custom.db")
    assert config.telnet == TransportConfig(True, "127.0.0.1", 9999)
    assert config.throttle.max_attempts_per_connection == 7


def test_cli_overrides_toml_file(tmp_path):
    config_file = tmp_path / "netbbs.toml"
    config_file.write_text(
        """
        [telnet]
        enabled = true
        host = "127.0.0.1"
        port = 1111
        """
    )
    config = load_config(["--config", str(config_file), "--telnet-port", "2222"])
    assert config.telnet.port == 2222
    assert config.telnet.host == "127.0.0.1"  # untouched by CLI, still from file


def test_toml_node_table_overrides_defaults(tmp_path):
    config_file = tmp_path / "netbbs.toml"
    config_file.write_text(
        """
        [node]
        identity_dir = "custom-identity"
        name = "roanoke"
        """
    )
    config = load_config(["--config", str(config_file)])
    assert config.identity_dir == Path("custom-identity")
    assert config.node_name == "roanoke"


def test_toml_unknown_node_key_raises_config_error(tmp_path):
    config_file = tmp_path / "netbbs.toml"
    config_file.write_text("[node]\nbogus = 1\n")
    with pytest.raises(ConfigError, match="unknown setting"):
        load_config(["--config", str(config_file)])


def test_toml_unknown_section_raises_config_error(tmp_path):
    config_file = tmp_path / "netbbs.toml"
    config_file.write_text("[bogus]\nvalue = 1\n")
    with pytest.raises(ConfigError, match="unknown section"):
        load_config(["--config", str(config_file)])


def test_toml_unknown_throttle_key_raises_config_error(tmp_path):
    config_file = tmp_path / "netbbs.toml"
    config_file.write_text("[throttle]\nnot_a_real_setting = 1\n")
    with pytest.raises(ConfigError, match="unknown setting"):
        load_config(["--config", str(config_file)])


def test_toml_malformed_syntax_raises_config_error(tmp_path):
    config_file = tmp_path / "netbbs.toml"
    config_file.write_text("this is not [valid toml")
    with pytest.raises(ConfigError, match="not valid TOML"):
        load_config(["--config", str(config_file)])


def test_loaded_config_is_validated_end_to_end(tmp_path):
    """load_config itself must reject an invalid combination, not just
    expose validate() for the caller to remember to call."""
    config_file = tmp_path / "netbbs.toml"
    config_file.write_text("[ssh]\nenabled = false\n")
    with pytest.raises(ConfigError, match="no transport is enabled"):
        load_config(["--config", str(config_file), "--disable-telnet", "--disable-web"])


# -- Link config (design doc §11/§12) -----------------------------------------


def test_a_silent_link_table_with_bad_values_still_loads(tmp_path):
    """Code review (PR #267): a stray [link] table that loaded before
    `enabled` became tri-state must keep loading -- the Link checks run at
    startup only if Link actually resolves to enabled."""
    from netbbs.net.nodeconfig import ConfigError, load_config

    config_file = tmp_path / "netbbs.toml"
    config_file.write_text("[ssh]\nenabled = true\n[link]\nsync_interval_seconds = 0\n")
    config = load_config(["--config", str(config_file)])
    assert config.link.enabled is None
    with pytest.raises(ConfigError, match="sync_interval_seconds"):
        config.validate_link()
    config_file.write_text("[ssh]\nenabled = true\n[link]\nenabled = true\nsync_interval_seconds = 0\n")
    with pytest.raises(ConfigError, match="sync_interval_seconds"):
        load_config(["--config", str(config_file)])


def test_default_link_config_is_unset_and_outgoing_only():
    # Design doc §16, issue #219: a silent config is `None` (deferred to
    # the SysOp's participation decision at startup), not `False`.
    config = NodeConfig()
    assert config.link.enabled is None
    assert config.link.outgoing_only is True


def test_link_alone_does_not_satisfy_no_transport_enabled_check():
    """Link is a machine-to-machine peer listener, not something a user
    connects to -- validate()'s "no transport is enabled" check (about
    interactive transports) must not be satisfied by Link alone."""
    config = NodeConfig(
        telnet=TransportConfig(False, "127.0.0.1", 2323),
        ssh=TransportConfig(False, "0.0.0.0", 2222),
        web=TransportConfig(False, "127.0.0.1", 8080),
        link=LinkConfig(enabled=True, host="127.0.0.1", port=7862),
    )
    with pytest.raises(ConfigError, match="no transport is enabled"):
        config.validate()


@pytest.mark.parametrize("port", [0, -1, 65536, 100000])
def test_link_invalid_port_fails_validation(port):
    config = NodeConfig(link=LinkConfig(enabled=True, host="127.0.0.1", port=port))
    with pytest.raises(ConfigError, match="link.port"):
        config.validate()


@pytest.mark.parametrize("port", [0, -1, 65536, 100000])
def test_link_invalid_realtime_port_fails_validation(port):
    config = NodeConfig(link=LinkConfig(enabled=True, host="127.0.0.1", port=7862, realtime_port=port))
    with pytest.raises(ConfigError, match="link.realtime_port"):
        config.validate()


def test_link_realtime_port_colliding_with_port_fails_validation():
    config = NodeConfig(link=LinkConfig(enabled=True, host="127.0.0.1", port=7862, realtime_port=7862))
    with pytest.raises(ConfigError, match="realtime_port must differ from link.port"):
        config.validate()


def test_link_realtime_port_defaults_avoid_the_two_node_quickstarts_own_ports():
    """Neither a fixed constant nor `port + 1` is safe here -- both
    collide with this exact deployment pattern (the README's own
    two-node quickstart: sequential HTTP ports 7862/7863) the moment an
    operator upgrades without ever hearing about the new setting."""
    from netbbs.net.nodeconfig import effective_realtime_port

    node_a = LinkConfig(enabled=True, host="127.0.0.1", port=7862)
    node_b = LinkConfig(enabled=True, host="127.0.0.1", port=7863)
    realtime_a = effective_realtime_port(node_a)
    realtime_b = effective_realtime_port(node_b)
    assert len({node_a.port, node_b.port, realtime_a, realtime_b}) == 4  # all four ports distinct
    NodeConfig(link=node_a).validate()  # must not raise
    NodeConfig(link=node_b).validate()  # must not raise


def test_link_full_peer_with_invalid_realtime_advertised_port_fails_validation():
    config = NodeConfig(
        link=LinkConfig(
            enabled=True, host="0.0.0.0", port=7862, outgoing_only=False,
            advertised_host="203.0.113.5", realtime_advertised_port=99999,
        )
    )
    with pytest.raises(ConfigError, match="realtime_advertised_port"):
        config.validate()


def test_link_empty_host_fails_validation():
    config = NodeConfig(link=LinkConfig(enabled=True, host="", port=7862))
    with pytest.raises(ConfigError, match="link.host"):
        config.validate()


def test_link_disabled_skips_all_link_validation():
    """An invalid port/host on a *disabled* Link config must not block
    an otherwise-valid node from starting -- same "only validate what's
    actually enabled" shape telnet/ssh/web already follow."""
    config = NodeConfig(link=LinkConfig(enabled=False, host="", port=-1))
    config.validate()  # must not raise


def test_link_full_peer_without_advertised_host_fails_validation():
    config = NodeConfig(
        link=LinkConfig(enabled=True, host="0.0.0.0", port=7862, outgoing_only=False)
    )
    with pytest.raises(ConfigError, match="advertised_host"):
        config.validate()


def test_link_full_peer_with_invalid_advertised_port_fails_validation():
    config = NodeConfig(
        link=LinkConfig(
            enabled=True, host="0.0.0.0", port=7862, outgoing_only=False,
            advertised_host="203.0.113.5", advertised_port=99999,
        )
    )
    with pytest.raises(ConfigError, match="advertised_port"):
        config.validate()


def test_link_full_peer_with_valid_advertised_host_passes_validation():
    config = NodeConfig(
        link=LinkConfig(
            enabled=True, host="0.0.0.0", port=7862, outgoing_only=False,
            advertised_host="203.0.113.5",
        )
    )
    config.validate()  # must not raise


def test_link_outgoing_only_needs_no_advertised_host():
    config = NodeConfig(link=LinkConfig(enabled=True, host="127.0.0.1", port=7862, outgoing_only=True))
    config.validate()  # must not raise


def test_link_full_peer_produces_a_warning():
    config = NodeConfig(
        link=LinkConfig(
            enabled=True, host="0.0.0.0", port=7862, outgoing_only=False,
            advertised_host="203.0.113.5",
        )
    )
    warnings = config.describe_insecure_bindings()
    assert len(warnings) == 1
    assert "full peer" in warnings[0]
    assert "203.0.113.5" in warnings[0]


def test_link_outgoing_only_produces_no_warning():
    config = NodeConfig(link=LinkConfig(enabled=True, host="127.0.0.1", port=7862, outgoing_only=True))
    assert config.describe_insecure_bindings() == []


def test_link_disabled_produces_no_warning():
    config = NodeConfig(link=LinkConfig(enabled=False, host="0.0.0.0", port=7862, outgoing_only=False))
    assert config.describe_insecure_bindings() == []


def test_cli_can_enable_link_and_set_host_port():
    config = load_config(
        ["--enable-telnet", "--enable-link", "--link-host", "0.0.0.0", "--link-port", "7000"]
    )
    assert config.link.enabled is True
    assert config.link.host == "0.0.0.0"
    assert config.link.port == 7000


def test_cli_can_set_link_realtime_ports():
    config = load_config(
        [
            "--enable-telnet", "--enable-link", "--link-realtime-port", "7900",
            "--link-realtime-advertised-port", "7901",
        ]
    )
    assert config.link.realtime_port == 7900
    assert config.link.realtime_advertised_port == 7901


def test_cli_link_full_peer_flag_and_advertised_address():
    config = load_config(
        [
            "--enable-telnet", "--enable-link", "--link-full-peer",
            "--link-advertised-host", "203.0.113.5", "--link-advertised-port", "7001",
        ]
    )
    assert config.link.outgoing_only is False
    assert config.link.advertised_host == "203.0.113.5"
    assert config.link.advertised_port == 7001


def test_cli_link_outgoing_only_flag():
    config = load_config(["--enable-telnet", "--enable-link", "--link-outgoing-only"])
    assert config.link.outgoing_only is True


def test_toml_link_table_overrides_defaults(tmp_path):
    config_file = tmp_path / "netbbs.toml"
    config_file.write_text(
        """
        [telnet]
        enabled = true

        [link]
        enabled = true
        host = "0.0.0.0"
        port = 7862
        outgoing_only = false
        advertised_host = "203.0.113.5"
        advertised_port = 7001
        """
    )
    config = load_config(["--config", str(config_file)])
    assert config.link == LinkConfig(
        enabled=True, host="0.0.0.0", port=7862, outgoing_only=False,
        advertised_host="203.0.113.5", advertised_port=7001,
    )


def test_toml_unknown_link_key_raises_config_error(tmp_path):
    config_file = tmp_path / "netbbs.toml"
    config_file.write_text("[telnet]\nenabled = true\n\n[link]\nbogus = 1\n")
    with pytest.raises(ConfigError, match="unknown setting"):
        load_config(["--config", str(config_file)])


def test_cli_overrides_toml_link_settings(tmp_path):
    config_file = tmp_path / "netbbs.toml"
    config_file.write_text(
        """
        [telnet]
        enabled = true

        [link]
        enabled = true
        port = 1111
        """
    )
    config = load_config(["--config", str(config_file), "--link-port", "2222"])
    assert config.link.port == 2222
    assert config.link.enabled is True  # untouched by CLI, still from file


# -- Link seeds / sync interval (design doc §12) ------------------------------


def test_default_link_config_has_no_seeds():
    config = NodeConfig()
    assert config.link.seeds == []
    assert config.link.sync_interval_seconds == 300.0


def test_link_seed_with_empty_entry_fails_validation():
    config = NodeConfig(link=LinkConfig(enabled=True, host="127.0.0.1", port=7862, seeds=["", "http://x"]))
    with pytest.raises(ConfigError, match="link.seeds"):
        config.validate()


def test_link_nonpositive_sync_interval_fails_validation():
    config = NodeConfig(
        link=LinkConfig(enabled=True, host="127.0.0.1", port=7862, sync_interval_seconds=0)
    )
    with pytest.raises(ConfigError, match="link.sync_interval_seconds"):
        config.validate()


def test_link_disabled_skips_seed_and_sync_interval_validation():
    config = NodeConfig(
        link=LinkConfig(enabled=False, host="127.0.0.1", port=7862, seeds=[""], sync_interval_seconds=-1)
    )
    config.validate()  # must not raise -- disabled means unvalidated, same as host/port


def test_cli_can_add_link_seeds():
    config = load_config(
        ["--enable-telnet", "--enable-link", "--link-seed", "http://a:7862", "--link-seed", "http://b:7862"]
    )
    assert config.link.seeds == ["http://a:7862", "http://b:7862"]


def test_cli_can_set_link_sync_interval():
    config = load_config(["--enable-telnet", "--enable-link", "--link-sync-interval-seconds", "42"])
    assert config.link.sync_interval_seconds == 42.0


def test_toml_link_seeds_and_sync_interval(tmp_path):
    config_file = tmp_path / "netbbs.toml"
    config_file.write_text(
        """
        [telnet]
        enabled = true

        [link]
        enabled = true
        seeds = ["http://a:7862", "http://b:7862"]
        sync_interval_seconds = 42
        """
    )
    config = load_config(["--config", str(config_file)])
    assert config.link.seeds == ["http://a:7862", "http://b:7862"]
    assert config.link.sync_interval_seconds == 42.0


def test_toml_link_seeds_must_be_a_list_of_strings(tmp_path):
    config_file = tmp_path / "netbbs.toml"
    config_file.write_text("[telnet]\nenabled = true\n\n[link]\nseeds = [1, 2]\n")
    with pytest.raises(ConfigError, match=r"\[link\] seeds must be a list of strings"):
        load_config(["--config", str(config_file)])


def test_cli_link_seed_replaces_toml_seeds_entirely(tmp_path):
    """CLI --link-seed replaces the file's [link] seeds list wholesale,
    matching every other setting's "CLI wins, full override" behavior
    in this module -- not merged/appended."""
    config_file = tmp_path / "netbbs.toml"
    config_file.write_text(
        """
        [telnet]
        enabled = true

        [link]
        enabled = true
        seeds = ["http://from-file:7862"]
        """
    )
    config = load_config(["--config", str(config_file), "--link-seed", "http://from-cli:7862"])
    assert config.link.seeds == ["http://from-cli:7862"]


# -- relay-serving opt-out + resource cap (design doc §12, issue #58) --------


def test_default_link_config_serves_as_a_relay_with_a_default_cap():
    config = NodeConfig()
    assert config.link.relay_serving_enabled is True
    assert config.link.max_relay_clients == 20


def test_link_nonpositive_max_relay_clients_fails_validation():
    config = NodeConfig(
        link=LinkConfig(enabled=True, host="127.0.0.1", port=7862, max_relay_clients=0)
    )
    with pytest.raises(ConfigError, match="link.max_relay_clients"):
        config.validate()


def test_link_disabled_skips_max_relay_clients_validation():
    config = NodeConfig(
        link=LinkConfig(enabled=False, host="127.0.0.1", port=7862, max_relay_clients=-1)
    )
    config.validate()  # must not raise -- disabled means unvalidated, same as host/port


def test_cli_can_disable_relay_serving():
    config = load_config(["--enable-telnet", "--enable-link", "--link-no-relay-serving"])
    assert config.link.relay_serving_enabled is False


def test_cli_can_explicitly_enable_relay_serving():
    config = load_config(["--enable-telnet", "--enable-link", "--link-relay-serving"])
    assert config.link.relay_serving_enabled is True


def test_cli_can_set_max_relay_clients():
    config = load_config(["--enable-telnet", "--enable-link", "--link-max-relay-clients", "5"])
    assert config.link.max_relay_clients == 5


def test_toml_relay_serving_and_max_relay_clients(tmp_path):
    config_file = tmp_path / "netbbs.toml"
    config_file.write_text(
        """
        [telnet]
        enabled = true

        [link]
        enabled = true
        relay_serving_enabled = false
        max_relay_clients = 7
        """
    )
    config = load_config(["--config", str(config_file)])
    assert config.link.relay_serving_enabled is False
    assert config.link.max_relay_clients == 7


def test_cli_overrides_toml_relay_serving(tmp_path):
    config_file = tmp_path / "netbbs.toml"
    config_file.write_text(
        """
        [telnet]
        enabled = true

        [link]
        enabled = true
        relay_serving_enabled = true
        """
    )
    config = load_config(["--config", str(config_file), "--link-no-relay-serving"])
    assert config.link.relay_serving_enabled is False


# -- quotas (design doc §13.9, issue #60's third operational slice) --------


def test_default_link_config_has_safe_quota_defaults():
    config = NodeConfig()
    assert config.link.max_peers == 1000
    assert config.link.max_carried_boards == 500
    assert config.link.request_rate_capacity == 20.0
    assert config.link.request_rate_refill_per_minute == 60.0
    assert config.link.request_rate_max_tracked_sources == 10_000


@pytest.mark.parametrize(
    "field_name", [
        "max_peers", "request_rate_capacity",
        "request_rate_refill_per_minute", "request_rate_max_tracked_sources",
    ],
)
def test_link_nonpositive_quota_field_fails_validation(field_name):
    config = NodeConfig(
        link=LinkConfig(enabled=True, host="127.0.0.1", port=7862, **{field_name: 0})
    )
    with pytest.raises(ConfigError, match=f"link.{field_name}"):
        config.validate()


_CARRY_CAPS = ["max_carried_boards", "max_carried_channels", "max_carried_file_areas"]


@pytest.mark.parametrize("field_name", _CARRY_CAPS)
def test_a_carry_cap_of_zero_is_a_curated_node_and_starts(field_name):
    """Issue #683: a cap bounds automatic intake only, so 0 means "offer
    everything new, carry nothing unasked" -- which the SysOp Handbook tells
    a SysOp to set. Refusing it at startup made that advice stop the node."""
    config = NodeConfig(
        link=LinkConfig(enabled=True, host="127.0.0.1", port=7862, **{field_name: 0})
    )
    config.validate()


@pytest.mark.parametrize("value", [-1, float("inf"), float("nan")])
@pytest.mark.parametrize("field_name", _CARRY_CAPS)
def test_a_negative_or_unbounded_carry_cap_fails_validation(field_name, value):
    config = NodeConfig(
        link=LinkConfig(enabled=True, host="127.0.0.1", port=7862, **{field_name: value})
    )
    with pytest.raises(ConfigError, match=f"link.{field_name}"):
        config.validate()


def test_cli_can_set_quota_fields():
    config = load_config([
        "--enable-telnet", "--enable-link",
        "--link-max-peers", "50",
        "--link-max-carried-boards", "25",
        "--link-request-rate-capacity", "5",
        "--link-request-rate-refill-per-minute", "10",
        "--link-request-rate-max-tracked-sources", "100",
    ])
    assert config.link.max_peers == 50
    assert config.link.max_carried_boards == 25
    assert config.link.request_rate_capacity == 5
    assert config.link.request_rate_refill_per_minute == 10
    assert config.link.request_rate_max_tracked_sources == 100


def test_toml_quota_fields(tmp_path):
    config_file = tmp_path / "netbbs.toml"
    config_file.write_text(
        """
        [telnet]
        enabled = true

        [link]
        enabled = true
        max_peers = 50
        max_carried_boards = 25
        request_rate_capacity = 5.0
        request_rate_refill_per_minute = 10.0
        request_rate_max_tracked_sources = 100
        """
    )
    config = load_config(["--config", str(config_file)])
    assert config.link.max_peers == 50
    assert config.link.max_carried_boards == 25
    assert config.link.request_rate_capacity == 5.0
    assert config.link.request_rate_refill_per_minute == 10.0
    assert config.link.request_rate_max_tracked_sources == 100


# -- diagnostic log (design doc §13.11, issue #60's remaining pieces) -------


def test_default_link_config_has_safe_diagnostic_log_defaults():
    config = NodeConfig()
    assert config.link.diagnostic_log_max_age_days == 30
    assert config.link.diagnostic_log_max_rows == 5_000


@pytest.mark.parametrize("field_name", ["diagnostic_log_max_age_days", "diagnostic_log_max_rows"])
def test_link_nonpositive_diagnostic_log_field_fails_validation(field_name):
    config = NodeConfig(
        link=LinkConfig(enabled=True, host="127.0.0.1", port=7862, **{field_name: 0})
    )
    with pytest.raises(ConfigError, match=f"link.{field_name}"):
        config.validate()


def test_cli_can_set_diagnostic_log_fields():
    config = load_config([
        "--enable-telnet", "--enable-link",
        "--link-diagnostic-log-max-age-days", "7",
        "--link-diagnostic-log-max-rows", "500",
    ])
    assert config.link.diagnostic_log_max_age_days == 7
    assert config.link.diagnostic_log_max_rows == 500


def test_toml_diagnostic_log_fields(tmp_path):
    config_file = tmp_path / "netbbs.toml"
    config_file.write_text(
        """
        [telnet]
        enabled = true

        [link]
        enabled = true
        diagnostic_log_max_age_days = 7
        diagnostic_log_max_rows = 500
        """
    )
    config = load_config(["--config", str(config_file)])
    assert config.link.diagnostic_log_max_age_days == 7
    assert config.link.diagnostic_log_max_rows == 500


# -- --version (issue #82) ---------------------------------------------------


def test_version_flag_prints_release_and_schema_version_and_exits(capsys):
    from netbbs import __version__
    from netbbs.storage.migrations import MIGRATIONS

    with pytest.raises(SystemExit) as excinfo:
        load_config(["--version"])
    assert excinfo.value.code == 0

    output = capsys.readouterr().out
    assert __version__ in output
    assert f"schema version {len(MIGRATIONS)}" in output


def test_live_relay_bounds_load_from_toml_and_default_sensibly(tmp_path):
    """Issue #168 (design doc §16 Decision 2): the five live-relay bounds are
    ordinary [link] settings with the documented defaults, validated
    positive like every other Link quota."""
    from netbbs.net.nodeconfig import ConfigError, LinkConfig, NodeConfig, load_config

    defaults = LinkConfig()
    assert (defaults.live_relay_max_concurrent_pairs, defaults.live_relay_max_pending_rendezvous) == (8, 32)
    assert defaults.live_relay_rendezvous_timeout_seconds == 30.0
    assert defaults.live_relay_idle_timeout_seconds == 120.0
    assert defaults.live_relay_max_bytes_per_second == 65_536
    config_file = tmp_path / "netbbs.toml"
    config_file.write_text(
        "[ssh]\nenabled = true\n[link]\nenabled = true\nlive_relay_max_concurrent_pairs = 2\n"
        "live_relay_idle_timeout_seconds = 5\n"
    )
    config = load_config(["--config", str(config_file)])
    assert config.link.live_relay_max_concurrent_pairs == 2
    assert config.link.live_relay_idle_timeout_seconds == 5.0
    with pytest.raises(ConfigError, match="live_relay_max_concurrent_pairs"):
        NodeConfig(link=LinkConfig(enabled=True, host="127.0.0.1", port=7862, live_relay_max_concurrent_pairs=0)).validate()


@pytest.mark.parametrize("value", ["inf", "nan"])
def test_non_finite_relay_timeouts_are_rejected(tmp_path, value):
    """Codex review (PR #269): TOML accepts inf/nan; neither is a bound."""
    from netbbs.net.nodeconfig import ConfigError, load_config

    config_file = tmp_path / "netbbs.toml"
    config_file.write_text(
        "[ssh]\nenabled = true\n[link]\nenabled = true\n"
        f"live_relay_rendezvous_timeout_seconds = {value}\n"
    )
    with pytest.raises(ConfigError, match="live_relay_rendezvous_timeout_seconds"):
        load_config(["--config", str(config_file)])


def test_a_public_url_without_a_scheme_is_refused():
    """Codex review of #482, unaddressed at merge. This value is handed
    to callers as the base of a transfer link, so a scheme-less or
    authority-less string does not fail at load -- it fails in somebody's
    browser, resolved against whatever page they were on, or reaches a
    terminal caller as a URL identifying nothing."""
    from netbbs.net.nodeconfig import ConfigError, NodeConfig, TransportConfig

    def web_config(public_url):
        return NodeConfig(
            web=TransportConfig(enabled=True, host="127.0.0.1", port=8080, public_url=public_url)
        )

    for bad in ("netbbs.example.org", "//netbbs.example.org", "ftp://netbbs.example.org", "https://"):
        with pytest.raises(ConfigError, match="public_url"):
            web_config(bad).validate()

    for good in ("http://netbbs.example.org", "https://netbbs.example.org:8443/bbs"):
        web_config(good).validate()


def test_a_non_string_public_url_is_refused(tmp_path):
    """The same value arriving from TOML as a number or a table used to
    be coerced with `str()` and accepted."""
    from netbbs.net.nodeconfig import ConfigError, load_config

    path = tmp_path / "netbbs.toml"
    path.write_text("[web]\nenabled = true\npublic_url = 8080\n", encoding="utf-8")
    with pytest.raises(ConfigError, match="public_url"):
        load_config(["--config", str(path)])


def test_a_public_url_that_cannot_be_parsed_is_a_config_error():
    """Codex review of #508: `urlparse` raises on some malformed
    authorities, so the check meant to turn an operator typo into a clear
    diagnostic could itself escape as a traceback past `main`'s
    `ConfigError` handler."""
    from netbbs.net.nodeconfig import ConfigError, NodeConfig, TransportConfig

    config = NodeConfig(
        web=TransportConfig(enabled=True, host="127.0.0.1", port=8080, public_url="http://[")
    )
    with pytest.raises(ConfigError, match="public_url"):
        config.validate()


def test_a_public_url_with_a_query_or_fragment_is_refused():
    """Codex review of #508: a transfer link is this value with
    `/transfer/<token>` appended, so a query puts the token in the wrong
    place and a fragment never reaches the server -- every printed link
    fails, silently. A path prefix stays supported: that is how a node
    behind a reverse-proxy subpath is reached."""
    from netbbs.net.nodeconfig import ConfigError, NodeConfig, TransportConfig

    def web_config(public_url):
        return NodeConfig(
            web=TransportConfig(enabled=True, host="127.0.0.1", port=8080, public_url=public_url)
        )

    # The bare delimiters parse to an *empty* component, so a truthiness
    # test on `parsed.query` / `parsed.fragment` accepts them while the
    # appended token still lands in the query or the fragment.
    for bad in (
        "https://bbs.example.org?proxy=1",
        "https://bbs.example.org#web",
        "https://bbs.example.org?",
        "https://bbs.example.org#",
    ):
        with pytest.raises(ConfigError, match="query or fragment"):
            web_config(bad).validate()

    # A subpath is legitimate and must keep working.
    web_config("https://bbs.example.org/bbs").validate()


def test_a_public_url_without_a_host_is_refused():
    """Codex review of #508: `https://:8443` and `http://@` parse with a
    truthy `netloc` and no host at all, so the scheme/netloc check passes
    them and the node prints links nothing can resolve."""
    from netbbs.net.nodeconfig import ConfigError, NodeConfig, TransportConfig

    def web_config(public_url):
        return NodeConfig(
            web=TransportConfig(enabled=True, host="127.0.0.1", port=8080, public_url=public_url)
        )

    for bad in ("https://:8443", "http://@"):
        with pytest.raises(ConfigError, match="public_url"):
            web_config(bad).validate()

    web_config("https://bbs.example.org:8443").validate()


def test_a_public_url_containing_whitespace_is_refused():
    """Codex review of #508: whitespace cannot be caught through the
    parse. `urlparse` keeps a trailing space in `hostname` (so the
    presence check passes) and silently *drops* a trailing tab (so the
    parse looks perfect), while the stored string -- the one `url_for`
    concatenates -- carries it either way."""
    from netbbs.net.nodeconfig import ConfigError, NodeConfig, TransportConfig

    def web_config(public_url):
        return NodeConfig(
            web=TransportConfig(enabled=True, host="127.0.0.1", port=8080, public_url=public_url)
        )

    for bad in (
        "https://bbs.example.org ",
        " https://bbs.example.org",
        "https://bbs.example.org\t",
        "https://bbs example.org",
    ):
        with pytest.raises(ConfigError, match="whitespace"):
            web_config(bad).validate()


def test_surrounding_whitespace_in_public_url_is_stripped_at_load(tmp_path):
    """A trailing space in hand-edited TOML is invisible and never
    intended, so it is corrected rather than rejected (Codex review of
    #508). Trailing slashes were already stripped here; whitespace has to
    go first, or the slash strip runs against the space."""
    from netbbs.net.nodeconfig import load_config

    path = tmp_path / "netbbs.toml"
    path.write_text(
        '[web]\nenabled = true\npublic_url = "  https://bbs.example.org/  "\n', encoding="utf-8"
    )
    config = load_config(["--config", str(path)])
    assert config.web.public_url == "https://bbs.example.org"


def test_a_public_url_with_a_path_parameter_is_accepted():
    """Codex review of #508: rejecting `parsed.params` refused
    `/bbs;tenant=foo` while accepting the equivalent `/a;x/b`, whose
    semicolon `urlparse` happens to leave in `path`. A semicolon never
    breaks the append, so neither is a reason to refuse a node's
    configuration."""
    from netbbs.net.nodeconfig import NodeConfig, TransportConfig

    for good in ("https://bbs.example.org/bbs;tenant=foo", "https://bbs.example.org/a;x/b"):
        NodeConfig(
            web=TransportConfig(enabled=True, host="127.0.0.1", port=8080, public_url=good)
        ).validate()


def test_a_public_url_with_an_unusable_port_is_refused():
    """Codex review of #508: `urlparse` accepts `:abc` and `:99999` and
    only raises when the port is *read*, so a check that never reads it
    lets both through to a link nobody can open."""
    from netbbs.net.nodeconfig import ConfigError, NodeConfig, TransportConfig

    def web_config(public_url):
        return NodeConfig(
            web=TransportConfig(enabled=True, host="127.0.0.1", port=8080, public_url=public_url)
        )

    for bad in ("https://bbs.example.org:abc", "https://bbs.example.org:99999"):
        with pytest.raises(ConfigError, match="public_url"):
            web_config(bad).validate()

    web_config("https://bbs.example.org:8443").validate()


# -- [managed_dns] (issue #583) ----------------------------------------------


def test_the_managed_dns_service_url_is_unset_by_default():
    """An ordinary node configures nothing here and reaches the
    project's own instance through `netbbs.managed_dns.state.
    DEFAULT_SERVICE_URL`."""
    assert NodeConfig().managed_dns.service_url is None


def test_a_managed_dns_service_url_is_read_from_the_config_file(tmp_path):
    path = tmp_path / "netbbs.toml"
    path.write_text(
        '[managed_dns]\nservice_url = "https://dns.example.org"\n', encoding="utf-8"
    )

    config = load_config(["--config", str(path)])

    assert config.managed_dns.service_url == "https://dns.example.org"


def test_surrounding_whitespace_and_a_trailing_slash_are_stripped_at_load(tmp_path):
    """`netbbs.managed_dns.client` appends `/register` and friends to
    this value, so a trailing slash would dial `//register`."""
    path = tmp_path / "netbbs.toml"
    path.write_text(
        '[managed_dns]\nservice_url = "  https://dns.example.org/  "\n', encoding="utf-8"
    )

    config = load_config(["--config", str(path)])

    assert config.managed_dns.service_url == "https://dns.example.org"


def test_the_cli_service_url_overrides_the_config_file(tmp_path):
    path = tmp_path / "netbbs.toml"
    path.write_text(
        '[managed_dns]\nservice_url = "https://dns.example.org"\n', encoding="utf-8"
    )

    config = load_config(
        ["--config", str(path), "--managed-dns-service-url", "http://127.0.0.1:8099/"]
    )

    assert config.managed_dns.service_url == "http://127.0.0.1:8099"


def test_an_unknown_managed_dns_setting_is_refused(tmp_path):
    path = tmp_path / "netbbs.toml"
    path.write_text('[managed_dns]\nservice_ur = "https://dns.example.org"\n', encoding="utf-8")

    with pytest.raises(ConfigError, match="unknown setting"):
        load_config(["--config", str(path)])


def test_a_non_string_managed_dns_service_url_is_refused(tmp_path):
    path = tmp_path / "netbbs.toml"
    path.write_text("[managed_dns]\nservice_url = 8080\n", encoding="utf-8")

    with pytest.raises(ConfigError, match="service_url"):
        load_config(["--config", str(path)])


def test_an_unusable_managed_dns_service_url_is_refused():
    """The same checks `public_url` already carries, now shared: this
    value is concatenated with a path and dialed, so the same typos
    break it the same way."""
    from netbbs.net.nodeconfig import ManagedDnsConfig

    def config(service_url):
        return NodeConfig(managed_dns=ManagedDnsConfig(service_url=service_url))

    for bad in (
        "dns.example.org",
        "ftp://dns.example.org",
        "https://:8443",
        "http://[",
        "https://dns.example.org:99999",
        "https://dns.example.org?a=1",
        "https://dns.example.org#x",
        "https://dns example.org",
    ):
        with pytest.raises(ConfigError, match="managed_dns.service_url"):
            config(bad).validate()

    config("https://dns.example.org").validate()
    config("https://dns.example.org:8443/managed").validate()


def test_a_remote_managed_dns_service_url_must_be_https():
    """Codex review of PR #587. Unlike `public_url`, this value carries
    a secret: every registration, heartbeat, rename and release presents
    the node's managed-DNS bearer credential, and whoever reads it off
    the wire can release or repoint that node's DNS record."""
    from netbbs.net.nodeconfig import ManagedDnsConfig

    def config(service_url):
        return NodeConfig(managed_dns=ManagedDnsConfig(service_url=service_url))

    with pytest.raises(ConfigError, match="https"):
        config("http://dns.example.org").validate()
    with pytest.raises(ConfigError, match="https"):
        # Not a literal loopback address, and `is_loopback_host` is
        # deliberately conservative about names it cannot resolve.
        config("http://dns.internal").validate()

    config("https://dns.example.org").validate()
    # The one honest exception: nothing leaves the machine, and it is how
    # `services.managed_dns` is developed against.
    for local in ("http://127.0.0.1:8099", "http://localhost:8099", "http://[::1]:8099"):
        config(local).validate()


def test_a_managed_dns_admin_token_is_read_from_the_config_file_only(tmp_path):
    """Design doc §16 Decision 4: the operator's bearer token for the
    service's `/admin/` routes. Stripped, blank means unset, and there
    is deliberately no command-line flag for a secret."""
    from netbbs.net.nodeconfig import load_config

    path = tmp_path / "netbbs.toml"
    path.write_text('[managed_dns]\nadmin_token = "  s3cret  "\n', encoding="utf-8")
    assert load_config(["--config", str(path)]).managed_dns.admin_token == "s3cret"

    path.write_text('[managed_dns]\nadmin_token = ""\n', encoding="utf-8")
    assert load_config(["--config", str(path)]).managed_dns.admin_token is None

    assert NodeConfig().managed_dns.admin_token is None

    path.write_text("[managed_dns]\nadmin_token = 42\n", encoding="utf-8")
    with pytest.raises(ConfigError, match="admin_token must be a string"):
        load_config(["--config", str(path)])

    with pytest.raises(SystemExit):
        load_config(["--managed-dns-admin-token", "x"])


def test_a_managed_dns_service_url_may_not_embed_credentials():
    """Codex review of PR #587. The node copies this address into its
    database and prints it in log lines and SysOp-facing diagnostics, so
    an embedded password would leak wherever those go -- and the refusal
    itself must not echo it back."""
    from netbbs.net.nodeconfig import ManagedDnsConfig

    def config(service_url):
        return NodeConfig(managed_dns=ManagedDnsConfig(service_url=service_url))

    for bad in (
        "https://user:hunter2@dns.example.org",
        "https://user@dns.example.org",
        # Also malformed some other way: the userinfo guard has to run
        # *before* the shared validator, which names what it rejected
        # (Codex review of PR #587).
        "https://user:hunter2@dns.example.org:abc",
        "https://user:hunter2@dns.example.org?a=1",
        "http://user:hunter2@dns.example.org",
        # Mistyped, so the userinfo lands in what `urlsplit` calls the
        # path rather than the authority. The guard is a bare "contains
        # @" precisely so spellings like this cannot slip past it.
        "https:////user:hunter2@dns.example.org",
        "https://dns.example.org/x@y",
    ):
        with pytest.raises(ConfigError) as caught:
            config(bad).validate()
        assert "'@'" in str(caught.value)
        assert "hunter2" not in str(caught.value)
        assert bad not in str(caught.value)

    # The escape hatch the message names, for the path segment the rule
    # costs.
    config("https://dns.example.org/tenant%40a").validate()


def test_web_trusted_proxies_are_read_and_normalized(tmp_path):
    """Issue #980: `[web] trusted_proxies`, off by default."""
    from netbbs.net.nodeconfig import load_config

    path = tmp_path / "netbbs.toml"
    path.write_text(
        '[web]\nenabled = true\ntrusted_proxies = ["127.0.0.1", "::1", "10.0.0.0/8"]\n',
        encoding="utf-8",
    )
    config = load_config(["--config", str(path)])
    assert config.web.trusted_proxies == ("127.0.0.1/32", "::1/128", "10.0.0.0/8")
    # A listener flag keeps them (it rebuilt the transport and used to drop
    # whatever it did not name).
    assert load_config(["--config", str(path), "--web-port", "9090"]).web.trusted_proxies \
        == ("127.0.0.1/32", "::1/128", "10.0.0.0/8")
    path.write_text("[web]\nenabled = true\n", encoding="utf-8")
    assert load_config(["--config", str(path)]).web.trusted_proxies == ()


@pytest.mark.parametrize(
    ("section", "value", "message"),
    [
        ("web", '"127.0.0.1"', "must be a list"),
        ("web", '["proxy.example.org"]', "not an IP address or network"),
        ("web", "[8080]", "must be a list of strings"),
        ("telnet", '["127.0.0.1"]', "unknown setting"),
        ("ssh", '["127.0.0.1"]', "unknown setting"),
    ],
)
def test_bad_trusted_proxies_are_refused(tmp_path, section, value, message):
    from netbbs.net.nodeconfig import ConfigError, load_config

    path = tmp_path / "netbbs.toml"
    path.write_text(f"[{section}]\ntrusted_proxies = {value}\n", encoding="utf-8")
    with pytest.raises(ConfigError, match=message):
        load_config(["--config", str(path)])


# -- every section is checked the same way (issue #1630) -----------------------

#: One key of each section with a value of the wrong type, and what the
#: message must say about the value and the type it wants.
_WRONG_TYPES = [
    ("database", "path", "5", "text in quotes), got 5"),
    ("node", "identity_dir", "true", "text in quotes), got true"),
    ("node", "name", "5", "text in quotes), got 5"),
    ("telnet", "enabled", '"false"', 'true or false, without quotes, got "false"'),
    ("ssh", "enabled", "0", "true or false, without quotes, got 0"),
    ("ssh", "port", '"abc"', 'a whole number, without quotes, got "abc"'),
    ("ssh", "port", "true", "a whole number, without quotes, got true"),
    ("ssh", "host", "{a = 1}", "text in quotes), got a section"),
    ("web", "port", "8080.5", "a whole number, without quotes, got 8080.5"),
    ("web", "public_url", "[1]", "text in quotes), got [1]"),
    ("link", "enabled", '"false"', 'true or false, without quotes, got "false"'),
    ("link", "outgoing_only", '"false"', 'true or false, without quotes, got "false"'),
    ("link", "advertised_port", '"7862"', 'a whole number, without quotes, got "7862"'),
    ("link", "max_peers", "1" + "0" * 400, "a whole number, without quotes, got 1"),
    ("link", "seeds", '"http://a:7862"', 'a list of strings (each in quotes, all inside square brackets), got "http'),
    ("throttle", "global_capacity", '"100"', 'a number, without quotes, got "100"'),
    ("throttle", "max_tracked_keys", "1.5", "a whole number, without quotes, got 1.5"),
    ("shutdown", "graceful_delay_seconds", '"60"', 'a number, without quotes, got "60"'),
    ("managed_dns", "service_url", "8080", "text in quotes), got 8080"),
    ("managed_dns", "admin_token", "8675309", "text in quotes), got (value not shown)"),
]

_SECTION_NAMES = ["database", "node", "telnet", "ssh", "web", "link", "throttle", "shutdown", "managed_dns"]


def _refusal(tmp_path, text: str) -> str:
    path = tmp_path / "netbbs.toml"
    path.write_text(text, encoding="utf-8")
    with pytest.raises(ConfigError) as caught:
        load_config(["--config", str(path)])
    return str(caught.value)


@pytest.mark.parametrize(("section", "key", "value", "expected"), _WRONG_TYPES)
def test_a_wrong_type_is_refused_in_every_section(tmp_path, section, key, value, expected):
    message = _refusal(tmp_path, f"[{section}]\n{key} = {value}\n")
    assert message.startswith(f"[{section}] {key} must be ")
    assert expected in message


@pytest.mark.parametrize("section", _SECTION_NAMES)
def test_an_unknown_key_is_refused_in_every_section(tmp_path, section):
    message = _refusal(tmp_path, f"[{section}]\nbogus = 1\n")
    shown = "(value not shown)" if section == "managed_dns" else "1"
    assert message.startswith(f"[{section}] bogus = {shown} is an unknown setting; this section takes ")


def test_the_tables_above_cover_every_section():
    from netbbs.net import nodeconfig

    assert set(_SECTION_NAMES) == set(nodeconfig._SECTIONS) == {row[0] for row in _WRONG_TYPES}


@pytest.mark.parametrize("section", _SECTION_NAMES)
def test_a_section_that_is_not_one_is_refused(tmp_path, section):
    assert f"[{section}] must be one section of settings, got true" in _refusal(tmp_path, f"{section} = true\n")
    assert f"[{section}] must be one section of settings" in _refusal(tmp_path, f"[[{section}]]\n")


def test_misspellings_are_named_with_what_was_meant(tmp_path):
    assert _refusal(tmp_path, '[database]\npaht = "x.db"\n') == (
        '[database] paht = "x.db" is an unknown setting; did you mean path?'
    )
    assert _refusal(tmp_path, "[telnett]\nenabled = false\n") == "unknown section [telnett]; did you mean [telnet]?"
    assert _refusal(tmp_path, "[[telnett]]\nenabled = false\n") == "unknown section [telnett]; did you mean [telnet]?"
    assert "port = 2323 is not in any section" in _refusal(tmp_path, "port = 2323\n[telnet]\nenabled = true\n")


def test_every_mistake_in_a_file_is_reported_at_once(tmp_path):
    message = _refusal(tmp_path, '[databse]\n[telnet]\nenabled = "no"\nprot = 1\n[shutdown]\ngraceful_delay_seconds = "x"\n')
    for part in ("[databse]", "[telnet] enabled", "[telnet] prot", "[shutdown] graceful_delay_seconds"):
        assert part in message


@pytest.mark.parametrize("text", [
    "[managed_dns]\nadmin_token = 8675309\n",
    "[managed_dns]\nadmin_token = [\"8675309\"]\n",
    '[managed_dns]\nadmn_tkn = "8675309"\n',
    '[node]\nadmin_token = "8675309"\n',
    'admin_token = "8675309"\n',
    '[[managed_dns]]\nadmin_token = "8675309"\n',
    'managed_dns = [[{admin_token = "8675309"}]]\n',
    '[managed_dns]\nservice_url = ["https://sysop:8675309@dns.example.org"]\n',
])
def test_a_secret_is_never_quoted_back(tmp_path, text):
    assert "8675309" not in _refusal(tmp_path, text)


@pytest.mark.parametrize("key", ["database.path", "node.identity_dir"])
def test_an_empty_path_is_refused(tmp_path, key):
    section, name = key.split(".")
    assert _refusal(tmp_path, f'[{section}]\n{name} = " "\n') == f'[{section}] {name} must name a path, got " "'


@pytest.mark.parametrize("key", ["throttle.login_deadline_seconds", "shutdown.graceful_delay_seconds"])
@pytest.mark.parametrize("value", ["inf", "nan", "0"])
def test_a_limit_must_be_a_finite_positive_number(tmp_path, key, value):
    section, name = key.split(".")
    assert f"{key} must be a finite number greater than 0" in _refusal(tmp_path, f"[{section}]\n{name} = {value}\n")


def test_a_whole_number_is_accepted_where_a_fraction_is_allowed(tmp_path):
    path = tmp_path / "netbbs.toml"
    path.write_text("[shutdown]\ngraceful_delay_seconds = 5\n[throttle]\nglobal_capacity = 50\n", encoding="utf-8")
    config = load_config(["--config", str(path)])
    assert config.shutdown.graceful_delay_seconds == 5.0 and config.throttle.global_capacity == 50.0


def _documented_configurations():
    """Every TOML block in the documentation, and the file
    `scripts/link_quickstart_smoke_test.py` starts its nodes with. Published
    release notes are history, and may show single lines without their
    section."""
    root = Path(__file__).resolve().parents[1]
    fence = re.compile(r"^([ \t]*)```toml[ \t]*\n(.*?)^[ \t]*```", re.MULTILINE | re.DOTALL)
    for folder in ("docs", "examples", "services", "web"):
        for path in sorted((root / folder).rglob("*.md")):
            if "release-notes" in path.name:
                continue
            text = path.read_text(encoding="utf-8")
            for match in fence.finditer(text):
                line = text.count("\n", 0, match.start()) + 1
                yield pytest.param(textwrap.dedent(match[2]), id=f"{path.name}:{line}")
    script = root / "scripts" / "link_quickstart_smoke_test.py"
    for node in ast.parse(script.read_text(encoding="utf-8")).body:
        name = getattr(node.targets[0], "id", "") if isinstance(node, ast.Assign) else ""
        if name.endswith("_TOML"):
            values = dict(label="A", telnet=2323, link=7862, realtime=7863, peer_link=7864)
            yield pytest.param(node.value.value.format(**values), id=name)


_DOCUMENTED = list(_documented_configurations())


def test_the_documented_configurations_are_found():
    names = " ".join(param.id for param in _DOCUMENTED)
    for source in ("SysOp-Handbook", "Developer-Handbook", "README.md", "NODE_TOML"):
        assert source in names


@pytest.mark.parametrize("text", _DOCUMENTED)
def test_every_documented_configuration_loads(tmp_path, text):
    path = tmp_path / "netbbs.toml"
    path.write_text(text, encoding="utf-8")
    load_config(["--config", str(path)])
