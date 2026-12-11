"""New tenants omit the owner's migration-only SSH files and configure standalone/OnDelete options."""

import pytest

from deploy.kubernetes.render import render


def plan(**options):
    return render(client="new-tenant", worker="fixture-node", root="/srv/agentsee/agents/fixture",
                  home="/root/.hermes", hermes_image="fixture/runtime@sha256:" + "1" * 64,
                  sandbox_image="fixture/sandbox@sha256:" + "2" * 64, panel_ip="10.216.0.1", **options)


def test_new_tenant_has_no_owner_ssh_mounts_and_starts_inactive():
    workloads = [item for item in plan(external_ssh=False)["items"] if item["kind"] == "StatefulSet"]
    assert len(workloads) == 2
    for workload in workloads:
        assert workload["spec"]["replicas"] == 0
        pod = workload["spec"]["template"]["spec"]
        assert pod["nodeSelector"] == {"agentsee.io/worker": "fixture-node"}
        assert "imagePullSecrets" not in pod
        for container in pod["containers"]:
            assert not any(mount["mountPath"].startswith("/root/.ssh/") for mount in container["volumeMounts"])
    sandbox = next(item for item in workloads if item["metadata"]["name"] == "sandbox")
    assert sandbox["spec"]["updateStrategy"] == {"type": "OnDelete"}


def test_standalone_in_cluster_api_without_host_aliases_and_optional_pull_secret():
    with pytest.raises(ValueError, match="kubernetes_api_cidrs"):
        render(
            client="new-tenant",
            worker="vps-01",
            root="/srv/agentsee/agents/fixture",
            home="/root/.hermes",
            hermes_image="fixture/runtime@sha256:" + "1" * 64,
            sandbox_image="fixture/sandbox@sha256:" + "2" * 64,
            external_ssh=False,
            use_host_aliases=False,
            in_cluster_api=True,
            image_pull_secret=None,
        )

    rendered = render(
        client="new-tenant",
        worker="vps-01",
        root="/srv/agentsee/agents/fixture",
        home="/root/.hermes",
        hermes_image="fixture/runtime@sha256:" + "1" * 64,
        sandbox_image="fixture/sandbox@sha256:" + "2" * 64,
        external_ssh=False,
        use_host_aliases=False,
        in_cluster_api=True,
        kubernetes_api_cidrs=("10.43.0.1/32", "192.168.10.5/32"),
        image_pull_secret=None,
    )
    hermes = next(item for item in rendered["items"] if item["kind"] == "StatefulSet" and item["metadata"]["name"] == "hermes")
    pod = hermes["spec"]["template"]["spec"]
    assert "hostAliases" not in pod
    assert "imagePullSecrets" not in pod
    env = {item["name"]: item["value"] for item in pod["containers"][0]["env"]}
    assert "KUBERNETES_SERVICE_HOST" not in env
    assert "KUBERNETES_SERVICE_PORT" not in env

    hermes_net = next(item for item in rendered["items"] if item["kind"] == "NetworkPolicy" and item["metadata"]["name"] == "hermes-egress")
    assert all(rule.get("to") for rule in hermes_net["spec"]["egress"])
    api_rules = [rule for rule in hermes_net["spec"]["egress"] if rule.get("ports") in (
        [{"protocol": "TCP", "port": 443}], [{"protocol": "TCP", "port": 6443}]
    )]
    assert len(api_rules) == 2
    assert all(rule["to"] == [{"ipBlock": {"cidr": "10.43.0.1/32"}}, {"ipBlock": {"cidr": "192.168.10.5/32"}}] for rule in api_rules)

    with_secret = plan(image_pull_secret="agentsee-ghcr-pull")
    for item in with_secret["items"]:
        if item["kind"] == "StatefulSet":
            assert item["spec"]["template"]["spec"]["imagePullSecrets"] == [{"name": "agentsee-ghcr-pull"}]


def test_migration_default_retains_readonly_owner_ssh_mounts():
    workloads = [item for item in plan()["items"] if item["kind"] == "StatefulSet"]
    for workload in workloads:
        mounts = workload["spec"]["template"]["spec"]["containers"][0]["volumeMounts"]
        ssh = [mount for mount in mounts if mount["mountPath"].startswith("/root/.ssh/")]
        assert len(ssh) == 3
        assert all(mount["readOnly"] is True for mount in ssh)
