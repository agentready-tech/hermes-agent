"""The shared workload starts inactive and may access only enrolled sandboxes."""
import hashlib
import json
import pytest

from deploy.kubernetes.render_shared import (
    CLI_TOOLS_MOUNT,
    FIRECRACKER_SOCKETS,
    HOME,
    NAME,
    NAMESPACE,
    cli_tools_pins_sha256,
    render_shared,
    sandbox_binding,
)


def test_shared_plan_mounts_only_the_operator_runtime_root_socket_and_cli_tools():
    pins = {
        'claudeCode': {'version': '2.1.0', 'url': 'https://example.invalid/c', 'sha256': 'a' * 64},
        'agy': {'version': '1.5.0', 'url': 'https://example.invalid/a.tgz', 'sha256': 'b' * 64},
    }
    plan = render_shared(
        worker='hermes-vm',
        root='/srv/agentsee/shared-hermes',
        image='fixture/runtime@sha256:' + '1' * 64,
        panel_ip='10.216.0.1',
        memory_limit='4Gi',
        cli_tools=pins,
        cli_tools_best_effort=True,
    )
    workload, = (resource for resource in plan['items'] if resource['kind'] == 'StatefulSet')
    assert workload['spec']['replicas'] == 0
    expected_hash = hashlib.sha256(json.dumps(pins, sort_keys=True, separators=(',', ':')).encode()).hexdigest()
    assert workload['spec']['template']['metadata']['annotations']['agentsee.io/cli-tools-pins-sha256'] == expected_hash
    assert cli_tools_pins_sha256(pins) == expected_hash
    spec = workload['spec']['template']['spec']
    assert spec['nodeSelector'] == {'agentsee.io/worker': 'hermes-vm'}
    assert spec['serviceAccountName'] == NAME
    assert [volume['hostPath']['path'] for volume in spec['volumes'] if 'hostPath' in volume] == [
        '/srv/agentsee/shared-hermes', FIRECRACKER_SOCKETS, '/srv/agentsee/cli-tools',
    ]
    init, = spec['initContainers']
    assert init['name'] == 'cli-tools-bootstrap'
    assert init['image'] == 'fixture/runtime@sha256:' + '1' * 64
    assert {'name': 'cli-tools', 'mountPath': CLI_TOOLS_MOUNT} in init['volumeMounts']
    init_env = {entry['name']: entry['value'] for entry in init['env']}
    assert init_env['AGENTSEE_CLI_TOOLS_BEST_EFFORT'] == 'true'
    assert json.loads(init_env['AGENTSEE_CLI_TOOLS_JSON']) == pins

    main_container = spec['containers'][0]
    assert main_container['volumeMounts'][0] == {'name': 'runtime', 'mountPath': HOME, 'mountPropagation': 'HostToContainer'}
    assert main_container['volumeMounts'][1] == {
        'name': 'firecracker-sockets', 'mountPath': FIRECRACKER_SOCKETS, 'readOnly': True,
    }
    assert main_container['volumeMounts'][2] == {
        'name': 'cli-tools', 'mountPath': CLI_TOOLS_MOUNT, 'readOnly': True,
    }
    main_env = {entry['name']: entry['value'] for entry in main_container['env']}
    assert main_env['PATH'].startswith('/opt/agentsee-cli-tools/bin:')
    assert '/opt/hermes/.venv/bin' in main_env['PATH'].split(':')
    assert not any(resource['kind'] in ('PersistentVolume', 'PersistentVolumeClaim', 'ClusterRoleBinding') for resource in plan['items'])


def test_shared_plan_supports_standalone_in_cluster_api_and_optional_pull_secret():
    with pytest.raises(ValueError, match="kubernetes_api_cidrs"):
        render_shared(
            worker='vps-01',
            root='/srv/agentsee/shared-hermes',
            image='fixture/runtime@sha256:' + '1' * 64,
            memory_limit='2Gi',
            image_pull_secret=None,
            in_cluster_api=True,
        )

    plan = render_shared(
        worker='vps-01',
        root='/srv/agentsee/shared-hermes',
        image='fixture/runtime@sha256:' + '1' * 64,
        memory_limit='2Gi',
        image_pull_secret=None,
        in_cluster_api=True,
        kubernetes_api_cidrs=('10.43.0.1/32', '10.216.0.1/32'),
        extra_allowed_namespaces=('custom-tenant',),
    )
    workload, = (resource for resource in plan['items'] if resource['kind'] == 'StatefulSet')
    spec = workload['spec']['template']['spec']
    assert 'imagePullSecrets' not in spec
    main_env = {entry['name']: entry['value'] for entry in spec['containers'][0]['env']}
    assert 'KUBERNETES_SERVICE_HOST' not in main_env
    assert 'KUBERNETES_SERVICE_PORT' not in main_env
    assert main_env['AGENTSEE_EXTRA_ALLOWED_NAMESPACES'] == 'custom-tenant'
    policy, = (resource for resource in plan['items'] if resource['kind'] == 'NetworkPolicy')
    assert all(rule.get('to') for rule in policy['spec']['egress'])
    assert any(
        rule.get('to') == [{'ipBlock': {'cidr': '10.43.0.1/32'}}, {'ipBlock': {'cidr': '10.216.0.1/32'}}]
        and rule.get('ports') == [{'protocol': 'TCP', 'port': 443}, {'protocol': 'TCP', 'port': 6443}]
        for rule in policy['spec']['egress']
    )


def test_binding_reuses_only_a_tenants_named_sandbox_role_and_explicit_extras():
    ns = 'agentsee-a-' + 'a' * 32
    binding = sandbox_binding(ns)
    assert binding['metadata']['namespace'] == ns
    assert binding['roleRef']['kind'] == 'Role' and binding['roleRef']['name'] == 'sandbox-exec'
    assert binding['subjects'] == [{'kind': 'ServiceAccount', 'name': NAME, 'namespace': NAMESPACE}]
    for invalid in ('kube-system', 'agentsee-mike'):
        with pytest.raises(ValueError):
            sandbox_binding(invalid)
    legacy = sandbox_binding('agentsee-mike', extra_allowed_namespaces=('agentsee-mike',))
    assert legacy['metadata']['namespace'] == 'agentsee-mike'
