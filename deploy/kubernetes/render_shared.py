"""Render the worker's shared Hermes workload and only its sandbox permissions."""
import ipaddress
import hashlib
import json
from pathlib import PurePosixPath
import re

from deploy.kubernetes.render import object_

NAMESPACE = 'agentsee-runtime'
NAME = 'hermes-shared'
HOME = '/root/.hermes'
FIRECRACKER_SOCKETS = '/run/agentsee-firecracker'
CLI_TOOLS_MOUNT = '/opt/agentsee-cli-tools'
CLI_TOOLS_BIN = f'{CLI_TOOLS_MOUNT}/bin'
DEFAULT_PATH = '/opt/hermes/bin:/opt/hermes/.venv/bin:/opt/data/.local/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin'


def _validated_extra_namespaces(extra_allowed_namespaces):
    allowed = set()
    for ns in extra_allowed_namespaces or ():
        if not isinstance(ns, str) or not re.fullmatch(r'[a-z0-9](?:[-a-z0-9]{0,61}[a-z0-9])?', ns):
            raise ValueError('Invalid extra allowed namespace')
        allowed.add(ns)
    return allowed


def sandbox_binding(namespace, *, extra_allowed_namespaces=(), runtime_namespace=NAMESPACE):
    extra = _validated_extra_namespaces(extra_allowed_namespaces)
    if not re.fullmatch(r'agentsee-a-[a-f0-9]{32}', namespace) and namespace not in extra:
        raise ValueError('Invalid sandbox namespace')
    binding = object_('RoleBinding', 'shared-hermes-sandbox', 'rbac.authorization.k8s.io/v1',
        subjects=[{'kind': 'ServiceAccount', 'name': NAME, 'namespace': runtime_namespace}],
        roleRef={'apiGroup': 'rbac.authorization.k8s.io', 'kind': 'Role', 'name': 'sandbox-exec'})
    binding['metadata']['namespace'] = namespace
    return binding


def cli_tools_pins_sha256(cli_tools=None):
    canonical = json.dumps(cli_tools or {}, sort_keys=True, separators=(',', ':')).encode('utf-8')
    return hashlib.sha256(canonical).hexdigest()


def _validate_posix_subpath(value, label, prefix=None):
    path = PurePosixPath(value)
    if not path.is_absolute() or '..' in path.parts:
        raise ValueError(f'Invalid {label}')
    if prefix is not None:
        normalized_prefix = str(PurePosixPath(prefix)).rstrip('/') + '/'
        if not str(path).startswith(normalized_prefix):
            raise ValueError(f'Invalid {label}')
    return path


def _validated_api_cidrs(cidrs):
    validated = []
    for raw in cidrs or ():
        if not isinstance(raw, str):
            raise ValueError('Invalid Kubernetes API CIDR')
        validated.append(str(ipaddress.IPv4Network(raw, strict=True)))
    return tuple(validated)


def render_shared(
    *,
    worker,
    root,
    image,
    panel_ip=None,
    memory_limit,
    runtime_namespace=NAMESPACE,
    host_root='/srv/agentsee',
    cli_tools_root=None,
    cli_tools=None,
    cli_tools_best_effort=False,
    image_pull_secret='agentsee-ghcr-pull',
    in_cluster_api=False,
    kubernetes_api_cidrs=(),
    extra_allowed_namespaces=(),
):
    """Start inactive so the operator can stage resources before moving any ownership."""
    if not re.fullmatch(r'[a-z0-9][a-z0-9-]{0,62}', worker):
        raise ValueError('Invalid worker label')
    if not re.fullmatch(r'[a-z0-9](?:[-a-z0-9]{0,61}[a-z0-9])?', runtime_namespace):
        raise ValueError('Invalid runtime namespace')
    base_root = _validate_posix_subpath(host_root, 'host root')
    path = _validate_posix_subpath(root, 'shared Hermes root', str(base_root))
    cli_tools_path = _validate_posix_subpath(
        cli_tools_root if cli_tools_root is not None else str(base_root / 'cli-tools'),
        'cli-tools root',
    )
    if not re.fullmatch(r'\S+@sha256:[a-f0-9]{64}', image):
        raise ValueError('Shared Hermes image must be an immutable digest')
    api_cidrs = _validated_api_cidrs(kubernetes_api_cidrs)
    extra_ns = _validated_extra_namespaces(extra_allowed_namespaces)
    if panel_ip is None:
        if not in_cluster_api:
            raise ValueError('panel_ip is required when in_cluster_api is disabled')
        if not api_cidrs:
            raise ValueError('kubernetes_api_cidrs is required when in_cluster_api is used without panel_ip')
        address = None
    else:
        address = str(ipaddress.IPv4Address(panel_ip))
    if not re.fullmatch(r'[1-9][0-9]*Gi', memory_limit):
        raise ValueError('Set an explicit worker memory limit')
    if cli_tools is not None and not isinstance(cli_tools, dict):
        raise ValueError('cli_tools must be a dict or None')
    pins_digest = cli_tools_pins_sha256(cli_tools)
    labels = {'app': NAME}
    env = {
        'HOME': '/root',
        'HERMES_HOME': HOME,
        'HERMES_WRITE_SAFE_ROOT': HOME,
        'HERMES_ALLOW_ROOT_GATEWAY': '1',
        'XDG_RUNTIME_DIR': '/tmp/hermes-runtime',
        'PATH': f'{CLI_TOOLS_BIN}:{DEFAULT_PATH}',
    }
    if not in_cluster_api:
        env['KUBERNETES_SERVICE_HOST'] = address
        env['KUBERNETES_SERVICE_PORT'] = '6443'
    if extra_ns:
        env['AGENTSEE_EXTRA_ALLOWED_NAMESPACES'] = ','.join(sorted(extra_ns))
    mounts = [
        {'name': 'runtime', 'mountPath': HOME, 'mountPropagation': 'HostToContainer'},
        {'name': 'firecracker-sockets', 'mountPath': FIRECRACKER_SOCKETS, 'readOnly': True},
        {'name': 'cli-tools', 'mountPath': CLI_TOOLS_MOUNT, 'readOnly': True},
        {'name': 'tmp', 'mountPath': '/tmp'},
        {'name': 'kubectl-cache', 'mountPath': '/root/.kube'},
        {'name': 'opt-data', 'mountPath': '/opt/data'},
    ]
    init_env = [
        {'name': 'AGENTSEE_CLI_TOOLS_ROOT', 'value': CLI_TOOLS_MOUNT},
        {'name': 'AGENTSEE_CLI_TOOLS_JSON', 'value': json.dumps(cli_tools or {}, sort_keys=True, separators=(',', ':'))},
        {'name': 'AGENTSEE_CLI_TOOLS_BEST_EFFORT', 'value': 'true' if cli_tools_best_effort else 'false'},
    ]
    init_container = {
        'name': 'cli-tools-bootstrap',
        'image': image,
        'imagePullPolicy': 'IfNotPresent',
        'command': ['/opt/hermes/.venv/bin/python', '-m', 'deploy.kubernetes.cli_tools_bootstrap'],
        'env': init_env,
        'volumeMounts': [
            {'name': 'cli-tools', 'mountPath': CLI_TOOLS_MOUNT},
            {'name': 'tmp', 'mountPath': '/tmp'},
        ],
        'securityContext': {
            'runAsUser': 0,
            'runAsGroup': 0,
            'allowPrivilegeEscalation': False,
            'readOnlyRootFilesystem': True,
            'capabilities': {'drop': ['ALL']},
            'seccompProfile': {'type': 'RuntimeDefault'},
        },
        'resources': {'requests': {'cpu': '50m', 'memory': '64Mi'}, 'limits': {'memory': '256Mi'}},
    }
    pod = {
        'nodeSelector': {'agentsee.io/worker': worker},
        'serviceAccountName': NAME,
        'terminationGracePeriodSeconds': 60,
        'volumes': [
            {'name': 'runtime', 'hostPath': {'path': str(path), 'type': 'Directory'}},
            {'name': 'firecracker-sockets', 'hostPath': {'path': FIRECRACKER_SOCKETS, 'type': 'DirectoryOrCreate'}},
            {'name': 'cli-tools', 'hostPath': {'path': str(cli_tools_path), 'type': 'DirectoryOrCreate'}},
            {'name': 'tmp', 'emptyDir': {'sizeLimit': '512Mi'}},
            {'name': 'kubectl-cache', 'emptyDir': {'sizeLimit': '64Mi'}},
            {'name': 'opt-data', 'emptyDir': {'sizeLimit': '1Mi'}},
        ],
        'initContainers': [init_container],
        'containers': [{
            'name': 'hermes',
            'image': image,
            'imagePullPolicy': 'IfNotPresent',
            'command': ['/usr/local/bin/agentsee-init', '-g', '--', '/opt/hermes/.venv/bin/python', '-m', 'hermes_runtime'],
            'args': ['--shared-profile-host', 'gateway', 'run', '--no-supervise', '--external-supervisor'],
            'workingDir': HOME,
            'env': [{'name': key, 'value': val} for key, val in env.items()],
            'volumeMounts': mounts,
            'securityContext': {
                'runAsUser': 0,
                'runAsGroup': 0,
                'allowPrivilegeEscalation': False,
                'readOnlyRootFilesystem': True,
                'capabilities': {'drop': ['ALL']},
                'seccompProfile': {'type': 'RuntimeDefault'},
            },
            'resources': {'requests': {'cpu': '100m', 'memory': '512Mi'}, 'limits': {'memory': memory_limit}},
        }],
    }
    if image_pull_secret:
        pod['imagePullSecrets'] = [{'name': image_pull_secret}]

    namespace_item = object_('Namespace', runtime_namespace)
    account = object_('ServiceAccount', NAME)
    workload = object_('StatefulSet', NAME, 'apps/v1', spec={
        'replicas': 0,
        'serviceName': NAME,
        'selector': {'matchLabels': labels},
        'template': {
            'metadata': {
                'labels': labels,
                'annotations': {'agentsee.io/cli-tools-pins-sha256': pins_digest},
            },
            'spec': pod,
        },
    })
    egress = [
        {'to': [{'ipBlock': {'cidr': '0.0.0.0/0', 'except': [
            '10.0.0.0/8', '172.16.0.0/12', '192.168.0.0/16', '169.254.0.0/16']}}]},
        {'to': [{'namespaceSelector': {'matchLabels': {'kubernetes.io/metadata.name': 'kube-system'}},
                 'podSelector': {'matchLabels': {'k8s-app': 'kube-dns'}}}],
         'ports': [{'protocol': protocol, 'port': 53} for protocol in ('TCP', 'UDP')]},
    ]
    if address is not None:
        egress.insert(1, {
            'to': [{'ipBlock': {'cidr': address + '/32'}}],
            'ports': [{'protocol': 'TCP', 'port': 443}, {'protocol': 'TCP', 'port': 6443}],
        })
    else:
        egress.insert(1, {
            'to': [{'ipBlock': {'cidr': cidr}} for cidr in api_cidrs],
            'ports': [{'protocol': 'TCP', 'port': 443}, {'protocol': 'TCP', 'port': 6443}],
        })
    policy = object_('NetworkPolicy', NAME, 'networking.k8s.io/v1', spec={
        'podSelector': {'matchLabels': labels},
        'policyTypes': ['Ingress', 'Egress'],
        'ingress': [],
        'egress': egress,
    })
    for item in (account, workload, policy):
        item['metadata']['namespace'] = runtime_namespace
    return {'apiVersion': 'v1', 'kind': 'List', 'items': [namespace_item, account, workload, policy]}
