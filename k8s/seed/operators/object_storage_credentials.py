import base64
import logging
import secrets
import subprocess
import textwrap

from cortexgrid.secrets import delete_secret, set_secret
from k8s.seed import util
from k8s.seed.pipeline import Operator


log = logging.getLogger("k8s.seed.operators.object_storage_credentials")


_NAMESPACE = "cortexgrid"
_SECRET_NAME = "object-storage-credentials"
_ACCESS_KEY_ID = "admin"
_BUCKET = "mlflow-artifacts"
_REGION = "us-east-1"
_SECRET_S3_ENDPOINT_URL = "S3_ENDPOINT_URL"
_SECRET_S3_REGION = "S3_REGION"
_SECRET_S3_BUCKET_NAME = "S3_BUCKET_NAME"
_SECRET_S3_ACCESS_KEY_ID = "S3_ACCESS_KEY_ID"
_SECRET_S3_SECRET_ACCESS_KEY = "S3_SECRET_ACCESS_KEY"


class ObjectStorageCredentials(Operator):
    def setup(self, deps: dict) -> None:
        secret_access_key = self._get_or_generate_secret_access_key()
        self._apply_secret(secret_access_key)
        self._publish(deps["node_ip"], secret_access_key)

    def teardown(self, deps: dict) -> None:
        delete_secret(_SECRET_S3_ENDPOINT_URL)
        delete_secret(_SECRET_S3_REGION)
        delete_secret(_SECRET_S3_BUCKET_NAME)
        delete_secret(_SECRET_S3_ACCESS_KEY_ID)
        delete_secret(_SECRET_S3_SECRET_ACCESS_KEY)

    def _get_or_generate_secret_access_key(self) -> str:
        existing = self._read_existing_secret_access_key()
        if existing is not None:
            log.info(f"Reusing existing {_NAMESPACE}/{_SECRET_NAME} secret access key.")
            return existing
        log.info(f"Generating new {_NAMESPACE}/{_SECRET_NAME} secret access key.")
        return secrets.token_urlsafe(24)

    def _read_existing_secret_access_key(self) -> str | None:
        result = subprocess.run(
            [
                "kubectl",
                "-n",
                _NAMESPACE,
                "get",
                "secret",
                _SECRET_NAME,
                "-o",
                "jsonpath={.data.SECRET_ACCESS_KEY}",
            ],
            capture_output=True,
            text=True,
        )
        if result.returncode != 0 or not result.stdout.strip():
            return None
        return base64.b64decode(result.stdout.strip()).decode()

    def _apply_secret(self, secret_access_key: str) -> None:
        manifest = textwrap.dedent(f"""\
            apiVersion: v1
            kind: Namespace
            metadata:
              name: {_NAMESPACE}
            ---
            apiVersion: v1
            kind: Secret
            metadata:
              name: {_SECRET_NAME}
              namespace: {_NAMESPACE}
            type: Opaque
            stringData:
              ACCESS_KEY_ID: "{_ACCESS_KEY_ID}"
              SECRET_ACCESS_KEY: "{secret_access_key}"
        """)
        util.kubectl("apply", "-f", "-", input=manifest, capture=False)

    def _publish(self, node_ip: str, secret_access_key: str) -> None:
        log.info("Publishing S3_* keys to the head secrets store...")
        endpoint_url = util.object_storage_endpoint_for(node_ip)
        set_secret(_SECRET_S3_ENDPOINT_URL, endpoint_url)
        set_secret(_SECRET_S3_REGION, _REGION)
        set_secret(_SECRET_S3_BUCKET_NAME, _BUCKET)
        set_secret(_SECRET_S3_ACCESS_KEY_ID, _ACCESS_KEY_ID)
        set_secret(_SECRET_S3_SECRET_ACCESS_KEY, secret_access_key)
