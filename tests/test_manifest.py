from pathlib import Path

from kubernetes_validate import validate
import yaml


def test_manifest_schema_and_safety():
    documents = list(yaml.safe_load_all(Path('k8s/cronjob.yaml').read_text()))
    assert [doc['kind'] for doc in documents] == ['ConfigMap', 'PersistentVolumeClaim', 'CronJob']
    for document in documents:
        validate(document, desired_version='1.31.0', strict=True)
    cron = documents[2]['spec']
    assert cron['suspend'] is True
    assert cron['concurrencyPolicy'] == 'Forbid'
    job = cron['jobTemplate']['spec']
    assert job['activeDeadlineSeconds'] == 600
    pod = job['template']['spec']
    assert pod['automountServiceAccountToken'] is False
    assert pod['securityContext']['runAsNonRoot'] is True
    container = pod['containers'][0]
    assert 'REPLACE_WITH' in container['image']
    assert container['securityContext'] == {
        'allowPrivilegeEscalation': False, 'readOnlyRootFilesystem': True,
        'capabilities': {'drop': ['ALL']},
    }
    assert container['resources']['limits']['memory'] == '256Mi'
    assert pod['volumes'][1]['persistentVolumeClaim']['claimName'] == documents[1]['metadata']['name']
