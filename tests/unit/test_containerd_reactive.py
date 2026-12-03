import pathlib
import os
import json
from subprocess import CalledProcessError, STDOUT
import unittest.mock as mock
from urllib.error import HTTPError
import yaml

from charmhelpers.core import unitdata, host
from charmhelpers.core.templating import render
from charmhelpers.fetch import import_key
from charms.reactive import is_state, set_state
from reactive import containerd
import tempfile
import pytest

import jinja2


@pytest.mark.parametrize(
    "version,config_version",
    [
        ((1, 2, 13), 1),
        ((1, 3, 0), 2),
        ((1, 7, 36), 2),
        ((2, 0, 0), 3),
    ],
)
def test_containerd_config_version(version, config_version):
    """Select the config version for the containerd version."""
    assert containerd._containerd_config_version(version) == config_version


@pytest.mark.parametrize(
    "version",
    [
        (0, 2, 0),
        (3, 0, 0),
    ],
)
def test_containerd_config_version_unsupported(version):
    """Reject unsupported containerd versions."""
    with pytest.raises(ValueError, match="not supported"):
        containerd._containerd_config_version(version)


@pytest.mark.parametrize(
    "auto,config_version,containerd_version,selected_version",
    [
        (False, "v1", (1, 7, 30), 1),
        (False, "v2", (1, 7, 30), 2),
        (False, "auto", (2, 2, 1), 3),
        (True, "v1", (2, 2, 1), 3),
        (True, "v2", (2, 2, 1), 3),
    ],
)
@mock.patch.object(containerd, "config")
@mock.patch.object(containerd, "is_state")
def test_resolve_config_version(is_state, config, auto, config_version, containerd_version, selected_version):
    """Use the configured version or select one automatically."""
    is_state.return_value = auto
    config.return_value.get.return_value = config_version

    assert containerd._resolve_config_version(containerd_version) == selected_version


@pytest.mark.parametrize(
    "config_version,version",
    [
        ("v1", (2, 0, 0)),
        ("v2", (1, 2, 13)),
        ("v2", (2, 0, 0)),
    ],
)
@mock.patch.object(containerd, "config")
@mock.patch.object(containerd, "is_state", return_value=False)
def test_resolve_config_version_incompatible(is_state, config, config_version, version):
    """Reject a config version incompatible with containerd."""
    config.return_value.get.return_value = config_version

    with pytest.raises(ValueError, match="incompatible"):
        containerd._resolve_config_version(version)


@mock.patch.object(containerd, "config")
@mock.patch.object(containerd, "is_state", return_value=False)
def test_resolve_config_version_invalid(is_state, config):
    """Reject an invalid configured version."""
    config.return_value.get.return_value = "invalid"
    with pytest.raises(ValueError, match="Invalid config_version"):
        containerd._resolve_config_version((2, 2, 1))


@pytest.mark.parametrize(
    "state,message",
    [
        ("upgrade.series.in-progress", "Series upgrade in progress"),
        ("containerd.config-version.unsupported", "Unsupported containerd config version"),
        ("containerd.custom-registries.invalid", "Invalid custom_registries"),
    ],
)
def test_charm_status_blocked(state, message):
    """Show a blocked status for a persistent error state."""
    is_state.side_effect = lambda flag: flag == state
    containerd.status.blocked.reset_mock()

    with mock.patch("reactive.containerd._check_containerd", return_value=False):
        containerd.charm_status()

    containerd.status.blocked.assert_called_once_with(message)


@mock.patch.object(containerd, "endpoint_from_flag")
@mock.patch.object(containerd, "ca_crt_path")
@mock.patch.object(containerd, "server_crt_path")
@mock.patch.object(containerd, "server_key_path")
def test_registry_relation(server_key_path, server_crt_path, ca_crt_path, endpoint_from_flag):
    """Verify writing to the registry db keyvalue store."""
    mock_registry = endpoint_from_flag.return_value
    mock_registry.registry_netloc = "http://registry.relation:5000"

    mock_registry.has_auth_basic.return_value = True
    mock_registry.basic_user = "user"
    mock_registry.basic_password = "password"

    mock_registry.has_tls.return_value = True

    ca_crt_path.__str__.return_value = "/path/to/ca"
    server_crt_path.__str__.return_value = "/path/to/crt"
    server_key_path.__str__.return_value = "/path/to/key"

    with mock.patch.object(containerd, "config_changed") as mock_config_changed:
        containerd.configure_registry()

    mock_config_changed.assert_called_once_with()
    set_registry_data = unitdata.kv().get("registry")
    assert set_registry_data == {
        "url": "http://registry.relation:5000",
        "host": "registry.relation:5000",
        "username": "user",
        "password": "password",
        "ca_file": None,
        "cert_file": None,
        "key_file": None,
        "insecure_skip_verify": None,
        "ca": "/path/to/ca",
        "cert": "/path/to/crt",
        "key": "/path/to/key",
    }


@pytest.mark.parametrize(
    "registry_errors",
    [
        ("", "Failed to decode json string"),
        ("{}", "custom_registries is not a list"),
        ("[1]", "registry #0 is not in object form"),
        ("[{}]", "registry #0 missing required field 'url'"),
        ('[{"url": 1}]', "registry #0 field url=1 is type int, not type str"),
        (
            '[{"url": "", "insecure_skip_verify": "FALSE"}]',
            "registry #0 field insecure_skip_verify=FALSE is type str, not type bool",
        ),
        (
            '[{"url": "", "why-am-i-here": "abc"}]',
            "registry #0 field why-am-i-here may not be specified",
        ),
        (
            '[{"url": "https://docker.io"}, {"url": "https://docker.io"}]',
            "registry #1 defines docker.io more than once",
        ),
        ("[]", None),
    ],
    ids=[
        "Invalid JSON",
        "Not a List",
        "List Item not an object",
        "Missing required field",
        "Non-stringly typed field",
        "Accidentally truthy",
        "Restricted field",
        "Duplicate host",
        "No errors",
    ],
)
def test_invalid_custom_registries(registry_errors):
    """Verify error status for invalid custom registries configurations."""
    registries, expected = registry_errors
    actual = containerd.invalid_custom_registries(registries)
    assert actual == expected


def test_registries_list():
    """Verify _registries_list resolves json to a list of objects, or returns default."""
    assert containerd._registries_list("[]") == []

    default = []
    assert containerd._registries_list("[{]", default) is default, "return default when invalid json"
    assert containerd._registries_list("{}", default) is default, "return default when valid json isn't a list"

    with pytest.raises(containerd.ValidationError) as ie:
        containerd._registries_list("[{]")
    assert "Failed to decode json string" in str(ie.value)

    with pytest.raises(containerd.ValidationError) as ie:
        containerd._registries_list("{}")
    assert "is not a list" in str(ie.value)


@pytest.mark.parametrize(
    "url,host,server",
    [
        (
            "http://registry.example:5000/",
            "registry.example:5000",
            "http://registry.example:5000/",
        ),
        (
            "https://registry.example:5000/prefix/",
            "registry.example:5000",
            "https://registry.example:5000/prefix/",
        ),
        (
            "http://mirror.example:5000",
            "registry.example:5000",
            "https://registry.example:5000",
        ),
    ],
)
def test_registry_server(url, host, server):
    """Return the registry URL or the fallback for a mirror."""
    registry = containerd.Registry(url=url, host=host)

    assert registry.server == server


@pytest.mark.parametrize(
    "url",
    [
        "registry.example:5000",
        "https://registry.example:5000",
        "https://registry.example:5000/docker.io",
        "registry.example:5000/docker.io",
    ],
)
def test_registry_url_host(url):
    """Return the registry host and port from URL variants."""
    registry = containerd.Registry(url=url)

    assert registry.url_host == "registry.example:5000"


def test_merge_custom_registries(tmp_path):
    """Verify merges of registries."""
    config = [
        {"url": "my.registry:port", "username": "user", "password": "pass"},
        {
            "url": "my.other.registry",
            "ca_file": "aGVsbG8gd29ybGQgY2EtZmlsZQ==",
            "key_file": "aGVsbG8gd29ybGQga2V5LWZpbGU=",
            "cert_file": "abc",  # invalid base64 is ignored
        },
    ]
    ctxs = containerd.merge_custom_registries(tmp_path, json.dumps(config), None)
    with open(os.path.join(tmp_path, "my.other.registry.ca")) as f:
        assert f.read() == "hello world ca-file"
    with open(os.path.join(tmp_path, "my.other.registry.key")) as f:
        assert f.read() == "hello world key-file"
    assert not os.path.exists(os.path.join(tmp_path, "my.other.registry.cert"))

    for ctx in ctxs:
        assert ctx.url, "url must be assigned"

    # Remove 'my.other.registry' from config
    new_config = [{"url": "my.registry:port", "username": "user", "password": "pass"}]
    ctxs = containerd.merge_custom_registries(tmp_path, json.dumps(new_config), json.dumps(config))
    assert not os.path.exists(os.path.join(tmp_path, "my.other.registry.ca"))
    assert not os.path.exists(os.path.join(tmp_path, "my.other.registry.key"))
    assert not os.path.exists(os.path.join(tmp_path, "my.other.registry.cert"))


@mock.patch.object(containerd, "update_custom_tls_config")
def test_merge_custom_registries_duplicate(update_custom_tls_config, tmp_path):
    """Reject duplicate relation and config registries."""
    unitdata.kv().set(
        "registry",
        {
            "url": "https://mirror.example",
            "host": "registry.example",
        },
    )
    registries = json.dumps([{"url": "https://registry.example"}])

    with pytest.raises(containerd.DuplicateError):
        containerd.merge_custom_registries(tmp_path, registries, None)

    update_custom_tls_config.assert_not_called()


def test_insert_registry_from_relation():
    """Add a relation registry."""
    relation_registry = {
        "url": "https://mirror.example",
        "host": "registry.example",
    }
    unitdata.kv().set("registry", relation_registry)
    registries = [containerd.Registry(url="https://other.example")]

    result = containerd._insert_registry_from_relation(registries)

    assert [registry.host for registry in result] == [
        "other.example",
        "registry.example",
    ]


def test_insert_registry_from_relation_duplicate():
    """Reject a duplicate relation registry."""
    relation_registry = {
        "url": "https://mirror.example",
        "host": "registry.example",
    }
    unitdata.kv().set("registry", relation_registry)
    registries = [containerd.Registry(url="https://registry.example")]

    with pytest.raises(containerd.DuplicateError):
        containerd._insert_registry_from_relation(registries)


@mock.patch.object(containerd, "render")
def test_render_registry_config(render, tmp_path):
    """Render and track registry hosts."""
    registry = containerd.Registry(
        url="https://mirror.example",
        host="registry.example",
    )

    containerd._render_registry_config(str(tmp_path), [registry])

    render.assert_called_once_with(
        "hosts.toml",
        str(tmp_path / "certs.d" / "registry.example" / "hosts.toml"),
        {"registry": registry},
    )
    assert unitdata.kv().get("registry-hosts") == ["registry.example"]


@pytest.mark.parametrize(
    "host",
    [
        "",
        ".",
        "..",
        "https://registry.example",
        "registry.example/",
        "registry.example/path",
    ],
)
@mock.patch.object(containerd, "render")
def test_render_registry_config_invalid_host(render, tmp_path, host):
    """Reject registry hosts that cannot be used by config v3."""
    registry = containerd.Registry(url="https://registry.example", host=host)

    with pytest.raises(containerd.ValidationError, match="not valid"):
        containerd._render_registry_config(str(tmp_path), [registry])

    render.assert_not_called()
    assert not (tmp_path / "certs.d").exists()


@mock.patch.object(containerd, "render")
def test_render_registry_config_stale(render, tmp_path):
    """Remove stale registry hosts."""
    stale_directory = tmp_path / "certs.d" / "stale.example"
    stale_directory.mkdir(parents=True)
    (stale_directory / "hosts.toml").write_text("stale")
    unitdata.kv().set("registry-hosts", ["stale.example"])
    registry = containerd.Registry(url="https://mirror.example", host="registry.example")

    containerd._render_registry_config(str(tmp_path), [registry])

    render.assert_called_once_with(
        "hosts.toml",
        str(tmp_path / "certs.d" / "registry.example" / "hosts.toml"),
        {"registry": registry},
    )
    assert not stale_directory.exists()
    assert unitdata.kv().get("registry-hosts") == ["registry.example"]


@mock.patch.object(containerd, "apt_install")
@mock.patch.object(containerd, "_resolve_config_version", side_effect=ValueError)
@mock.patch.object(containerd, "_containerd_candidate_version", return_value=(2, 2, 1))
@mock.patch.object(containerd, "apt_update")
def test_reinstall_containerd_incompatible(
    apt_update,
    containerd_candidate_version,
    resolve_config_version,
    apt_install,
):
    """Reject an incompatible apt candidate before installation."""
    set_state.reset_mock()

    assert not containerd.reinstall_containerd()

    apt_update.assert_called_once_with(fatal=True)
    containerd_candidate_version.assert_called_once_with()
    resolve_config_version.assert_called_once_with((2, 2, 1))
    apt_install.assert_not_called()
    set_state.assert_called_once_with("containerd.config-version.unsupported")


@mock.patch.object(containerd, "config_changed")
@mock.patch.object(containerd, "reinstall_containerd", return_value=False)
def test_install_containerd_incompatible(reinstall_containerd, config_changed):
    """Stop installation after rejecting an incompatible apt candidate."""
    containerd.install_containerd()

    reinstall_containerd.assert_called_once_with()
    config_changed.assert_not_called()


@mock.patch.object(containerd, "config_changed")
@mock.patch.object(containerd, "reinstall_containerd", return_value=False)
@mock.patch.object(containerd, "apt_hold")
@mock.patch.object(containerd, "is_state", return_value=True)
def test_upgrade_charm_incompatible(is_state, apt_hold, reinstall_containerd, config_changed):
    """Stop upgrade after rejecting an incompatible apt candidate."""
    containerd.upgrade_charm()

    reinstall_containerd.assert_called_once_with()
    config_changed.assert_not_called()


@pytest.mark.parametrize("has_resource", (False, True), ids=("empty", "non-empty"))
@mock.patch.object(containerd, "config_changed")
@mock.patch.object(containerd, "check_call")
@mock.patch.object(containerd, "_resolve_config_version", new=mock.Mock(return_value=2))
@mock.patch.object(containerd, "_containerd_binary_version", new=mock.Mock(return_value=(1, 7, 30)))
@mock.patch.object(containerd.containerd, "unpack_containerd_resource")
def test_install_containerd_resource(unpack_containerd_resource, check_call, config_changed, tmp_path, has_resource):
    """Rerender config after evaluating the final containerd binary."""
    set_state.reset_mock()
    containerd.remove_state.reset_mock()
    ordered_calls = mock.Mock()
    ordered_calls.attach_mock(check_call, "check_call")
    ordered_calls.attach_mock(set_state, "set_state")
    ordered_calls.attach_mock(config_changed, "config_changed")

    if has_resource:
        binary = tmp_path / "containerd"
        binary.touch()
        unpack_containerd_resource.return_value = tmp_path
        expected_calls = [
            mock.call.check_call(["install", binary, "/usr/bin/"]),
            mock.call.set_state("containerd.resource.installed"),
            mock.call.set_state("containerd.resource.evaluated"),
            mock.call.config_changed(),
        ]
    else:
        unpack_containerd_resource.return_value = None
        expected_calls = [
            mock.call.set_state("containerd.resource.evaluated"),
            mock.call.config_changed(),
        ]

    containerd.install_containerd_resource()

    containerd.remove_state.assert_any_call("containerd.resource.installed")
    assert ordered_calls.mock_calls == expected_calls


@mock.patch.object(containerd, "config_changed")
@mock.patch.object(containerd, "check_call")
@mock.patch.object(containerd, "_resolve_config_version", new=mock.Mock(side_effect=ValueError))
@mock.patch.object(containerd, "_containerd_binary_version", new=mock.Mock(return_value=(2, 2, 1)))
@mock.patch.object(containerd.containerd, "unpack_containerd_resource")
def test_install_containerd_resource_incompatible(
    unpack_containerd_resource,
    check_call,
    config_changed,
    tmp_path,
):
    """Do not install a resource with an incompatible config version."""
    unpack_containerd_resource.return_value = tmp_path
    set_state.reset_mock()
    containerd.remove_state.reset_mock()

    containerd.install_containerd_resource()

    check_call.assert_not_called()
    set_state.assert_called_once_with("containerd.config-version.unsupported")
    containerd.remove_state.assert_not_called()
    config_changed.assert_not_called()


@mock.patch.object(containerd, "config_changed")
@mock.patch.object(containerd.containerd, "unpack_containerd_resource")
def test_install_containerd_resource_failure(unpack_containerd_resource, config_changed):
    """Do not evaluate or rerender an invalid resource."""
    unpack_containerd_resource.side_effect = containerd.containerd.ResourceFailure("invalid resource")
    set_state.reset_mock()
    containerd.remove_state.reset_mock()
    containerd.status.blocked.reset_mock()

    containerd.install_containerd_resource()

    set_state.assert_not_called()
    containerd.remove_state.assert_not_called()
    config_changed.assert_not_called()
    containerd.status.blocked.assert_called_once_with("invalid resource")


@pytest.mark.parametrize(
    "version,config_version",
    [
        ((1, 2, 13), "v1"),
        ((1, 7, 36), "v2"),
        ((2, 4, 1), "v3"),
    ],
)
@pytest.mark.parametrize("gpu", ("off", "on"), ids=("gpu off", "gpu on"))
@mock.patch("reactive.containerd._containerd_installed_version")
@mock.patch("reactive.containerd.endpoint_from_flag")
@mock.patch("reactive.containerd.config")
@mock.patch("charms.layer.containerd.can_mount_cgroup2", mock.Mock(return_value=False))
def test_config_changed(
    mock_config,
    mock_endpoint_from_flag,
    mock_containerd_installed_version,
    gpu,
    version,
    config_version,
    tmp_path,
):
    """Render the config schema supported by the containerd version."""

    class MockConfig(dict):
        def changed(self, *_args, **_kwargs):
            return False

    def jinja_render(source, target, context, **_kwargs):
        env = jinja2.Environment(loader=jinja2.FileSystemLoader("src/templates"))
        template = env.get_template(source)
        pathlib.Path(target).parent.mkdir(parents=True, exist_ok=True)
        with open(target, "w") as fp:
            fp.write(template.render(context))

    render.side_effect = jinja_render
    config = mock_config.return_value = MockConfig(config_version="v1", gpu_driver="auto", runtime="auto")
    mock_containerd_installed_version.return_value = version
    mock_endpoint_from_flag.return_value.get_sandbox_image.return_value = "sandbox-image"
    flags = {
        "containerd.nvidia.available": gpu == "on",
        "containerd.config-version.auto": True,
    }
    is_state.side_effect = lambda flag: flags[flag]
    config["custom_registries"] = json.dumps(
        [
            {"url": "my.registry:port", "username": "user", "password": {"interesting": "json"}},
            {"url": "my.other.registry", "insecure_skip_verify": True},
        ]
    )
    unitdata.kv().set(
        "registry",
        {
            "url": "http://db.registry:5000",
            "username": "user",
            "password": "pass",
            "ca": "/known/file/path/ca.crt",
            "cert": "/known/file/path/cert.crt",
            "key": "/known/file/path/cert.key",
        },
    )
    with mock.patch("reactive.containerd.CONFIG_DIRECTORY", tmp_path):
        containerd.config_changed()

    target = pathlib.Path(tmp_path) / "config.toml"
    if config_version == "v3":
        expected_directory = pathlib.Path(__file__).parent / "test_render_config_v3"
        expected = expected_directory / f"nvidia-{gpu}-config.toml"
        assert target.read_text() == expected.read_text().rstrip("\n")
    else:
        expected_directory = pathlib.Path(__file__).parent / "test_render_config_v2"
        expected = expected_directory / f"nvidia-{gpu}-{config_version}-config.toml"
        assert target.read_text() == expected.read_text()

    if config_version == "v3":
        target = pathlib.Path(tmp_path) / "certs.d" / "docker.io" / "hosts.toml"
        expected = expected_directory / "docker.io" / "hosts.toml"
        assert target.read_text() == expected.read_text().rstrip("\n")


def test_juju_proxy_changed():
    """Verify proxy changed bools are set as expected."""
    cached = {"http_proxy": "foo", "https_proxy": "foo", "no_proxy": "foo"}
    new = {"http_proxy": "bar", "https_proxy": "bar", "no_proxy": "bar"}

    # Test when nothing is cached
    db = unitdata.kv()
    assert containerd._juju_proxy_changed() is True

    # Test when cache hasn't changed
    db.set("config-cache", cached)
    with mock.patch("reactive.containerd.check_for_juju_https_proxy", return_value=cached):
        assert containerd._juju_proxy_changed() is False

    # Test when cache has changed
    with mock.patch("reactive.containerd.check_for_juju_https_proxy", return_value=new):
        assert containerd._juju_proxy_changed() is True


@pytest.fixture()
def default_config():
    """Mock out the config method from the charm default config."""
    config_yaml = yaml.safe_load(pathlib.Path("src/config.yaml").read_bytes())
    values = {key: obj.get("default") for key, obj in config_yaml["options"].items()}
    with mock.patch.object(containerd, "config", side_effect=values.get) as obj:
        yield obj


@mock.patch.object(containerd, "env_proxy_settings")
@mock.patch.object(containerd, "log")
@pytest.mark.usefixtures("default_config")
@pytest.mark.parametrize("success", [True, False])
def test_fetch_url_text(log, env_proxy_settings, success):
    """Test the fetch url method for success and failures."""

    def _responder(*_args):
        if success:
            return response
        raise HTTPError(the_url, 404, "Not Found", [], None)

    env_proxy_settings.return_value = None
    the_url = "https://google.com/robots.txt"
    response = mock.MagicMock(autospec="urllib.client.HTTPResponse")
    response.status = 200
    with mock.patch("urllib.request.OpenerDirector.open", side_effect=_responder) as mock_open:
        text = containerd.fetch_url_text([the_url])
    env_proxy_settings.assert_called_once_with()
    mock_open.assert_called_once_with(the_url)
    if success:
        assert text == [response.read.return_value.decode.return_value]
        response.read.assert_called_once_with()
        response.read.return_value.decode.assert_called_once_with()
        log.assert_not_called()
    else:
        assert text == [None]
        response.read.assert_not_called()
        log.assert_called_once_with(f"Cannot fetch url='{the_url}' with code 404 Not Found")


@mock.patch.object(containerd, "config_changed")
@mock.patch.object(containerd, "apt_autoremove")
@mock.patch.object(os, "remove")
@mock.patch.object(containerd, "apt_purge")
@mock.patch("builtins.open")
@pytest.mark.usefixtures("default_config")
def test_unconfigure_nvidia(mock_open, mock_apt_purge, mock_os_remove, mock_apt_autoremove, mock_config_changed):
    """Verify NVIDIA config is removed."""
    tmp_dir = tempfile.TemporaryDirectory()
    tmp_path = pathlib.Path(tmp_dir.name)
    sources_file = os.path.join(tmp_path, "nvidia.list")
    with mock.patch("reactive.containerd.NVIDIA_SOURCES_FILE", sources_file):
        containerd.unconfigure_nvidia()
    mock_apt_purge.assert_called_once
    mock_os_remove.assert_called_once
    mock_apt_autoremove.assert_called_once
    mock_config_changed.assert_called_once_with()
    assert not os.path.exists(sources_file)


@mock.patch.object(containerd, "fetch_url_text", return_value=["-key1-", "-key2-"])
@mock.patch("builtins.open")
@pytest.mark.usefixtures("default_config")
def test_configure_nvidia_sources(mock_open, fetch_url_text):
    """Verify NVIDIA apt sources are configured and keys are imported."""
    mock_lsb_release = dict(DISTRIB_ID="ubuntu", DISTRIB_RELEASE="20.04")
    import_key.reset_mock()
    with mock.patch.object(host, "lsb_release", return_value=mock_lsb_release):
        containerd.configure_nvidia_sources()

    # keys should be fetched from formatted urls
    fetch_url_text.assert_called_with(
        [
            "https://nvidia.github.io/nvidia-container-runtime/gpgkey",
            "https://developer.download.nvidia.com/compute/cuda/repos/ubuntu2004/x86_64/3bf863cc.pub",
        ]
    )

    # import_key should be called twice with two key responses
    assert import_key.call_count == 2
    import_key.assert_has_calls(
        [
            mock.call("-key1-"),
            mock.call("-key2-"),
        ]
    )

    # sources file should be written out
    mock_open.assert_called_once_with("/etc/apt/sources.list.d/nvidia.list", "w")
    mock_file = mock_open.return_value.__enter__()
    mock_file.write.assert_called_once_with(
        "deb https://nvidia.github.io/libnvidia-container/stable/deb/$(ARCH) /\n"
        "deb https://nvidia.github.io/nvidia-container-runtime/ubuntu20.04/$(ARCH) /\n"
        "deb https://developer.download.nvidia.com/compute/cuda/repos/ubuntu2004/x86_64 /"
    )


@mock.patch.object(containerd, "config_changed")
@mock.patch.object(containerd, "configure_nvidia_sources")
@mock.patch.object(containerd, "unconfigure_nvidia")
@mock.patch.object(containerd, "_test_gpu_reboot", mock.MagicMock())
@pytest.mark.usefixtures("default_config")
def test_install_nvidia_drivers(
    mock_unconfigure_nvidia,
    mock_configure_nvidia_sources,
    mock_config_changed,
):
    """Verify drivers are removed, config is done, and containerd config is updated."""
    set_state.reset_mock()
    containerd.install_nvidia_drivers()
    mock_unconfigure_nvidia.assert_called_once_with(reconfigure=False)
    mock_configure_nvidia_sources.assert_called_once_with()

    mock_config_changed.assert_called_once_with()
    set_state.assert_called_once_with("containerd.nvidia.ready")


@mock.patch.object(containerd, "application_version_set")
@mock.patch.object(containerd, "_check_containerd")
def test_containerd_version(mock_check, mock_version_set):
    """Verify containerd version parser."""
    version = b"""Client:
    Version:  1.5.9-0ubuntu1~20.04.4
      Revision:
      Go version: go1.13.8

    Server:
      Version:  1.5.9-0ubuntu1~20.04.4
      Revision:
      UUID: dc3fb3f1-3217-458b-8aaf-df2d7a4c7b91"""

    mock_check.return_value = version
    containerd.publish_version_to_juju()

    mock_version_set.assert_called_once_with("1.5.9")


@mock.patch.object(containerd, "set_state")
@mock.patch.object(containerd, "remove_state")
@mock.patch.object(containerd, "is_state")
@mock.patch.object(containerd, "check_output")
@pytest.mark.parametrize(
    "params",
    [
        (False, None),
        (True, None),
        (True, CalledProcessError(-1, "nvidia-smi", output=b"just a fatal error")),
        (True, FileNotFoundError),
    ],
    ids=[
        "nvidia not available",
        "nvidia-smi returns without exception",
        "nvidia-smi returns with CalledProcessError (non-reboot exception)",
        "nvidia-smi returns with FileNotFound",
    ],
)
def test_needs_gpu_reboot_false(check_output, is_state, remove_state, set_state, params):
    """Verify situations where no gpu induced reboot is needed."""
    nvidia_available, nvidia_smi_exception = params
    is_state.return_value = nvidia_available
    check_output.side_effect = nvidia_smi_exception

    assert not containerd._test_gpu_reboot()
    if not nvidia_available:
        check_output.assert_not_called()
    else:
        check_output.assert_called_once_with(["nvidia-smi"], stderr=STDOUT)
    set_state.assert_not_called()
    remove_state.assert_called_once_with("containerd.nvidia.needs_reboot")


@mock.patch.object(containerd, "set_state")
@mock.patch.object(containerd, "remove_state")
@mock.patch.object(containerd, "is_state")
@mock.patch.object(containerd, "check_output")
def test_needs_gpu_reboot_true(check_output, is_state, remove_state, set_state):
    """Verify situations where a gpu induced reboot is needed."""
    is_state.return_value = True
    check_output.side_effect = CalledProcessError(-1, "nvidia-smi", output=b"Driver/library version mismatch")
    assert containerd._test_gpu_reboot()
    check_output.assert_called_once_with(["nvidia-smi"], stderr=STDOUT)
    set_state.assert_called_once_with("containerd.nvidia.needs_reboot")
    remove_state.assert_not_called()


DEB = mock.Mock(package="containerd.io", version="2.3.6-1", path=pathlib.Path("/res/containerd-amd64.deb"))


@pytest.fixture
def apt():
    """Mock apt and the package state seen through the containerd library."""
    with (
        mock.patch.object(containerd, "containerd") as lib,
        mock.patch.object(containerd, "apt_update") as update,
        mock.patch.object(containerd, "apt_install") as install,
        mock.patch.object(containerd, "apt_hold") as hold,
        mock.patch.object(containerd, "apt_unhold") as unhold,
    ):
        lib.ResourceFailure = Exception
        lib.remove_unowned_legacy_binaries.return_value = []
        is_state.side_effect = None
        is_state.return_value = False
        yield mock.Mock(lib=lib, update=update, install=install, hold=hold, unhold=unhold)


def test_reinstall_containerd_installs_resource_deb_through_apt(apt):
    """The deb is installed by apt, replacing the archive package in one transaction."""
    apt.lib.resource_deb.return_value = DEB
    apt.lib.installed_version.return_value = None
    apt.lib.installed_packages.side_effect = [["containerd"], ["containerd.io"]]
    set_state.reset_mock()

    containerd.reinstall_containerd()

    apt.unhold.assert_called_once_with(["containerd"])
    assert apt.install.call_args.args == (["/res/containerd-amd64.deb"],)
    assert "--allow-downgrades" in apt.install.call_args.kwargs["options"]
    apt.hold.assert_called_once_with(["containerd.io"])
    set_state.assert_called_once_with("containerd.installed")


def test_reinstall_containerd_empty_resource_uses_archive(apt):
    """An empty resource installs the archive package."""
    apt.lib.resource_deb.return_value = None
    apt.lib.installed_packages.return_value = ["containerd.io"]

    containerd.reinstall_containerd()

    assert apt.install.call_args.args == (["containerd"],)


def test_reinstall_containerd_holds_on_failed_install(apt):
    """A failed install leaves the existing containerd installed and held."""
    apt.lib.resource_deb.return_value = DEB
    apt.lib.installed_packages.return_value = ["containerd"]
    apt.install.side_effect = CalledProcessError(100, "apt-get")

    with pytest.raises(CalledProcessError):
        containerd.reinstall_containerd()

    apt.hold.assert_called_once_with(["containerd"])
    apt.lib.remove_unowned_legacy_binaries.assert_not_called()


@pytest.mark.parametrize("version, archive", [("2.3.6-1", False), (None, True)])
def test_reinstall_containerd_if_changed_skips_current(apt, version, archive):
    """Nothing is installed when the intended package is already in place."""
    apt.lib.resource_deb.return_value = None if archive else DEB
    apt.lib.installed_version.return_value = version
    apt.lib.installed_packages.return_value = ["containerd" if archive else "containerd.io"]

    containerd.reinstall_containerd(if_changed=True)

    apt.install.assert_not_called()
    apt.hold.assert_called_once()


def test_reinstall_containerd_replaces_legacy_binaries(apt):
    """Raw binaries from the former tarball resource are reinstalled over and their leftovers removed."""
    apt.lib.resource_deb.return_value = DEB
    apt.lib.installed_version.return_value = "2.3.6-1"
    apt.lib.installed_packages.return_value = ["containerd.io"]
    apt.lib.remove_unowned_legacy_binaries.return_value = [pathlib.Path("/usr/bin/containerd-stress")]
    is_state.side_effect = lambda flag: flag == "containerd.resource.installed"

    containerd.reinstall_containerd(if_changed=True)

    apt.install.assert_called_once()
    apt.lib.remove_unowned_legacy_binaries.assert_called_once_with()
    apt.lib.remove_legacy_unpack_dir.assert_called_once_with()


def test_install_containerd_blocks_on_bad_resource(apt):
    """A resource which cannot be used blocks the unit and survives charm_status atexit."""
    apt.lib.resource_deb.side_effect = apt.lib.ResourceFailure("Missing containerd-amd64 resource.")
    with mock.patch.object(containerd, "config_changed") as config_changed:
        containerd.install_containerd()
    containerd.status.blocked.assert_called_with("Missing containerd-amd64 resource.")
    apt.install.assert_not_called()
    config_changed.assert_not_called()

    containerd.status.blocked.reset_mock()
    with mock.patch.object(containerd, "_check_containerd", return_value=b"Version: 2.3.6"):
        containerd.charm_status()
    containerd.status.blocked.assert_called_once_with("Missing containerd-amd64 resource.")
    containerd.DB.unset("resource-error")


def test_upgrade_charm_blocks_on_bad_resource_and_clears_on_recovery(apt):
    """A bad resource on upgrade_charm blocks without reconfiguring, and clears once fixed."""
    apt.lib.resource_deb.side_effect = apt.lib.ResourceFailure("The containerd-amd64 resource is not a valid deb")
    with mock.patch.object(containerd, "config_changed") as config_changed:
        containerd.upgrade_charm()
    containerd.status.blocked.assert_called_with("The containerd-amd64 resource is not a valid deb")
    config_changed.assert_not_called()
    assert containerd.DB.get("resource-error") == "The containerd-amd64 resource is not a valid deb"

    apt.lib.resource_deb.side_effect = None
    apt.lib.resource_deb.return_value = DEB
    apt.lib.installed_version.return_value = "2.3.6-1"
    apt.lib.installed_packages.return_value = ["containerd.io"]
    containerd.reinstall_containerd(if_changed=True)
    assert containerd.DB.get("resource-error") is None
