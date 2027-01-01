"""Read the git token from AWS Secrets Manager with the runtime's role."""

from __future__ import annotations

import json
import os

from ralph_runner.region import aws_region


def read_git_token(secret_id: str) -> str:
    """Return the token held by the secret ``secret_id``.

    The secret is the token as plain text, or a JSON object whose first
    value is the token. No error message quotes the secret.
    """
    region = aws_region(os.environ)
    # Only the image has boto3.
    import boto3

    client = boto3.client("secretsmanager", region_name=region)
    secret: str = client.get_secret_value(SecretId=secret_id)["SecretString"].strip()
    if secret.startswith("{"):
        first = next(iter(json.loads(secret).values()), None)
        if not isinstance(first, str):
            raise ValueError("the first value in the secret is not a string")
        secret = first.strip()
    if not secret:
        raise ValueError("the secret holds no token")
    return secret
